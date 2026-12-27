import csv
from datetime import datetime, timezone
import io
import os
import re
import uuid
from flask import Blueprint, Response, current_app, jsonify, render_template, request
from werkzeug.security import generate_password_hash

from auth import get_current_user, log_audit, role_required
from database import get_branding, get_db

bp = Blueprint("admin", __name__)

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _utc_now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_utc(ts_str):
    if not ts_str:
        return None
    try:
        return datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _csv_safe(value):
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _is_valid_image_header(file_storage):
    pos = file_storage.stream.tell()
    header = file_storage.stream.read(16)
    file_storage.stream.seek(pos)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header.startswith(b"\xff\xd8\xff"):
        return True
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return True
    return False


def _detect_anomalies(db):
    alerts = []

    # 1. Bulk submissions: >= 3 completed submissions by same student within 10 minutes
    sub_rows = db.execute(
        """
        SELECT s.id, s.student_id, u.name AS student_name, u.email AS student_email,
               s.started_at, s.submitted_at, a.title AS assessment_title
        FROM submissions s
        JOIN users u ON u.id = s.student_id
        JOIN assessments a ON a.id = s.assessment_id
        WHERE s.status != 'in_progress' AND s.submitted_at != ''
        ORDER BY s.student_id ASC, s.submitted_at ASC
        """
    ).fetchall()

    by_student = {}
    for row in sub_rows:
        by_student.setdefault(row["student_id"], []).append(row)

    for _sid, items in by_student.items():
        stamps = []
        for it in items:
            sub_dt = _parse_utc(it["submitted_at"])
            start_dt = _parse_utc(it["started_at"])
            if sub_dt:
                stamps.append((sub_dt, it))
            # 2. Timing irregularity: submitted in under 30 seconds
            if sub_dt and start_dt:
                elapsed = (sub_dt - start_dt).total_seconds()
                if 0 <= elapsed < 30:
                    alerts.append({
                        "severity": "warning",
                        "title": "Unusually Fast Submission",
                        "message": f"{it['student_name']} submitted '{it['assessment_title']}' in {int(elapsed)}s.",
                        "time": it["submitted_at"],
                    })

        for i in range(len(stamps) - 2):
            delta = (stamps[i + 2][0] - stamps[i][0]).total_seconds()
            if 0 <= delta <= 600:
                stu = stamps[i][1]
                alerts.append({
                    "severity": "high",
                    "title": "Bulk Submission Spike",
                    "message": f"{stu['student_name']} ({stu['student_email']}) submitted 3+ tests within {max(1, int(delta // 60))} min.",
                    "time": stamps[i + 2][1]["submitted_at"],
                })
                break

    # 3. Repeated failed logins (>= 3 per detail or IP in recent 500 logs)
    fail_rows = db.execute(
        """
        SELECT details, ip_address, created_at
        FROM audit_logs
        WHERE action = 'LOGIN_FAILED'
        ORDER BY id DESC
        LIMIT 500
        """
    ).fetchall()
    by_ip = {}
    for fr in fail_rows:
        ip = fr["ip_address"] or "unknown"
        by_ip.setdefault(ip, []).append(fr["created_at"])

    for ip, times in by_ip.items():
        if len(times) >= 3:
            alerts.append({
                "severity": "high",
                "title": "Repeated Failed Logins",
                "message": f"{len(times)} failed login attempts detected from IP {ip}.",
                "time": times[0],
            })

    # 4. Blocked suspended account attempts
    blocked = db.execute(
        """
        SELECT COUNT(*) AS cnt, MAX(created_at) AS last_at
        FROM audit_logs
        WHERE action = 'LOGIN_BLOCKED'
        """
    ).fetchone()
    if blocked and blocked["cnt"] > 0:
        alerts.append({
            "severity": "warning",
            "title": "Suspended Login Attempts",
            "message": f"{blocked['cnt']} blocked login attempt(s) by suspended accounts.",
            "time": blocked["last_at"] or "",
        })

    alerts.sort(key=lambda a: (0 if a["severity"] == "high" else 1, a["time"]), reverse=False)
    return alerts[:12]


