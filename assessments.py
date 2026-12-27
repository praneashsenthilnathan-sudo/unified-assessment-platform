from datetime import datetime, timedelta, timezone
import html
from html.parser import HTMLParser
import json
import sqlite3
from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from auth import get_current_user, log_audit, role_required
from database import get_db

bp = Blueprint("assessments", __name__)

ALLOWED_RICH_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s",
    "ol", "ul", "li", "blockquote", "code", "pre",
    "h1", "h2", "h3", "sub", "sup",
}
VOID_TAGS = {"br"}


class _SafeHTMLSanitizer(HTMLParser):
    """Strict allowlist sanitizer for Quill.js HTML (drops scripts & all attributes)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag in ALLOWED_RICH_TAGS:
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "iframe", "object") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag in ALLOWED_RICH_TAGS and tag not in VOID_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        self.parts.append(html.escape(data))

    def get_html(self):
        return "".join(self.parts).strip()


def sanitize_rich_html(raw_html):
    if not raw_html or not isinstance(raw_html, str):
        return ""
    parser = _SafeHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    cleaned = parser.get_html()
    plain = _strip_tags(cleaned).strip()
    return cleaned if plain else ""


def _strip_tags(raw_html):
    class _TextExtractor(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.buf = []

        def handle_data(self, data):
            self.buf.append(data)

    ext = _TextExtractor()
    ext.feed(raw_html or "")
    ext.close()
    return "".join(ext.buf)


def _parse_utc(ts_str):
    if not ts_str:
        return datetime.now(timezone.utc)
    try:
        return datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _utc_now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_mcq_selection(val):
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip() != ""]
    elif val is None or str(val).strip() == "":
        items = []
    else:
        items = [str(val).strip()]
    return sorted(set(items))


def _can_student_access_assessment(db, student_id, assessment_row):
    if not assessment_row or assessment_row["status"] != "published":
        return False
    if assessment_row["visibility"] == "public":
        return True
    if not assessment_row["group_id"]:
        return False
    member = db.execute(
        "SELECT 1 FROM group_members WHERE group_id = ? AND student_id = ?",
        (assessment_row["group_id"], student_id),
    ).fetchone()
    return bool(member)


def _safe_load_json(raw, fallback):
    try:
        data = json.loads(raw) if raw else fallback
        return data
    except (TypeError, ValueError):
        return fallback


def _calculate_remaining_seconds(submission_row, duration_minutes):
    if not duration_minutes or duration_minutes <= 0:
        return None
    started = _parse_utc(submission_row["started_at"])
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    return max(0, int(duration_minutes * 60 - elapsed))


def _finalize_submission(db, submission_row, assessment_row, raw_answers, user, timed_out=False):
    questions = db.execute(
        "SELECT * FROM questions WHERE assessment_id = ? ORDER BY order_index ASC, id ASC",
        (assessment_row["id"],),
    ).fetchall()

    cleaned_answers = {}
    mcq_score = 0.0
    max_score = 0.0
    has_written = False

    for q in questions:
        qid = str(q["id"])
        marks = float(q["marks"] or 0)
        max_score += marks
        val = raw_answers.get(qid)

        if q["section_type"] == "mcq":
            selected = _normalize_mcq_selection(val)
            cleaned_answers[qid] = selected
            correct = _normalize_mcq_selection(_safe_load_json(q["correct_answers_json"], []))
            if selected and selected == correct:
                mcq_score += marks
        else:
            has_written = True
            cleaned_answers[qid] = sanitize_rich_html(val if isinstance(val, str) else "")

    now_str = _utc_now_str()
    new_status = "pending" if has_written else "evaluated"
    evaluated_at = "" if has_written else now_str
    auto_feedback = ""
    if not has_written:
        auto_feedback = f"Auto-evaluated MCQ score: {round(mcq_score, 2)} / {round(max_score, 2)}."
        if timed_out:
            auto_feedback += " (Auto-submitted when timer ended.)"

    db.execute(
        """
        UPDATE submissions
        SET answers_json = ?,
            status = ?,
            score = ?,
            max_score = ?,
            feedback = ?,
            submitted_at = ?,
            evaluated_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(cleaned_answers),
            new_status,
            round(mcq_score, 2),
            round(max_score, 2),
            auto_feedback,
            now_str,
            evaluated_at,
            submission_row["id"],
        ),
    )

    if has_written:
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (
                user["id"],
                "Submission Received",
                f"'{assessment_row['title']}' submitted ({'auto-submitted on timeout' if timed_out else 'pending evaluation'}). MCQ auto-score: {round(mcq_score, 2)}.",
                "info",
            ),
        )
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (
                assessment_row["instructor_id"],
                "New Submission Pending",
                f"{user['name']} submitted '{assessment_row['title']}' for evaluation.",
                "warning",
            ),
        )
    else:
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (
                user["id"],
                "Assessment Evaluated",
                f"You scored {round(mcq_score, 2)}/{round(max_score, 2)} on '{assessment_row['title']}'.",
                "success",
            ),
        )

    db.commit()
    log_audit(
        user,
        "ASSESSMENT_SUBMITTED",
        f"Submitted '{assessment_row['title']}' (status={new_status}, score={round(mcq_score, 2)}/{round(max_score, 2)}, timeout={timed_out}).",
    )
    return {
        "status": new_status,
        "score": round(mcq_score, 2),
        "max_score": round(max_score, 2),
        "feedback": auto_feedback,
    }


