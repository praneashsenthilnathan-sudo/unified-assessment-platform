from datetime import datetime, timezone
import json
import math
import sqlite3
from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from assessments import _normalize_mcq_selection, _safe_load_json, sanitize_rich_html
from auth import get_current_user, log_audit, role_required
from database import get_db

bp = Blueprint("instructor", __name__)


def _utc_now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def ensure_instructor_schema(db_path):
    """Non-destructive migration: adds manual_scores_json column to submissions if missing."""
    conn = sqlite3.connect(db_path, timeout=10)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(submissions)").fetchall()}
    if "manual_scores_json" not in cols:
        conn.execute("ALTER TABLE submissions ADD COLUMN manual_scores_json TEXT DEFAULT '{}'")
        conn.commit()
    conn.close()


def _notify_students_on_publish(db, assessment_row, instructor_name):
    if assessment_row["visibility"] == "group" and assessment_row["group_id"]:
        students = db.execute(
            """
            SELECT u.id
            FROM group_members gm
            JOIN users u ON u.id = gm.student_id
            WHERE gm.group_id = ? AND u.role = 'student' AND u.status = 'active'
            """,
            (assessment_row["group_id"],),
        ).fetchall()
    else:
        students = db.execute(
            "SELECT id FROM users WHERE role = 'student' AND status = 'active'"
        ).fetchall()

    msg = f"{instructor_name} published '{assessment_row['title']}' ({assessment_row['duration_minutes']} min)."
    if assessment_row["due_date"]:
        msg += f" Due: {assessment_row['due_date']}."

    for s in students:
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (s["id"], "New Assessment Assigned", msg, "info"),
        )


def _derive_assessment_type(questions):
    has_mcq = any(q["section_type"] == "mcq" for q in questions)
    has_written = any(q["section_type"] in ("short", "long") for q in questions)
    if has_mcq and has_written:
        return "Mixed"
    if has_written:
        return "Written"
    return "MCQ"


def _validate_questions(raw_questions, require_at_least_one=False):
    if not isinstance(raw_questions, list):
        return None, "Questions must be a list."

    cleaned = []
    for idx, q in enumerate(raw_questions):
        if not isinstance(q, dict):
            return None, f"Question {idx + 1} is invalid."

        sec = (q.get("section_type") or "").strip().lower()
        if sec not in ("mcq", "short", "long"):
            return None, f"Question {idx + 1}: invalid section type."

        prompt = (q.get("prompt") or "").strip()
        if not prompt:
            return None, f"Question {idx + 1}: question text cannot be empty."

        try:
            marks = float(q.get("marks", 1))
        except (TypeError, ValueError):
            return None, f"Question {idx + 1}: marks must be a valid number."
        if not math.isfinite(marks) or marks <= 0 or marks > 500:
            return None, f"Question {idx + 1}: marks must be between 0.5 and 500."

        qid = q.get("id")
        try:
            qid = int(qid) if qid not in (None, "", 0) else None
        except (TypeError, ValueError):
            qid = None

        if sec == "mcq":
            raw_opts = q.get("options") or []
            if not isinstance(raw_opts, list):
                return None, f"Question {idx + 1}: options must be a list."
            options = [str(o).strip() for o in raw_opts if str(o).strip() != ""]
            if len(options) < 2:
                return None, f"Question {idx + 1}: MCQ needs at least 2 non-empty options."

            multi = bool(q.get("multi_select"))
            raw_correct = q.get("correct_answers") or []
            # Re-map indices cleanly only against trimmed non-empty options if needed
            norm_corr = _normalize_mcq_selection(raw_correct)
            valid_corr = []
            for c in norm_corr:
                if c.isdigit():
                    ci = int(c)
                    if 0 <= ci < len(options):
                        valid_corr.append(str(ci))
            if not valid_corr:
                return None, f"Question {idx + 1}: pick at least one correct option."
            if not multi:
                valid_corr = valid_corr[:1]
        else:
            options = []
            valid_corr = []
            multi = False

        cleaned.append({
            "id": qid,
            "section_type": sec,
            "prompt": prompt,
            "options": options,
            "correct_answers": valid_corr,
            "multi_select": multi,
            "marks": round(marks, 2),
            "order_index": idx,
        })

    if require_at_least_one and len(cleaned) == 0:
        return None, "Add at least one question before publishing."
    return cleaned, None