def _build_logs_query(args, limit=250):
    q = (args.get("q") or "").strip()
    role = (args.get("role") or "").strip().lower()
    action = (args.get("action") or "").strip().upper()
    date_from = (args.get("date_from") or "").strip()
    date_to = (args.get("date_to") or "").strip()

    sql = "SELECT id, user_name, user_role, action, details, ip_address, created_at FROM audit_logs WHERE 1=1"
    params = []

    if q:
        like = f"%{q}%"
        sql += " AND (user_name LIKE ? OR action LIKE ? OR details LIKE ? OR ip_address LIKE ?)"
        params.extend([like, like, like, like])
    if role in ("student", "instructor", "admin", "guest", "system"):
        sql += " AND user_role = ?"
        params.append(role)
    if action:
        sql += " AND action = ?"
        params.append(action)
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date_from):
        sql += " AND date(created_at) >= ?"
        params.append(date_from)
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date_to):
        sql += " AND date(created_at) <= ?"
        params.append(date_to)

    sql += " ORDER BY id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"

    filters = {
        "q": q,
        "role": role,
        "action": action,
        "date_from": date_from,
        "date_to": date_to,
    }
    return sql, params, filters


# ---------- Admin Pages ----------

@bp.route("/admin/users")
@role_required("admin")
def manage_users():
    db = get_db()
    q = (request.args.get("q") or "").strip()
    role_filter = (request.args.get("role") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()

    sql = """
        SELECT u.id, u.name, u.email, u.role, u.institute_code, u.status, u.created_at,
               (SELECT COUNT(*) FROM submissions s WHERE s.student_id = u.id AND s.status != 'in_progress' AND s.is_archived = 0) AS sub_count,
               (SELECT COUNT(*) FROM assessments a WHERE a.instructor_id = u.id AND a.status != 'archived') AS test_count
        FROM users u
        WHERE 1=1
    """
    params = []
    if q:
        like = f"%{q}%"
        sql += " AND (u.name LIKE ? OR u.email LIKE ? OR u.institute_code LIKE ?)"
        params.extend([like, like, like])
    if role_filter in ("student", "instructor", "admin"):
        sql += " AND u.role = ?"
        params.append(role_filter)
    if status_filter in ("active", "suspended"):
        sql += " AND u.status = ?"
        params.append(status_filter)

    sql += " ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'instructor' THEN 1 ELSE 2 END, u.created_at DESC"
    users = [dict(r) for r in db.execute(sql, params).fetchall()]

    counts = {
        "total": db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"],
        "students": db.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'student'").fetchone()["c"],
        "instructors": db.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'instructor'").fetchone()["c"],
        "suspended": db.execute("SELECT COUNT(*) AS c FROM users WHERE status = 'suspended'").fetchone()["c"],
    }

    return render_template(
        "admin_users.html",
        active_page="admin_users",
        users=users,
        counts=counts,
        filters={"q": q, "role": role_filter, "status": status_filter},
    )


@bp.route("/admin/assessments")
@role_required("admin")
def oversight():
    db = get_db()
    q = (request.args.get("q") or "").strip()
    status_filter = (request.args.get("status") or "").strip().lower()
    flagged_filter = (request.args.get("flagged") or "").strip().lower()

    # Detect duplicate titles among non-archived assessments
    dup_rows = db.execute(
        """
        SELECT LOWER(TRIM(title)) AS norm_title, COUNT(*) AS cnt
        FROM assessments
        WHERE status != 'archived'
        GROUP BY norm_title
        HAVING cnt > 1
        """
    ).fetchall()
    duplicate_titles = {r["norm_title"] for r in dup_rows if r["norm_title"]}

    sql = """
        SELECT a.*, u.name AS instructor_name, u.email AS instructor_email,
               (SELECT COUNT(*) FROM questions qn WHERE qn.assessment_id = a.id) AS question_count,
               (SELECT COUNT(*) FROM submissions s WHERE s.assessment_id = a.id AND s.status != 'in_progress') AS submission_count
        FROM assessments a
        JOIN users u ON u.id = a.instructor_id
        WHERE 1=1
    """
    params = []
    if q:
        like = f"%{q}%"
        sql += " AND (a.title LIKE ? OR a.subject LIKE ? OR u.name LIKE ? OR a.tags LIKE ?)"
        params.extend([like, like, like, like])
    if status_filter in ("draft", "published", "archived"):
        sql += " AND a.status = ?"
        params.append(status_filter)
    if flagged_filter == "yes":
        sql += " AND a.is_flagged = 1"

    sql += " ORDER BY a.is_flagged DESC, a.updated_at DESC, a.id DESC"
    items = []
    for r in db.execute(sql, params).fetchall():
        d = dict(r)
        norm = (d["title"] or "").strip().lower()
        d["is_duplicate"] = d["status"] != "archived" and norm in duplicate_titles
        items.append(d)

    if flagged_filter == "duplicate":
        items = [it for it in items if it["is_duplicate"]]

    summary = {
        "total": db.execute("SELECT COUNT(*) AS c FROM assessments").fetchone()["c"],
        "published": db.execute("SELECT COUNT(*) AS c FROM assessments WHERE status = 'published'").fetchone()["c"],
        "flagged": db.execute("SELECT COUNT(*) AS c FROM assessments WHERE is_flagged = 1").fetchone()["c"],
        "archived": db.execute("SELECT COUNT(*) AS c FROM assessments WHERE status = 'archived'").fetchone()["c"],
        "duplicates": len(duplicate_titles),
    }

    return render_template(
        "admin_oversight.html",
        active_page="admin_oversight",
        assessments=items,
        summary=summary,
        filters={"q": q, "status": status_filter, "flagged": flagged_filter},
    )


@bp.route("/admin/logs")
@role_required("admin")
def logs_and_reports():
    db = get_db()
    sql, params, filters = _build_logs_query(request.args, limit=250)
    logs = [dict(r) for r in db.execute(sql, params).fetchall()]
    actions = [
        r["action"]
        for r in db.execute("SELECT DISTINCT action FROM audit_logs ORDER BY action ASC").fetchall()
    ]
    anomalies = _detect_anomalies(db)

    return render_template(
        "admin_logs.html",
        active_page="admin_logs",
        logs=logs,
        actions=actions,
        anomalies=anomalies,
        filters=filters,
    )


@bp.route("/admin/logs/export.csv")
@role_required("admin")
def export_logs_csv():
    db = get_db()
    sql, params, _filters = _build_logs_query(request.args, limit=5000)
    rows = db.execute(sql, params).fetchall()

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["ID", "User", "Role", "Action", "Details", "IP Address", "Timestamp (UTC)"])
    for r in rows:
        writer.writerow([
            r["id"],
            _csv_safe(r["user_name"]),
            _csv_safe(r["user_role"]),
            _csv_safe(r["action"]),
            _csv_safe(r["details"]),
            _csv_safe(r["ip_address"]),
            _csv_safe(r["created_at"]),
        ])

    admin_user = get_current_user()
    log_audit(admin_user, "LOGS_EXPORTED", f"Exported {len(rows)} audit log rows to CSV.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    return Response(
        out.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=uap_audit_logs_{stamp}.csv"},
    )