def seed_sample_assessment(db_path):
    """Seeds 2 demo published assessments on first boot so Student flow works immediately."""
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    count = conn.execute("SELECT COUNT(*) AS c FROM assessments").fetchone()["c"]
    if count > 0:
        conn.close()
        return

    instructor = conn.execute(
        "SELECT id FROM users WHERE role = 'instructor' ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if not instructor:
        conn.close()
        return

    inst_id = instructor["id"]
    due_1 = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")
    due_2 = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%d")

    # Sample 1: Pure MCQ (auto-evaluates immediately to Evaluated)
    cur1 = conn.execute(
        """
        INSERT INTO assessments (title, description, subject, type, duration_minutes, tags, instructor_id, status, visibility, due_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'published', 'public', ?)
        """,
        (
            "Python Fundamentals Quiz",
            "Quick timed MCQ test covering Python data structures, functions, and HTTP basics. Auto-graded right after submission.",
            "Python",
            "MCQ",
            10,
            "python,flask,basics",
            inst_id,
            due_1,
        ),
    )
    a1_id = cur1.lastrowid
    q1_rows = [
        ("mcq", "Which data structure in Python stores unique unordered items?", ["list", "set", "tuple", "str"], ["1"], 0, 2, 0),
        ("mcq", "What HTTP status code indicates a resource was successfully created?", ["200", "201", "400", "404"], ["1"], 0, 2, 1),
        ("mcq", "Which Python types are immutable? (Select all that apply)", ["tuple", "list", "str", "dict"], ["0", "2"], 1, 2, 2),
        ("mcq", "Which library is used here to hash passwords securely?", ["json", "werkzeug.security", "sqlite3", "os"], ["1"], 0, 2, 3),
        ("mcq", "What does JWT stand for?", ["Java Web Tool", "JSON Web Token", "Joined Web Transfer", "JS Worker Tag"], ["1"], 0, 2, 4),
    ]
    for sec, prompt, opts, corr, multi, marks, idx in q1_rows:
        conn.execute(
            """
            INSERT INTO questions (assessment_id, section_type, prompt, options_json, correct_answers_json, multi_select, marks, order_index)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (a1_id, sec, prompt, json.dumps(opts), json.dumps(corr), multi, marks, idx),
        )

    # Sample 2: Mixed (MCQ + Short + Long written -> Pending evaluation)
    cur2 = conn.execute(
        """
        INSERT INTO assessments (title, description, subject, type, duration_minutes, tags, instructor_id, status, visibility, due_date)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'published', 'public', ?)
        """,
        (
            "Web Development & SQL Assessment",
            "Mixed test with auto-graded MCQs and rich-text written questions evaluated manually by your instructor.",
            "Web Development",
            "Mixed",
            20,
            "sql,web,security,api",
            inst_id,
            due_2,
        ),
    )
    a2_id = cur2.lastrowid
    q2_rows = [
        ("mcq", "Which SQL clause filters rows BEFORE grouping?", ["HAVING", "WHERE", "ORDER BY", "LIMIT"], ["1"], 0, 2, 0),
        ("mcq", "Which cookie flag blocks JavaScript from reading the JWT cookie?", ["HttpOnly", "Max-Age", "Path", "Domain"], ["0"], 0, 2, 1),
        ("short", "Explain why parameterized SQL queries (?) prevent SQL injection.", [], [], 0, 4, 2),
        ("long", "Describe the end-to-end flow of role-based authentication from login to opening a protected dashboard.", [], [], 0, 6, 3),
    ]
    for sec, prompt, opts, corr, multi, marks, idx in q2_rows:
        conn.execute(
            """
            INSERT INTO questions (assessment_id, section_type, prompt, options_json, correct_answers_json, multi_select, marks, order_index)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (a2_id, sec, prompt, json.dumps(opts), json.dumps(corr), multi, marks, idx),
        )

    conn.commit()
    conn.close()