def _get_instructor_groups(db, instructor_id):
    rows = db.execute(
        """
        SELECT g.id, g.name, g.created_at,
               (SELECT COUNT(*) FROM group_members gm WHERE gm.group_id = g.id) AS member_count
        FROM student_groups g
        WHERE g.instructor_id = ?
        ORDER BY g.name ASC
        """,
        (instructor_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _save_assessment_payload(db, user, data, existing_id=None):
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    subject = (data.get("subject") or "General").strip() or "General"
    tags = (data.get("tags") or "").strip()
    due_date = (data.get("due_date") or "").strip()
    status = (data.get("status") or "draft").strip().lower()
    visibility = (data.get("visibility") or "public").strip().lower()

    if len(title) < 3:
        return None, ("Title must be at least 3 characters.", 400)
    if len(title) > 160:
        return None, ("Title must be under 160 characters.", 400)
    if status not in ("draft", "published", "archived"):
        return None, ("Invalid assessment status.", 400)
    if visibility not in ("public", "group"):
        return None, ("Invalid visibility option.", 400)

    try:
        duration = int(data.get("duration_minutes", 30))
    except (TypeError, ValueError):
        return None, ("Duration must be a whole number of minutes.", 400)
    if duration < 1 or duration > 300:
        return None, ("Duration must be between 1 and 300 minutes.", 400)

    group_id = None
    if visibility == "group":
        raw_gid = data.get("group_id")
        try:
            group_id = int(raw_gid)
        except (TypeError, ValueError):
            return None, ("Please choose a student group.", 400)
        grp = db.execute(
            "SELECT id FROM student_groups WHERE id = ? AND instructor_id = ?",
            (group_id, user["id"]),
        ).fetchone()
        if not grp:
            return None, ("Selected group was not found.", 404)

    questions, q_err = _validate_questions(
        data.get("questions") or [],
        require_at_least_one=(status == "published"),
    )
    if q_err:
        return None, (q_err, 400)

    atype = _derive_assessment_type(questions) if questions else "MCQ"
    now_str = _utc_now_str()
    prev_status = None

    if existing_id is None:
        cur = db.execute(
            """
            INSERT INTO assessments (
                title, description, subject, type, duration_minutes, tags,
                instructor_id, status, visibility, group_id, due_date, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title, description, subject[:80], atype, duration, tags[:200],
                user["id"], status, visibility, group_id, due_date[:20], now_str, now_str,
            ),
        )
        assessment_id = cur.lastrowid
    else:
        existing = db.execute(
            "SELECT * FROM assessments WHERE id = ? AND instructor_id = ?",
            (existing_id, user["id"]),
        ).fetchone()
        if not existing:
            return None, ("Assessment not found.", 404)
        prev_status = existing["status"]
        assessment_id = existing_id
        db.execute(
            """
            UPDATE assessments
            SET title = ?, description = ?, subject = ?, type = ?,
                duration_minutes = ?, tags = ?, status = ?, visibility = ?,
                group_id = ?, due_date = ?, updated_at = ?
            WHERE id = ? AND instructor_id = ?
            """,
            (
                title, description, subject[:80], atype, duration, tags[:200],
                status, visibility, group_id, due_date[:20], now_str,
                assessment_id, user["id"],
            ),
        )

    # Preserve existing question IDs so active/past submission answer maps stay intact
    existing_qids = {
        r["id"]
        for r in db.execute(
            "SELECT id FROM questions WHERE assessment_id = ?", (assessment_id,)
        ).fetchall()
    }
    kept_qids = set()

    for q in questions:
        if q["id"] and q["id"] in existing_qids:
            db.execute(
                """
                UPDATE questions
                SET section_type = ?, prompt = ?, options_json = ?,
                    correct_answers_json = ?, multi_select = ?, marks = ?, order_index = ?
                WHERE id = ? AND assessment_id = ?
                """,
                (
                    q["section_type"],
                    q["prompt"],
                    json.dumps(q["options"]),
                    json.dumps(q["correct_answers"]),
                    1 if q["multi_select"] else 0,
                    q["marks"],
                    q["order_index"],
                    q["id"],
                    assessment_id,
                ),
            )
            kept_qids.add(q["id"])
        else:
            qcur = db.execute(
                """
                INSERT INTO questions (
                    assessment_id, section_type, prompt, options_json,
                    correct_answers_json, multi_select, marks, order_index
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    assessment_id,
                    q["section_type"],
                    q["prompt"],
                    json.dumps(q["options"]),
                    json.dumps(q["correct_answers"]),
                    1 if q["multi_select"] else 0,
                    q["marks"],
                    q["order_index"],
                ),
            )
            kept_qids.add(qcur.lastrowid)

    to_delete = existing_qids - kept_qids
    if to_delete:
        placeholders = ",".join("?" for _ in to_delete)
        db.execute(
            f"DELETE FROM questions WHERE assessment_id = ? AND id IN ({placeholders})",
            [assessment_id, *to_delete],
        )

    if status == "published" and prev_status != "published":
        fresh_row = db.execute(
            "SELECT * FROM assessments WHERE id = ?", (assessment_id,)
        ).fetchone()
        _notify_students_on_publish(db, fresh_row, user["name"])

    db.commit()
    action = "ASSESSMENT_CREATED" if existing_id is None else "ASSESSMENT_UPDATED"
    log_audit(
        user,
        action,
        f"{'Created' if existing_id is None else 'Updated'} '{title}' ({status}, {len(questions)} Q, {atype}).",
    )
    return {"id": assessment_id, "status": status, "type": atype}, None


# ---------- Instructor Pages ----------

@bp.route("/instructor/assessments")
@role_required("instructor")
def manage_assessments():
    db = get_db()
    user = get_current_user()
    uid = user["id"]

    q = (request.args.get("q") or "").strip()
    status_filter = (request.args.get("status") or "").strip().lower()

    sql = """
        SELECT a.*, g.name AS group_name,
               (SELECT COUNT(*) FROM questions qn WHERE qn.assessment_id = a.id) AS question_count,
               (SELECT COALESCE(SUM(marks), 0) FROM questions qn WHERE qn.assessment_id = a.id) AS total_marks,
               (SELECT COUNT(*) FROM submissions s WHERE s.assessment_id = a.id AND s.status != 'in_progress' AND s.is_archived = 0) AS submission_count,
               (SELECT COUNT(*) FROM submissions s WHERE s.assessment_id = a.id AND s.status = 'pending' AND s.is_archived = 0) AS pending_count
        FROM assessments a
        LEFT JOIN student_groups g ON g.id = a.group_id
        WHERE a.instructor_id = ?
    """
    params = [uid]
    if q:
        like = f"%{q}%"
        sql += " AND (a.title LIKE ? OR a.subject LIKE ? OR a.tags LIKE ?)"
        params.extend([like, like, like])
    if status_filter in ("draft", "published", "archived"):
        sql += " AND a.status = ?"
        params.append(status_filter)

    sql += " ORDER BY a.updated_at DESC, a.id DESC"
    rows = db.execute(sql, params).fetchall()

    return render_template(
        "instructor_manage.html",
        active_page="manage",
        assessments=[dict(r) for r in rows],
        filters={"q": q, "status": status_filter},
    )


@bp.route("/instructor/assessments/new")
@role_required("instructor")
def new_assessment():
    db = get_db()
    user = get_current_user()
    groups = _get_instructor_groups(db, user["id"])
    return render_template(
        "instructor_builder.html",
        active_page="create",
        groups=groups,
        existing_assessment=None,
    )


@bp.route("/instructor/assessments/<int:assessment_id>/edit")
@role_required("instructor")
def edit_assessment(assessment_id):
    db = get_db()
    user = get_current_user()

    assessment = db.execute(
        "SELECT * FROM assessments WHERE id = ? AND instructor_id = ?",
        (assessment_id, user["id"]),
    ).fetchone()
    if not assessment:
        return redirect(url_for("instructor.manage_assessments"))

    q_rows = db.execute(
        "SELECT * FROM questions WHERE assessment_id = ? ORDER BY order_index ASC, id ASC",
        (assessment_id,),
    ).fetchall()

    questions = [
        {
            "id": q["id"],
            "section_type": q["section_type"],
            "prompt": q["prompt"],
            "options": _safe_load_json(q["options_json"], []),
            "correct_answers": _safe_load_json(q["correct_answers_json"], []),
            "multi_select": bool(q["multi_select"]),
            "marks": float(q["marks"] or 1),
        }
        for q in q_rows
    ]

    payload = dict(assessment)
    payload["questions"] = questions
    groups = _get_instructor_groups(db, user["id"])

    return render_template(
        "instructor_builder.html",
        active_page="manage",
        groups=groups,
        existing_assessment=payload,
    )


@bp.route("/instructor/evaluate")
@role_required("instructor")
def evaluate_submissions():
    db = get_db()
    user = get_current_user()
    uid = user["id"]

    assessment_id = (request.args.get("assessment_id") or "").strip()
    status_filter = (request.args.get("status") or "").strip().lower()
    q = (request.args.get("q") or "").strip()

    sql = """
        SELECT s.*, a.title AS assessment_title, a.subject, a.type,
               u.name AS student_name, u.email AS student_email
        FROM submissions s
        JOIN assessments a ON a.id = s.assessment_id
        JOIN users u ON u.id = s.student_id
        WHERE a.instructor_id = ? AND s.status != 'in_progress' AND s.is_archived = 0
    """
    params = [uid]
    if assessment_id.isdigit():
        sql += " AND a.id = ?"
        params.append(int(assessment_id))
    if status_filter in ("pending", "evaluated"):
        sql += " AND s.status = ?"
        params.append(status_filter)
    if q:
        like = f"%{q}%"
        sql += " AND (u.name LIKE ? OR u.email LIKE ? OR a.title LIKE ?)"
        params.extend([like, like, like])

    sql += " ORDER BY CASE WHEN s.status = 'pending' THEN 0 ELSE 1 END, s.submitted_at DESC, s.id DESC"
    rows = db.execute(sql, params).fetchall()

    my_assessments = [
        dict(r)
        for r in db.execute(
            "SELECT id, title FROM assessments WHERE instructor_id = ? ORDER BY title ASC",
            (uid,),
        ).fetchall()
    ]

    submissions = []
    for r in rows:
        item = dict(r)
        max_sc = float(item["max_score"] or 0)
        sc = float(item["score"] or 0)
        item["pct"] = round((sc * 100.0 / max_sc), 1) if max_sc > 0 else 0
        submissions.append(item)

    return render_template(
        "instructor_evaluate.html",
        active_page="evaluate",
        submissions=submissions,
        my_assessments=my_assessments,
        filters={"assessment_id": assessment_id, "status": status_filter, "q": q},
    )


@bp.route("/instructor/students")
@role_required("instructor")
def students_overview():
    db = get_db()
    user = get_current_user()
    uid = user["id"]

    q = (request.args.get("q") or "").strip()
    scope = (request.args.get("scope") or "all").strip().lower()

    sql = """
        SELECT u.id, u.name, u.email, u.institute_code, u.status,
               COUNT(CASE WHEN a.id IS NOT NULL AND s.status != 'in_progress' THEN 1 END) AS attempts,
               COUNT(CASE WHEN a.id IS NOT NULL AND s.status = 'pending' THEN 1 END) AS pending,
               COUNT(CASE WHEN a.id IS NOT NULL AND s.status = 'evaluated' THEN 1 END) AS evaluated,
               AVG(CASE WHEN a.id IS NOT NULL AND s.status = 'evaluated' AND s.max_score > 0
                        THEN (s.score * 100.0 / s.max_score) END) AS avg_pct
        FROM users u
        LEFT JOIN submissions s ON s.student_id = u.id AND s.is_archived = 0
        LEFT JOIN assessments a ON a.id = s.assessment_id AND a.instructor_id = ?
        WHERE u.role = 'student'
    """
    params = [uid]
    if q:
        like = f"%{q}%"
        sql += " AND (u.name LIKE ? OR u.email LIKE ? OR u.institute_code LIKE ?)"
        params.extend([like, like, like])

    sql += " GROUP BY u.id"
    if scope == "attempted":
        sql += " HAVING attempts > 0"
    sql += " ORDER BY attempts DESC, u.name ASC"

    students = []
    for r in db.execute(sql, params).fetchall():
        d = dict(r)
        d["avg_pct"] = round(d["avg_pct"], 1) if d["avg_pct"] is not None else None
        students.append(d)

    all_active_students = [
        dict(r)
        for r in db.execute(
            "SELECT id, name, email FROM users WHERE role = 'student' AND status = 'active' ORDER BY name ASC"
        ).fetchall()
    ]

    groups = _get_instructor_groups(db, uid)
    for g in groups:
        g["members"] = [
            dict(r)
            for r in db.execute(
                """
                SELECT u.id, u.name, u.email
                FROM group_members gm
                JOIN users u ON u.id = gm.student_id
                WHERE gm.group_id = ?
                ORDER BY u.name ASC
                """,
                (g["id"],),
            ).fetchall()
        ]

    return render_template(
        "instructor_students.html",
        active_page="groups",
        students=students,
        all_active_students=all_active_students,
        groups=groups,
        filters={"q": q, "scope": scope},
    )


# ---------- Instructor APIs: Assessments ----------

@bp.route("/api/instructor/assessments", methods=["POST"])
@role_required("instructor")
def api_create_assessment():
    db = get_db()
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    result, err = _save_assessment_payload(db, user, data, existing_id=None)
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    return jsonify({
        "ok": True,
        "assessment": result,
        "redirect": url_for("instructor.manage_assessments"),
    }), 201


@bp.route("/api/instructor/assessments/<int:assessment_id>", methods=["PUT"])
@role_required("instructor")
def api_update_assessment(assessment_id):
    db = get_db()
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    result, err = _save_assessment_payload(db, user, data, existing_id=assessment_id)
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    return jsonify({
        "ok": True,
        "assessment": result,
        "redirect": url_for("instructor.manage_assessments"),
    })


@bp.route("/api/instructor/assessments/<int:assessment_id>/status", methods=["POST"])
@role_required("instructor")
def api_toggle_assessment_status(assessment_id):
    db = get_db()
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().lower()
    if new_status not in ("draft", "published", "archived"):
        return jsonify({"ok": False, "error": "Invalid status."}), 400

    row = db.execute(
        "SELECT * FROM assessments WHERE id = ? AND instructor_id = ?",
        (assessment_id, user["id"]),
    ).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "Assessment not found."}), 404

    if new_status == "published":
        q_count = db.execute(
            "SELECT COUNT(*) AS c FROM questions WHERE assessment_id = ?",
            (assessment_id,),
        ).fetchone()["c"]
        if q_count == 0:
            return jsonify({"ok": False, "error": "Add at least 1 question before publishing."}), 400

    db.execute(
        "UPDATE assessments SET status = ?, updated_at = ? WHERE id = ?",
        (new_status, _utc_now_str(), assessment_id),
    )
    if new_status == "published" and row["status"] != "published":
        _notify_students_on_publish(db, row, user["name"])
    db.commit()
    log_audit(user, "ASSESSMENT_STATUS", f"Set '{row['title']}' status to {new_status}.")
    return jsonify({"ok": True, "status": new_status})