@bp.route("/admin/settings")
@role_required("admin")
def platform_settings():
    db = get_db()
    stats = {
        "users": db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"],
        "assessments": db.execute("SELECT COUNT(*) AS c FROM assessments WHERE status != 'archived'").fetchone()["c"],
        "archived_assessments": db.execute("SELECT COUNT(*) AS c FROM assessments WHERE status = 'archived'").fetchone()["c"],
        "submissions": db.execute("SELECT COUNT(*) AS c FROM submissions WHERE is_archived = 0").fetchone()["c"],
        "archived_submissions": db.execute("SELECT COUNT(*) AS c FROM submissions WHERE is_archived = 1").fetchone()["c"],
        "logs": db.execute("SELECT COUNT(*) AS c FROM audit_logs").fetchone()["c"],
    }
    return render_template(
        "admin_settings.html",
        active_page="admin_settings",
        branding=get_branding(db),
        stats=stats,
    )


# ---------- Admin APIs: Users ----------

@bp.route("/api/admin/users", methods=["POST"])
@role_required("admin")
def api_create_user():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    role = (data.get("role") or "student").strip().lower()
    institute_code = (data.get("institute_code") or "").strip()[:40]

    if len(name) < 2:
        return jsonify({"ok": False, "error": "Name must be at least 2 characters."}), 400
    if not EMAIL_REGEX.match(email):
        return jsonify({"ok": False, "error": "Enter a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"ok": False, "error": "Password must be at least 6 characters."}), 400
    if role not in ("student", "instructor"):
        return jsonify({"ok": False, "error": "Admin can create Student or Instructor accounts only."}), 400

    db = get_db()
    if db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
        return jsonify({"ok": False, "error": "Email already exists."}), 409

    cur = db.execute(
        """
        INSERT INTO users (name, email, password_hash, role, institute_code, status)
        VALUES (?, ?, ?, ?, ?, 'active')
        """,
        (name, email, generate_password_hash(password), role, institute_code),
    )
    db.execute(
        """
        INSERT INTO notifications (user_id, title, message, type)
        VALUES (?, ?, ?, ?)
        """,
        (cur.lastrowid, "Account Created by Admin", f"Your {role.title()} account is ready to use.", "info"),
    )
    db.commit()
    log_audit(admin, "USER_CREATED", f"Created {role} account ({email}).")
    return jsonify({"ok": True, "id": cur.lastrowid}), 201


@bp.route("/api/admin/users/<int:user_id>/role", methods=["POST"])
@role_required("admin")
def api_update_user_role(user_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    new_role = (data.get("role") or "").strip().lower()

    if new_role not in ("student", "instructor"):
        return jsonify({"ok": False, "error": "Role can only be changed to Student or Instructor."}), 400

    db = get_db()
    target = db.execute("SELECT id, name, email, role FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target["role"] == "admin":
        return jsonify({"ok": False, "error": "Admin account roles cannot be modified here."}), 403

    db.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
    db.execute(
        """
        INSERT INTO notifications (user_id, title, message, type)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, "Role Updated", f"Your platform role was updated to {new_role.title()}.", "warning"),
    )
    db.commit()
    log_audit(admin, "USER_ROLE_UPDATED", f"Changed {target['email']} role: {target['role']} -> {new_role}.")
    return jsonify({"ok": True, "role": new_role})


@bp.route("/api/admin/users/<int:user_id>/status", methods=["POST"])
@role_required("admin")
def api_update_user_status(user_id):
    admin = get_current_user()
    if user_id == admin["id"]:
        return jsonify({"ok": False, "error": "You cannot suspend your own account."}), 400

    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().lower()
    if new_status not in ("active", "suspended"):
        return jsonify({"ok": False, "error": "Invalid account status."}), 400

    db = get_db()
    target = db.execute("SELECT id, name, email, role FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target["role"] == "admin":
        return jsonify({"ok": False, "error": "Other admin accounts cannot be suspended here."}), 403

    db.execute("UPDATE users SET status = ? WHERE id = ?", (new_status, user_id))
    db.commit()
    log_audit(admin, "USER_STATUS_UPDATED", f"Set {target['email']} status to {new_status}.")
    return jsonify({"ok": True, "status": new_status})


@bp.route("/api/admin/users/<int:user_id>", methods=["DELETE"])
@role_required("admin")
def api_delete_user(user_id):
    admin = get_current_user()
    if user_id == admin["id"]:
        return jsonify({"ok": False, "error": "You cannot delete your own account."}), 400

    db = get_db()
    target = db.execute("SELECT id, email, role FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if target["role"] == "admin":
        return jsonify({"ok": False, "error": "Admin accounts cannot be deleted from here."}), 403

    db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    db.commit()
    log_audit(admin, "USER_DELETED", f"Deleted {target['role']} account ({target['email']}).")
    return jsonify({"ok": True})


# ---------- Admin APIs: Assessment Oversight ----------

@bp.route("/api/admin/assessments/<int:assessment_id>/flag", methods=["POST"])
@role_required("admin")
def api_flag_assessment(assessment_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    flagged = 1 if data.get("is_flagged") else 0
    reason = (data.get("reason") or "").strip()[:300]

    db = get_db()
    row = db.execute("SELECT id, title, instructor_id FROM assessments WHERE id = ?", (assessment_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "Assessment not found."}), 404

    db.execute(
        "UPDATE assessments SET is_flagged = ?, flag_reason = ?, updated_at = ? WHERE id = ?",
        (flagged, reason if flagged else "", _utc_now_str(), assessment_id),
    )
    if flagged:
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (
                row["instructor_id"],
                "Assessment Flagged by Admin",
                f"'{row['title']}' was flagged for review. {('Reason: ' + reason) if reason else ''}".strip(),
                "warning",
            ),
        )
    db.commit()
    log_audit(
        admin,
        "ASSESSMENT_FLAGGED" if flagged else "ASSESSMENT_UNFLAGGED",
        f"{'Flagged' if flagged else 'Unflagged'} '{row['title']}'. {reason}".strip(),
    )
    return jsonify({"ok": True, "is_flagged": bool(flagged)})


@bp.route("/api/admin/assessments/<int:assessment_id>/status", methods=["POST"])
@role_required("admin")
def api_admin_assessment_status(assessment_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().lower()
    if new_status not in ("draft", "published", "archived"):
        return jsonify({"ok": False, "error": "Invalid status."}), 400

    db = get_db()
    row = db.execute("SELECT id, title FROM assessments WHERE id = ?", (assessment_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "Assessment not found."}), 404

    db.execute(
        "UPDATE assessments SET status = ?, updated_at = ? WHERE id = ?",
        (new_status, _utc_now_str(), assessment_id),
    )
    db.commit()
    log_audit(admin, "ADMIN_ASSESSMENT_STATUS", f"Set '{row['title']}' status to {new_status}.")
    return jsonify({"ok": True, "status": new_status})


@bp.route("/api/admin/assessments/<int:assessment_id>", methods=["DELETE"])
@role_required("admin")
def api_admin_delete_assessment(assessment_id):
    admin = get_current_user()
    db = get_db()
    row = db.execute("SELECT id, title FROM assessments WHERE id = ?", (assessment_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "Assessment not found."}), 404

    db.execute("DELETE FROM assessments WHERE id = ?", (assessment_id,))
    db.commit()
    log_audit(admin, "ADMIN_ASSESSMENT_DELETED", f"Deleted assessment '{row['title']}'.")
    return jsonify({"ok": True})


# ---------- Admin APIs: Branding, Announcements, Archive & Reset ----------

@bp.route("/api/admin/branding", methods=["POST"])
@role_required("admin")
def api_update_branding():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get("institute_name") or "").strip()
    if len(name) < 2 or len(name) > 80:
        return jsonify({"ok": False, "error": "Institute name must be 2 to 80 characters."}), 400

    db = get_db()
    db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('institute_name', ?)",
        (name,),
    )
    db.commit()
    log_audit(admin, "BRANDING_UPDATED", f"Updated institute name to '{name}'.")
    return jsonify({"ok": True, "institute_name": name})


@bp.route("/api/admin/branding/logo", methods=["POST"])
@role_required("admin")
def api_upload_branding_logo():
    admin = get_current_user()
    file = request.files.get("logo")
    if not file or not file.filename:
        return jsonify({"ok": False, "error": "Please select an image file."}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return jsonify({"ok": False, "error": "Allowed formats: PNG, JPG, JPEG, WEBP."}), 400
    if not _is_valid_image_header(file):
        return jsonify({"ok": False, "error": "Invalid image file content."}), 400

    upload_dir = os.path.abspath(current_app.config["UPLOAD_FOLDER"])
    filename = f"brand_logo_{uuid.uuid4().hex[:10]}{ext}"
    dest_path = os.path.abspath(os.path.join(upload_dir, filename))
    if not dest_path.startswith(upload_dir + os.sep):
        return jsonify({"ok": False, "error": "Invalid upload path."}), 400

    file.save(dest_path)

    db = get_db()
    old_row = db.execute("SELECT value FROM settings WHERE key = 'institute_logo'").fetchone()
    old_logo = old_row["value"] if old_row else ""
    if old_logo.startswith("/static/uploads/"):
        old_path = os.path.abspath(os.path.join(upload_dir, os.path.basename(old_logo)))
        if old_path.startswith(upload_dir + os.sep) and os.path.exists(old_path) and old_path != dest_path:
            try:
                os.remove(old_path)
            except OSError:
                pass

    logo_url = f"/static/uploads/{filename}"
    db.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES ('institute_logo', ?)",
        (logo_url,),
    )
    db.commit()
    log_audit(admin, "LOGO_UPDATED", "Uploaded new institute logo.")
    return jsonify({"ok": True, "institute_logo": logo_url})


@bp.route("/api/admin/branding/logo", methods=["DELETE"])
@role_required("admin")
def api_remove_branding_logo():
    admin = get_current_user()
    upload_dir = os.path.abspath(current_app.config["UPLOAD_FOLDER"])
    db = get_db()
    old_row = db.execute("SELECT value FROM settings WHERE key = 'institute_logo'").fetchone()
    old_logo = old_row["value"] if old_row else ""
    if old_logo.startswith("/static/uploads/"):
        old_path = os.path.abspath(os.path.join(upload_dir, os.path.basename(old_logo)))
        if old_path.startswith(upload_dir + os.sep) and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('institute_logo', '')")
    db.commit()
    log_audit(admin, "LOGO_REMOVED", "Removed institute logo.")
    return jsonify({"ok": True})


@bp.route("/api/admin/announcements", methods=["POST"])
@role_required("admin")
def api_send_announcement():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()[:100]
    message = (data.get("message") or "").strip()[:500]
    target = (data.get("target") or "all").strip().lower()

    if len(title) < 2 or len(message) < 3:
        return jsonify({"ok": False, "error": "Enter both announcement title and message."}), 400
    if target not in ("all", "student", "instructor"):
        return jsonify({"ok": False, "error": "Invalid target audience."}), 400

    db = get_db()
    if target == "all":
        recipients = db.execute("SELECT id FROM users WHERE status = 'active'").fetchall()
    else:
        recipients = db.execute(
            "SELECT id FROM users WHERE role = ? AND status = 'active'",
            (target,),
        ).fetchall()

    for r in recipients:
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, 'warning')
            """,
            (r["id"], title, message),
        )
    db.commit()
    log_audit(admin, "ANNOUNCEMENT_SENT", f"Broadcast '{title}' to {target} ({len(recipients)} users).")
    return jsonify({"ok": True, "recipients": len(recipients)})


@bp.route("/api/admin/data/archive", methods=["POST"])
@role_required("admin")
def api_archive_old_data():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    before_date = (data.get("before_date") or "").strip()
    confirm_text = (data.get("confirm") or "").strip().upper()

    if confirm_text != "ARCHIVE":
        return jsonify({"ok": False, "error": "Type ARCHIVE to confirm."}), 400
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", before_date):
        return jsonify({"ok": False, "error": "Choose a valid cutoff date."}), 400

    db = get_db()
    a_cur = db.execute(
        """
        UPDATE assessments
        SET status = 'archived', updated_at = ?
        WHERE status != 'archived'
          AND (date(created_at) < ? OR (due_date != '' AND due_date < ?))
        """,
        (_utc_now_str(), before_date, before_date),
    )
    s_cur = db.execute(
        """
        UPDATE submissions
        SET is_archived = 1
        WHERE is_archived = 0
          AND date(COALESCE(NULLIF(submitted_at, ''), started_at)) < ?
        """,
        (before_date,),
    )
    db.commit()
    log_audit(
        admin,
        "DATA_ARCHIVED",
        f"Archived {a_cur.rowcount} assessment(s) and {s_cur.rowcount} submission(s) before {before_date}.",
    )
    return jsonify({
        "ok": True,
        "archived_assessments": a_cur.rowcount,
        "archived_submissions": s_cur.rowcount,
    })


@bp.route("/api/admin/data/reset", methods=["POST"])
@role_required("admin")
def api_reset_test_data():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    confirm_text = (data.get("confirm") or "").strip().upper()
    include_assessments = bool(data.get("include_assessments"))

    if confirm_text != "RESET":
        return jsonify({"ok": False, "error": "Type RESET to confirm."}), 400

    db = get_db()
    sub_count = db.execute("SELECT COUNT(*) AS c FROM submissions").fetchone()["c"]
    db.execute("DELETE FROM submissions")

    a_count = 0
    if include_assessments:
        a_count = db.execute("SELECT COUNT(*) AS c FROM assessments").fetchone()["c"]
        db.execute("DELETE FROM assessments")
        db.execute("DELETE FROM student_groups")

    db.execute(
        """
        INSERT INTO notifications (user_id, title, message, type)
        VALUES (?, ?, ?, 'warning')
        """,
        (
            admin["id"],
            "Test Data Reset",
            f"Removed {sub_count} submission(s){f' and {a_count} assessment(s)' if include_assessments else ''}. User accounts preserved.",
        ),
    )
    db.commit()
    log_audit(
        admin,
        "DATA_RESET",
        f"Cleared {sub_count} submission(s), include_assessments={include_assessments} ({a_count} deleted).",
    )
    return jsonify({
        "ok": True,
        "deleted_submissions": sub_count,
        "deleted_assessments": a_count,
    })