# ---------- Student Pages ----------

@bp.route("/student/catalog")
@role_required("student")
def student_catalog():
    db = get_db()
    user = get_current_user()
    uid = user["id"]

    q = (request.args.get("q") or "").strip()
    subject = (request.args.get("subject") or "").strip()
    instructor_id = (request.args.get("instructor_id") or "").strip()
    atype = (request.args.get("type") or "").strip()
    due_filter = (request.args.get("due_date") or "").strip()

    sql = """
        SELECT a.*, u.name AS instructor_name,
               (SELECT COUNT(*) FROM questions qn WHERE qn.assessment_id = a.id) AS question_count,
               (SELECT COALESCE(SUM(marks), 0) FROM questions qn WHERE qn.assessment_id = a.id) AS total_marks,
               (SELECT s.id FROM submissions s WHERE s.assessment_id = a.id AND s.student_id = ? AND s.is_archived = 0 ORDER BY s.id DESC LIMIT 1) AS submission_id,
               (SELECT s.status FROM submissions s WHERE s.assessment_id = a.id AND s.student_id = ? AND s.is_archived = 0 ORDER BY s.id DESC LIMIT 1) AS submission_status
        FROM assessments a
        JOIN users u ON u.id = a.instructor_id
        WHERE a.status = 'published'
          AND (
            a.visibility = 'public'
            OR EXISTS (
              SELECT 1 FROM group_members gm
              WHERE gm.group_id = a.group_id AND gm.student_id = ?
            )
          )
    """
    params = [uid, uid, uid]

    if q:
        like = f"%{q}%"
        sql += " AND (a.title LIKE ? OR a.description LIKE ? OR a.tags LIKE ?)"
        params.extend([like, like, like])
    if subject:
        sql += " AND a.subject = ?"
        params.append(subject)
    if instructor_id.isdigit():
        sql += " AND a.instructor_id = ?"
        params.append(int(instructor_id))
    if atype in ("MCQ", "Written", "Mixed"):
        sql += " AND a.type = ?"
        params.append(atype)
    if due_filter:
        sql += " AND a.due_date = ?"
        params.append(due_filter)

    sql += " ORDER BY a.created_at DESC"
    rows = db.execute(sql, params).fetchall()

    subjects = [
        r["subject"]
        for r in db.execute(
            "SELECT DISTINCT subject FROM assessments WHERE status = 'published' ORDER BY subject"
        ).fetchall()
        if r["subject"]
    ]
    instructors = [
        dict(r)
        for r in db.execute(
            """
            SELECT DISTINCT u.id, u.name
            FROM users u
            JOIN assessments a ON a.instructor_id = u.id
            WHERE a.status = 'published'
            ORDER BY u.name
            """
        ).fetchall()
    ]

    return render_template(
        "catalog.html",
        active_page="catalog",
        assessments=[dict(r) for r in rows],
        subjects=subjects,
        instructors=instructors,
        filters={
            "q": q,
            "subject": subject,
            "instructor_id": instructor_id,
            "type": atype,
            "due_date": due_filter,
        },
    )