@bp.route("/api/instructor/assessments/<int:assessment_id>", methods=["DELETE"])
@role_required("instructor")
def api_delete_assessment(assessment_id):
    db = get_db()
    user = get_current_user()
    row = db.execute(
        "SELECT id, title FROM assessments WHERE id = ? AND instructor_id = ?",
        (assessment_id, user["id"]),
    ).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "Assessment not found."}), 404

    db.execute("DELETE FROM assessments WHERE id = ? AND instructor_id = ?", (assessment_id, user["id"]))
    db.commit()
    log_audit(user, "ASSESSMENT_DELETED", f"Deleted assessment '{row['title']}'.")
    return jsonify({"ok": True})


# ---------- Instructor APIs: Evaluate Submissions ----------

@bp.route("/api/instructor/submissions/<int:submission_id>", methods=["GET"])
@role_required("instructor")
def api_get_submission_for_grading(submission_id):
    db = get_db()
    user = get_current_user()

    sub = db.execute(
        """
        SELECT s.*, a.title, a.subject, a.type, u.name AS student_name, u.email AS student_email
        FROM submissions s
        JOIN assessments a ON a.id = s.assessment_id
        JOIN users u ON u.id = s.student_id
        WHERE s.id = ? AND a.instructor_id = ? AND s.is_archived = 0
        """,
        (submission_id, user["id"]),
    ).fetchone()
    if not sub:
        return jsonify({"ok": False, "error": "Submission not found."}), 404

    answers = _safe_load_json(sub["answers_json"], {})
    manual_scores = _safe_load_json(sub["manual_scores_json"] if "manual_scores_json" in sub.keys() else "{}", {})
    q_rows = db.execute(
        "SELECT * FROM questions WHERE assessment_id = ? ORDER BY order_index ASC, id ASC",
        (sub["assessment_id"],),
    ).fetchall()

    items = []
    mcq_auto_score = 0.0
    max_score = 0.0

    for q in q_rows:
        qid = str(q["id"])
        marks = float(q["marks"] or 0)
        max_score += marks
        opts = _safe_load_json(q["options_json"], [])
        stu_ans = answers.get(qid, [] if q["section_type"] == "mcq" else "")

        entry = {
            "id": q["id"],
            "section_type": q["section_type"],
            "prompt": q["prompt"],
            "marks": marks,
            "options": opts,
        }

        if q["section_type"] == "mcq":
            selected = _normalize_mcq_selection(stu_ans)
            correct = _normalize_mcq_selection(_safe_load_json(q["correct_answers_json"], []))
            is_correct = bool(selected and selected == correct)
            awarded = marks if is_correct else 0.0
            mcq_auto_score += awarded
            entry.update({
                "student_answer": selected,
                "correct_answers": correct,
                "is_correct": is_correct,
                "awarded_score": round(awarded, 2),
            })
        else:
            prev_val = manual_scores.get(qid)
            entry.update({
                "student_answer": sanitize_rich_html(stu_ans if isinstance(stu_ans, str) else ""),
                "awarded_score": float(prev_val) if prev_val is not None else 0.0,
            })
        items.append(entry)

    return jsonify({
        "ok": True,
        "submission": {
            "id": sub["id"],
            "title": sub["title"],
            "subject": sub["subject"],
            "student_name": sub["student_name"],
            "student_email": sub["student_email"],
            "status": sub["status"],
            "score": float(sub["score"] or 0),
            "max_score": round(max_score, 2),
            "mcq_auto_score": round(mcq_auto_score, 2),
            "feedback": sub["feedback"] or "",
            "submitted_at": sub["submitted_at"],
        },
        "items": items,
    })


@bp.route("/api/instructor/submissions/<int:submission_id>/evaluate", methods=["POST"])
@role_required("instructor")
def api_evaluate_submission(submission_id):
    db = get_db()
    user = get_current_user()

    sub = db.execute(
        """
        SELECT s.*, a.title, a.instructor_id
        FROM submissions s
        JOIN assessments a ON a.id = s.assessment_id
        WHERE s.id = ? AND a.instructor_id = ? AND s.is_archived = 0
        """,
        (submission_id, user["id"]),
    ).fetchone()
    if not sub:
        return jsonify({"ok": False, "error": "Submission not found."}), 404

    data = request.get_json(silent=True) or {}
    written_scores_in = data.get("written_scores") or {}
    feedback = (data.get("feedback") or "").strip()[:2000]

    answers = _safe_load_json(sub["answers_json"], {})
    q_rows = db.execute(
        "SELECT * FROM questions WHERE assessment_id = ? ORDER BY order_index ASC, id ASC",
        (sub["assessment_id"],),
    ).fetchall()

    mcq_score = 0.0
    written_total = 0.0
    max_score = 0.0
    saved_manual = {}

    for q in q_rows:
        qid = str(q["id"])
        marks = float(q["marks"] or 0)
        max_score += marks
        if q["section_type"] == "mcq":
            selected = _normalize_mcq_selection(answers.get(qid, []))
            correct = _normalize_mcq_selection(_safe_load_json(q["correct_answers_json"], []))
            if selected and selected == correct:
                mcq_score += marks
        else:
            raw_val = written_scores_in.get(qid, 0)
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"Invalid score entered for a written question."}), 400
            if not math.isfinite(val) or val < 0 or val > marks:
                return jsonify({"ok": False, "error": f"Written score must be between 0 and {marks}."}), 400
            val = round(val, 2)
            saved_manual[qid] = val
            written_total += val

    total_score = round(mcq_score + written_total, 2)
    max_score = round(max_score, 2)
    now_str = _utc_now_str()

    db.execute(
        """
        UPDATE submissions
        SET status = 'evaluated',
            score = ?,
            max_score = ?,
            manual_scores_json = ?,
            feedback = ?,
            evaluated_at = ?,
            evaluated_by = ?
        WHERE id = ?
        """,
        (total_score, max_score, json.dumps(saved_manual), feedback, now_str, user["id"], submission_id),
    )
    db.execute(
        """
        INSERT INTO notifications (user_id, title, message, type)
        VALUES (?, ?, ?, ?)
        """,
        (
            sub["student_id"],
            "Submission Evaluated",
            f"Your '{sub['title']}' submission was graded: {total_score} / {max_score}.",
            "success",
        ),
    )
    db.commit()

    log_audit(
        user,
        "SUBMISSION_EVALUATED",
        f"Evaluated submission #{submission_id} for '{sub['title']}' ({total_score}/{max_score}).",
    )
    return jsonify({
        "ok": True,
        "score": total_score,
        "max_score": max_score,
        "status": "evaluated",
    })