@bp.route("/student/assessment/<int:assessment_id>/take")
@role_required("student")
def take_assessment(assessment_id):
    db = get_db()
    user = get_current_user()
    uid = user["id"]

    assessment = db.execute(
        """
        SELECT a.*, u.name AS instructor_name
        FROM assessments a
        JOIN users u ON u.id = a.instructor_id
        WHERE a.id = ?
        """,
        (assessment_id,),
    ).fetchone()

    if not _can_student_access_assessment(db, uid, assessment):
        return redirect(url_for("assessments.student_catalog"))

    existing = db.execute(
        """
        SELECT * FROM submissions
        WHERE assessment_id = ? AND student_id = ? AND is_archived = 0
        ORDER BY id DESC LIMIT 1
        """,
        (assessment_id, uid),
    ).fetchone()

    if existing and existing["status"] in ("pending", "evaluated"):
        return redirect(url_for("assessments.student_submissions"))

    if not existing:
        cur = db.execute(
            """
            INSERT INTO submissions (assessment_id, student_id, status, answers_json, started_at)
            VALUES (?, ?, 'in_progress', '{}', ?)
            """,
            (assessment_id, uid, _utc_now_str()),
        )
        db.commit()
        existing = db.execute("SELECT * FROM submissions WHERE id = ?", (cur.lastrowid,)).fetchone()
        log_audit(user, "ASSESSMENT_STARTED", f"Started '{assessment['title']}'.")

    remaining_seconds = _calculate_remaining_seconds(existing, assessment["duration_minutes"])
    if remaining_seconds is not None and remaining_seconds <= 0:
        saved_answers = _safe_load_json(existing["answers_json"], {})
        _finalize_submission(db, existing, assessment, saved_answers, user, timed_out=True)
        return redirect(url_for("assessments.student_submissions"))

    q_rows = db.execute(
        """
        SELECT id, section_type, prompt, options_json, multi_select, marks, order_index
        FROM questions
        WHERE assessment_id = ?
        ORDER BY order_index ASC, id ASC
        """,
        (assessment_id,),
    ).fetchall()

    # Never send correct_answers_json to the browser!
    questions = [
        {
            "id": q["id"],
            "section_type": q["section_type"],
            "prompt": q["prompt"],
            "options": _safe_load_json(q["options_json"], []),
            "multi_select": bool(q["multi_select"]),
            "marks": float(q["marks"] or 0),
        }
        for q in q_rows
    ]
    saved_answers = _safe_load_json(existing["answers_json"], {})

    return render_template(
        "take_assessment.html",
        active_page="catalog",
        assessment=dict(assessment),
        submission_id=existing["id"],
        questions=questions,
        saved_answers=saved_answers,
        remaining_seconds=remaining_seconds,
    )


@bp.route("/student/submissions")
@role_required("student")
def student_submissions():
    db = get_db()
    user = get_current_user()

    rows = db.execute(
        """
        SELECT s.*, a.title, a.subject, a.type, u.name AS instructor_name
        FROM submissions s
        JOIN assessments a ON a.id = s.assessment_id
        JOIN users u ON u.id = a.instructor_id
        WHERE s.student_id = ? AND s.status != 'in_progress' AND s.is_archived = 0
        ORDER BY s.submitted_at DESC, s.id DESC
        """,
        (user["id"],),
    ).fetchall()

    submissions = []
    chart_labels = []
    chart_scores = []

    for r in rows:
        item = dict(r)
        max_sc = float(item["max_score"] or 0)
        sc = float(item["score"] or 0)
        item["pct"] = round((sc * 100.0 / max_sc), 1) if max_sc > 0 else 0
        submissions.append(item)

    # Chronological order for Chart.js trend graph
    for item in reversed(submissions):
        if item["status"] == "evaluated":
            chart_labels.append(item["title"][:22])
            chart_scores.append(item["pct"])

    return render_template(
        "submissions.html",
        active_page="submissions",
        submissions=submissions,
        chart_labels=chart_labels,
        chart_scores=chart_scores,
    )


# ---------- Student APIs ----------

@bp.route("/api/student/submissions/<int:submission_id>/autosave", methods=["POST"])
@role_required("student")
def api_autosave(submission_id):
    db = get_db()
    user = get_current_user()

    sub = db.execute(
        "SELECT * FROM submissions WHERE id = ? AND student_id = ? AND is_archived = 0",
        (submission_id, user["id"]),
    ).fetchone()
    if not sub:
        return jsonify({"ok": False, "error": "Submission not found."}), 404
    if sub["status"] != "in_progress":
        return jsonify({"ok": False, "error": "Assessment already submitted."}), 409

    assessment = db.execute("SELECT * FROM assessments WHERE id = ?", (sub["assessment_id"],)).fetchone()
    remaining = _calculate_remaining_seconds(sub, assessment["duration_minutes"])
    if remaining is not None and remaining <= 0:
        return jsonify({"ok": False, "error": "Time expired.", "expired": True}), 409

    data = request.get_json(silent=True) or {}
    raw_answers = data.get("answers") or {}
    if not isinstance(raw_answers, dict):
        return jsonify({"ok": False, "error": "Invalid answers payload."}), 400

    questions = db.execute(
        "SELECT id, section_type FROM questions WHERE assessment_id = ?",
        (sub["assessment_id"],),
    ).fetchall()
    cleaned = {}
    for q in questions:
        qid = str(q["id"])
        val = raw_answers.get(qid)
        if q["section_type"] == "mcq":
            cleaned[qid] = _normalize_mcq_selection(val)
        else:
            cleaned[qid] = sanitize_rich_html(val if isinstance(val, str) else "")

    db.execute(
        "UPDATE submissions SET answers_json = ? WHERE id = ?",
        (json.dumps(cleaned), submission_id),
    )
    db.commit()
    return jsonify({"ok": True, "saved_at": _utc_now_str(), "remaining_seconds": remaining})