# ---------- Instructor APIs: Student Groups ----------

@bp.route("/api/instructor/groups", methods=["POST"])
@role_required("instructor")
def api_create_group():
    db = get_db()
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if len(name) < 2 or len(name) > 80:
        return jsonify({"ok": False, "error": "Group name must be 2 to 80 characters."}), 400

    cur = db.execute(
        "INSERT INTO student_groups (name, instructor_id) VALUES (?, ?)",
        (name, user["id"]),
    )
    db.commit()
    log_audit(user, "GROUP_CREATED", f"Created student group '{name}'.")
    return jsonify({"ok": True, "id": cur.lastrowid, "name": name}), 201


@bp.route("/api/instructor/groups/<int:group_id>", methods=["DELETE"])
@role_required("instructor")
def api_delete_group(group_id):
    db = get_db()
    user = get_current_user()
    grp = db.execute(
        "SELECT id, name FROM student_groups WHERE id = ? AND instructor_id = ?",
        (group_id, user["id"]),
    ).fetchone()
    if not grp:
        return jsonify({"ok": False, "error": "Group not found."}), 404

    db.execute("DELETE FROM student_groups WHERE id = ? AND instructor_id = ?", (group_id, user["id"]))
    db.commit()
    log_audit(user, "GROUP_DELETED", f"Deleted student group '{grp['name']}'.")
    return jsonify({"ok": True})


@bp.route("/api/instructor/groups/<int:group_id>/members", methods=["POST"])
@role_required("instructor")
def api_add_group_member(group_id):
    db = get_db()
    user = get_current_user()
    grp = db.execute(
        "SELECT id, name FROM student_groups WHERE id = ? AND instructor_id = ?",
        (group_id, user["id"]),
    ).fetchone()
    if not grp:
        return jsonify({"ok": False, "error": "Group not found."}), 404

    data = request.get_json(silent=True) or {}
    try:
        student_id = int(data.get("student_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Choose a valid student."}), 400

    student = db.execute(
        "SELECT id, name FROM users WHERE id = ? AND role = 'student'",
        (student_id,),
    ).fetchone()
    if not student:
        return jsonify({"ok": False, "error": "Student not found."}), 404

    db.execute(
        "INSERT OR IGNORE INTO group_members (group_id, student_id) VALUES (?, ?)",
        (group_id, student_id),
    )
    db.execute(
        """
        INSERT INTO notifications (user_id, title, message, type)
        VALUES (?, ?, ?, ?)
        """,
        (student_id, "Added to Student Group", f"{user['name']} added you to '{grp['name']}'.", "info"),
    )
    db.commit()
    return jsonify({"ok": True})


@bp.route("/api/instructor/groups/<int:group_id>/members/<int:student_id>", methods=["DELETE"])
@role_required("instructor")
def api_remove_group_member(group_id, student_id):
    db = get_db()
    user = get_current_user()
    grp = db.execute(
        "SELECT id FROM student_groups WHERE id = ? AND instructor_id = ?",
        (group_id, user["id"]),
    ).fetchone()
    if not grp:
        return jsonify({"ok": False, "error": "Group not found."}), 404

    db.execute(
        "DELETE FROM group_members WHERE group_id = ? AND student_id = ?",
        (group_id, student_id),
    )
    db.commit()
    return jsonify({"ok": True})