@bp.route("/api/student/submissions/<int:submission_id>/submit", methods=["POST"])
@role_required("student")
def api_submit(submission_id):
    db = get_db()
    user = get_current_user()

    sub = db.execute(
        "SELECT * FROM submissions WHERE id = ? AND student_id = ? AND is_archived = 0",
        (submission_id, user["id"]),
    ).fetchone()
    if not sub:
        return jsonify({"ok": False, "error": "Submission not found."}), 404
    if sub["status"] != "in_progress":
        return jsonify({"ok": False, "error": "This assessment was already submitted."}), 409

    assessment = db.execute("SELECT * FROM assessments WHERE id = ?", (sub["assessment_id"],)).fetchone()
    data = request.get_json(silent=True) or {}
    raw_answers = data.get("answers")
    if not isinstance(raw_answers, dict):
        raw_answers = _safe_load_json(sub["answers_json"], {})

    remaining = _calculate_remaining_seconds(sub, assessment["duration_minutes"])
    timed_out = bool(data.get("timed_out")) or (remaining is not None and remaining <= 0)

    result = _finalize_submission(db, sub, assessment, raw_answers, user, timed_out=timed_out)
    return jsonify({
        "ok": True,
        "result": result,
        "redirect": url_for("assessments.student_submissions"),
    })


@bp.route("/api/student/submissions/<int:submission_id>", methods=["GET"])
@role_required("student")
def api_submission_detail(submission_id):
    db = get_db()
    user = get_current_user()

    sub = db.execute(
        """
        SELECT s.*, a.title, a.subject, a.type, u.name AS instructor_name
        FROM submissions s
        JOIN assessments a ON a.id = s.assessment_id
        JOIN users u ON u.id = a.instructor_id
        WHERE s.id = ? AND s.student_id = ? AND s.is_archived = 0
        """,
        (submission_id, user["id"]),
    ).fetchone()
    if not sub:
        return jsonify({"ok": False, "error": "Submission not found."}), 404

    answers = _safe_load_json(sub["answers_json"], {})
    q_rows = db.execute(
        "SELECT id, section_type, prompt, options_json, correct_answers_json, marks FROM questions WHERE assessment_id = ? ORDER BY order_index ASC, id ASC",
        (sub["assessment_id"],),
    ).fetchall()

    breakdown = []
    for q in q_rows:
        qid = str(q["id"])
        opts = _safe_load_json(q["options_json"], [])
        stu_ans = answers.get(qid, [] if q["section_type"] == "mcq" else "")
        entry = {
            "id": q["id"],
            "section_type": q["section_type"],
            "prompt": q["prompt"],
            "marks": float(q["marks"] or 0),
            "options": opts,
            "student_answer": stu_ans,
        }
        if q["section_type"] == "mcq":
            correct = _normalize_mcq_selection(_safe_load_json(q["correct_answers_json"], []))
            entry["correct_answers"] = correct
            entry["is_correct"] = _normalize_mcq_selection(stu_ans) == correct
        breakdown.append(entry)

    return jsonify({
        "ok": True,
        "submission": {
            "id": sub["id"],
            "title": sub["title"],
            "subject": sub["subject"],
            "type": sub["type"],
            "instructor_name": sub["instructor_name"],
            "status": sub["status"],
            "score": float(sub["score"] or 0),
            "max_score": float(sub["max_score"] or 0),
            "feedback": sub["feedback"] or "",
            "submitted_at": sub["submitted_at"],
            "evaluated_at": sub["evaluated_at"],
        },
        "breakdown": breakdown,
    })