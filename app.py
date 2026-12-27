import hmac
import os
import re
import uuid
from flask import (
    Flask,
    Response,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from admin import bp as admin_bp
from assessments import bp as assessments_bp, seed_sample_assessment
from auth import (
    create_token,
    get_current_user,
    get_dashboard_url,
    log_audit,
    login_required,
    role_required,
)
from database import close_db, get_branding, get_db, init_db
from instructor import bp as instructor_bp, ensure_instructor_schema

load_dotenv()

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _set_auth_cookie(response, token):
    response.set_cookie(
        "access_token",
        token,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        max_age=24 * 60 * 60,
        path="/",
    )
    return response


def _clear_auth_cookie(response):
    response.delete_cookie("access_token", path="/")
    return response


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


def _build_role_stats(db, user):
    uid = user["id"]
    role = user["role"]

    if role == "student":
        taken = db.execute(
            "SELECT COUNT(*) AS c FROM submissions WHERE student_id = ? AND status != 'in_progress' AND is_archived = 0",
            (uid,),
        ).fetchone()["c"]
        pending = db.execute(
            "SELECT COUNT(*) AS c FROM submissions WHERE student_id = ? AND status = 'pending' AND is_archived = 0",
            (uid,),
        ).fetchone()["c"]
        evaluated = db.execute(
            "SELECT COUNT(*) AS c FROM submissions WHERE student_id = ? AND status = 'evaluated' AND is_archived = 0",
            (uid,),
        ).fetchone()["c"]
        avg_row = db.execute(
            """
            SELECT AVG(CASE WHEN max_score > 0 THEN (score * 100.0 / max_score) ELSE 0 END) AS avg_pct
            FROM submissions
            WHERE student_id = ? AND status = 'evaluated' AND is_archived = 0
            """,
            (uid,),
        ).fetchone()
        avg_score = round(avg_row["avg_pct"], 1) if avg_row and avg_row["avg_pct"] is not None else 0
        available = db.execute(
            """
            SELECT COUNT(*) AS c FROM assessments a
            WHERE a.status = 'published'
              AND (
                a.visibility = 'public'
                OR EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = a.group_id AND gm.student_id = ?)
              )
            """,
            (uid,),
        ).fetchone()["c"]
        return [
            {"label": "Assessments Taken", "value": taken, "sub": "Completed attempts", "color": "indigo"},
            {"label": "Average Score", "value": f"{avg_score}%", "sub": f"{evaluated} evaluated", "color": "emerald"},
            {"label": "Pending Evaluation", "value": pending, "sub": "Awaiting feedback", "color": "amber"},
            {"label": "Available Tests", "value": available, "sub": "Ready to start", "color": "sky"},
        ]

    if role == "instructor":
        total_created = db.execute(
            "SELECT COUNT(*) AS c FROM assessments WHERE instructor_id = ? AND status != 'archived'",
            (uid,),
        ).fetchone()["c"]
        published = db.execute(
            "SELECT COUNT(*) AS c FROM assessments WHERE instructor_id = ? AND status = 'published'",
            (uid,),
        ).fetchone()["c"]
        drafts = db.execute(
            "SELECT COUNT(*) AS c FROM assessments WHERE instructor_id = ? AND status = 'draft'",
            (uid,),
        ).fetchone()["c"]
        pending_reviews = db.execute(
            """
            SELECT COUNT(*) AS c
            FROM submissions s
            JOIN assessments a ON a.id = s.assessment_id
            WHERE a.instructor_id = ? AND s.status = 'pending' AND s.is_archived = 0
            """,
            (uid,),
        ).fetchone()["c"]
        return [
            {"label": "Total Assessments", "value": total_created, "sub": f"{published} published", "color": "indigo"},
            {"label": "Pending Evaluations", "value": pending_reviews, "sub": "Needs review", "color": "amber"},
            {"label": "Saved Drafts", "value": drafts, "sub": "Not yet published", "color": "sky"},
            {"label": "Published Tests", "value": published, "sub": "Live for students", "color": "emerald"},
        ]

    active_students = db.execute(
        "SELECT COUNT(*) AS c FROM users WHERE role = 'student' AND status = 'active'"
    ).fetchone()["c"]
    active_instructors = db.execute(
        "SELECT COUNT(*) AS c FROM users WHERE role = 'instructor' AND status = 'active'"
    ).fetchone()["c"]
    total_assessments = db.execute(
        "SELECT COUNT(*) AS c FROM assessments WHERE status != 'archived'"
    ).fetchone()["c"]
    flagged = db.execute(
        "SELECT COUNT(*) AS c FROM assessments WHERE is_flagged = 1"
    ).fetchone()["c"]
    return [
        {"label": "Active Students", "value": active_students, "sub": "Registered learners", "color": "indigo"},
        {"label": "Active Instructors", "value": active_instructors, "sub": "Faculty accounts", "color": "emerald"},
        {"label": "Total Assessments", "value": total_assessments, "sub": "Across platform", "color": "sky"},
        {"label": "Flagged Items", "value": flagged, "sub": "Needs oversight", "color": "rose"},
    ]


def _generate_uap_bot_reply(db, user, message, lang="en", attachment_name=""):
    text = (message or "").strip().lower()
    role = user["role"]
    tanglish = lang == "ta-en"

    if attachment_name and not text:
        if tanglish:
            return f"'{attachment_name}' attach aayirukku! UAP Assistant ippo direct file OCR/grading pannaadhu — assessment notes or question help venum-na text-la kelu, naan guide panren."
        return f"I received '{attachment_name}'. Direct file OCR/grading isn't enabled in chat yet — type your question about this assessment or platform feature and I'll help."

    stats = _build_role_stats(db, user)
    stats_line = " | ".join(f"{s['label']}: {s['value']}" for s in stats)

    if any(k in text for k in ["hi", "hello", "hey", "vanakkam", "hai"]):
        if tanglish:
            return f"Vanakkam {user['name']}! Naan UAP Assistant. Un {role} workspace stats, Calendar, Assessments, Admin panel, profile, illa settings pathi edhu venalum kelu."
        return f"Hi {user['name']}! I'm your UAP Assistant. Ask me about your {role} stats, Calendar, Assessments, Admin tools, profile settings, or navigation."

    if any(k in text for k in ["stat", "score", "pending", "count", "summary", "progress", "eval", "status", "result", "report"]):
        if tanglish:
            return f"Un live {role} snapshot (SQLite): {stats_line}. Student graph My Submissions-la, Instructor grading Evaluate-la, CSV export Admin Logs-la live-ah irukku!"
        return f"Here is your live {role} summary from the database: {stats_line}. Charts live in My Submissions, grading in Evaluate Submissions, and CSV exports in Admin Logs."

    if any(k in text for k in ["profile", "photo", "avatar", "pic", "image", "dp", "name", "password"]):
        if tanglish:
            return "Profile page (/profile) open panni un Name, Institute Code, Profile Photo (PNG/JPG/WEBP, max 5 MB), and Password change pannikkalam. Email & Role security-kaga locked-ah irukkum."
        return "Open My Profile (/profile) to update your Name, Institute Code, Profile Photo (PNG/JPG/WEBP, max 5 MB), or Password. Email and Role are locked for security."

    if any(k in text for k in ["dark", "light", "theme", "mode", "language", "lang", "tamil", "tanglish", "english", "setting"]):
        if tanglish:
            return "Settings page (/settings)-la Dark/Light mode and English/Tanglish toggle irukku — refresh pannalum localStorage-la save aagi persist aagum. Top bar button-la irundhum theme maathalam."
        return "Visit Settings (/settings) to switch between Dark/Light mode and English/Tanglish labels. Preferences persist in your browser via localStorage."

    if any(k in text for k in ["calendar", "due", "schedule", "upcoming", "deadline", "date"]):
        if tanglish:
            return "Calendar page (/calendar) open pannu — Students upcoming test due dates, Instructors pending evaluations, Admins flagged & platform deadlines paakkalam!"
        return "Open Calendar (/calendar) to view upcoming assessment due dates, pending evaluations, or platform-wide flagged deadlines depending on your role."

    if any(k in text for k in ["apk", "android", "mobile", "phone", "median", "app", "install", "swipe", "nav"]):
        if tanglish:
            return "UAP mobile-first app feel-ku ready-ah irukku — floating bottom nav bar, left/right swipe switching, live camera modal, and /manifest.json attach pannirukkom. Median.co-la Render URL potta Android APK build pannalam."
        return "UAP is mobile-ready with the floating bottom navigation bar, swipe transitions, live camera modal, and /manifest.json. Deploy on Render and paste the HTTPS URL into Median.co to generate your APK."

    if any(k in text for k in ["mcq", "written", "test", "exam", "quiz", "assessment", "timer", "auto-save", "autosave", "quill", "catalog", "create", "build", "grade"]):
        if tanglish:
            return "Student Engine (/student/catalog + Timed Quill.js + Auto-Save + Chart.js) & Instructor Engine (Builder, Manage, Evaluate, Student Groups) rendume LIVE!"
        return "Both the Student Engine (Catalog, Timed Quill.js Test UI, Auto-Save, Chart.js) and Instructor Engine (Dynamic Builder, Manage, Evaluate, Student Groups) are live!"

    if any(k in text for k in ["admin", "audit", "log", "suspend", "brand", "logo", "csv", "flag", "group", "anomaly", "archive", "reset", "announce"]):
        if tanglish:
            return "Admin Control Panel full-ah LIVE: User Management (/admin/users), Assessment Oversight & Duplicate Check (/admin/assessments), Audit Logs + CSV + Anomaly Alerts (/admin/logs), Branding & Archive/Reset (/admin/settings)."
        return "The Admin Control Panel is fully live: Users (/admin/users), Oversight & Duplicates (/admin/assessments), Audit Logs + CSV + Anomaly Alerts (/admin/logs), and Branding/Announcements/Archive/Reset (/admin/settings)."

    if any(k in text for k in ["logout", "sign out", "signout", "exit"]):
        if tanglish:
            return "Sidebar keel-la irukkura Sign Out button illa Settings page-la irukkura Sign Out click pannuna JWT cookie clear aagi Audit Log-la logout record aagum."
        return "Click Sign Out at the bottom of the sidebar or inside Settings to clear your JWT cookie securely and record the logout event in the audit log."

    if any(k in text for k in ["help", "feature", "what can", "enna", "menu", "guide"]):
        if tanglish:
            return "Enkitta indha vishayangal kelu: 'my stats', 'calendar', 'assessment builder', 'admin logs / csv', 'profile photo', 'dark mode / tanglish', illa 'android apk'."
        return "Try asking me: 'my stats', 'calendar', 'assessment builder', 'admin logs or csv', 'profile photo', 'dark mode or language', or 'Android APK'."

    prefix = f"(Attachment noted: {attachment_name}) " if attachment_name else ""
    if tanglish:
        return f"{prefix}Naan UAP Assessment Assistant mattum dhaan da — tests, scores, calendar, admin tools, profile, and settings pathi mattum help pannuven. 'my stats' illa 'help' nu type panni try pannu!"
    return f"{prefix}I'm strictly scoped to the Unified Assessment Platform (assessments, scores, calendar, admin tools, profile, and settings). Try asking 'my stats' or 'help'!"


def create_app():
    app = Flask(__name__)
    # Respect Render reverse proxy headers (X-Forwarded-Proto / X-Forwarded-For)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")
    app.config["JWT_SECRET"] = os.environ.get("JWT_SECRET", "dev-jwt-secret-change-me")
    app.config["ADMIN_INVITE_CODE"] = os.environ.get("ADMIN_INVITE_CODE", "UAP-ADMIN-2026")
    app.config["DATABASE"] = os.path.join(app.instance_path, "uap.db")
    app.config["UPLOAD_FOLDER"] = os.path.join(app.root_path, "static", "uploads")
    app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    init_db(app.config["DATABASE"])
    ensure_instructor_schema(app.config["DATABASE"])
    seed_sample_assessment(app.config["DATABASE"])
    app.teardown_appcontext(close_db)

    app.register_blueprint(assessments_bp)
    app.register_blueprint(instructor_bp)
    app.register_blueprint(admin_bp)

    @app.errorhandler(413)
    def file_too_large(_e):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "File is too large. Maximum allowed size is 5 MB."}), 413
        return "File too large (max 5 MB).", 413

    @app.context_processor
    def inject_globals():
        db = get_db()
        user = get_current_user()
        unread_count = 0
        if user:
            row = db.execute(
                "SELECT COUNT(*) AS cnt FROM notifications WHERE user_id = ? AND is_read = 0",
                (user["id"],),
            ).fetchone()
            unread_count = row["cnt"] if row else 0
        return {
            "current_user": user,
            "branding": get_branding(db),
            "unread_count": unread_count,
            "dashboard_url": get_dashboard_url(user["role"]) if user else url_for("login_page"),
        }

    # ---------- PWA Manifest & Icon ----------

    @app.route("/manifest.json")
    def manifest():
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "manifest.json",
            mimetype="application/manifest+json",
        )

    @app.route("/icon.svg")
    def app_icon():
        svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
          <rect width="192" height="192" rx="44" fill="#4f46e5"/>
          <text x="96" y="126" text-anchor="middle" font-family="Inter, Arial, sans-serif" font-size="96" font-weight="700" fill="#ffffff">U</text>
        </svg>"""
        return Response(svg, mimetype="image/svg+xml")

    # ---------- Root & Auth Pages ----------

    @app.route("/")
    def home():
        user = get_current_user()
        if user:
            return redirect(url_for("home_page"))
        return redirect(url_for("login_page"))

    @app.route("/login")
    def login_page():
        user = get_current_user()
        if user:
            return redirect(url_for("home_page"))
        return render_template("auth.html", mode="login")

    @app.route("/signup")
    def signup_page():
        user = get_current_user()
        if user:
            return redirect(url_for("home_page"))
        return render_template("auth.html", mode="signup")

    @app.route("/logout")
    def logout_page():
        user = get_current_user()
        if user:
            log_audit(user, "LOGOUT", "User signed out via web.")
        resp = make_response(redirect(url_for("login_page")))
        return _clear_auth_cookie(resp)

    @app.route("/health")
    def health():
        return jsonify({"status": "healthy"}), 200

    # ---------- Auth APIs ----------

    @app.route("/api/auth/signup", methods=["POST"])
    def api_signup():
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        role = (data.get("role") or "student").strip().lower()
        institute_code = (data.get("institute_code") or "").strip()
        admin_code = (data.get("admin_code") or "").strip()

        if len(name) < 2:
            return jsonify({"ok": False, "error": "Name must be at least 2 characters."}), 400
        if not EMAIL_REGEX.match(email):
            return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400
        if len(password) < 6:
            return jsonify({"ok": False, "error": "Password must be at least 6 characters."}), 400
        if role not in ("student", "instructor", "admin"):
            return jsonify({"ok": False, "error": "Invalid role selected."}), 400

        if role == "admin":
            expected = app.config.get("ADMIN_INVITE_CODE", "")
            if not admin_code or not hmac.compare_digest(admin_code, expected):
                return jsonify({
                    "ok": False,
                    "error": "Invalid Admin Invite Code. Contact the platform administrator."
                }), 403

        db = get_db()
        existing = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            return jsonify({"ok": False, "error": "An account with this email already exists."}), 409

        cur = db.execute(
            """
            INSERT INTO users (name, email, password_hash, role, institute_code)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, email, generate_password_hash(password), role, institute_code),
        )
        new_id = cur.lastrowid
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (
                new_id,
                "Account Created",
                f"Welcome {name}! Your {role.title()} workspace is now active.",
                "success",
            ),
        )
        db.commit()

        user = db.execute(
            "SELECT id, name, email, role, institute_code, avatar, status FROM users WHERE id = ?",
            (new_id,),
        ).fetchone()
        user_dict = dict(user)
        log_audit(user_dict, "SIGNUP", f"New {role} registered ({email}).")

        token = create_token(user_dict)
        resp = make_response(jsonify({
            "ok": True,
            "user": user_dict,
            "redirect": url_for("home_page"),
        }), 201)
        return _set_auth_cookie(resp, token)

    @app.route("/api/auth/login", methods=["POST"])
    def api_login():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""

        if not email or not password:
            return jsonify({"ok": False, "error": "Email and password are required."}), 400

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not user:
            log_audit(None, "LOGIN_FAILED", f"Email not found: {email}")
            return jsonify({"ok": False, "error": "Email not found. Please check or sign up."}), 401

        if user["status"] == "suspended":
            log_audit(dict(user), "LOGIN_BLOCKED", "Suspended account attempted login.")
            return jsonify({
                "ok": False,
                "error": "Your account has been suspended. Please contact the Admin."
            }), 403

        if not check_password_hash(user["password_hash"], password):
            log_audit(dict(user), "LOGIN_FAILED", f"Incorrect password for {email}")
            return jsonify({"ok": False, "error": "Incorrect password. Please try again."}), 401

        user_dict = {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "role": user["role"],
            "institute_code": user["institute_code"],
            "avatar": user["avatar"],
            "status": user["status"],
        }
        log_audit(user_dict, "LOGIN", f"{user_dict['role'].title()} signed in.")

        token = create_token(user_dict)
        resp = make_response(jsonify({
            "ok": True,
            "user": user_dict,
            "redirect": url_for("home_page"),
        }))
        return _set_auth_cookie(resp, token)

    @app.route("/api/auth/logout", methods=["POST"])
    def api_logout():
        user = get_current_user()
        if user:
            log_audit(user, "LOGOUT", "User signed out via API.")
        resp = make_response(jsonify({"ok": True, "redirect": url_for("login_page")}))
        return _clear_auth_cookie(resp)

    @app.route("/api/auth/me", methods=["GET"])
    @login_required
    def api_me():
        return jsonify({"ok": True, "user": get_current_user()})

    # ---------- Home Page (Above Dashboard) ----------

    @app.route("/home")
    @login_required
    def home_page():
        db = get_db()
        user = get_current_user()
        stats = _build_role_stats(db, user)
        recent_notifs = db.execute(
            """
            SELECT title, message, type, is_read, created_at
            FROM notifications
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 4
            """,
            (user["id"],),
        ).fetchall()
        return render_template(
            "home.html",
            active_page="home",
            stats=stats,
            recent_notifs=[dict(n) for n in recent_notifs],
        )

    # ---------- Role-Based Dashboards ----------

    @app.route("/student-dashboard")
    @role_required("student")
    def student_dashboard():
        db = get_db()
        user = get_current_user()
        stats = _build_role_stats(db, user)
        recent = db.execute(
            """
            SELECT a.id, a.title, a.subject, a.type, a.duration_minutes, a.due_date, u.name AS instructor_name
            FROM assessments a
            JOIN users u ON u.id = a.instructor_id
            WHERE a.status = 'published'
              AND (
                a.visibility = 'public'
                OR EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = a.group_id AND gm.student_id = ?)
              )
            ORDER BY a.created_at DESC
            LIMIT 5
            """,
            (user["id"],),
        ).fetchall()
        return render_template(
            "dashboard.html",
            active_page="dashboard",
            stats=stats,
            recent_items=[dict(r) for r in recent],
            role_heading=f"Welcome back, {user['name']}",
            role_subtitle="Track your assessments, scores, and pending evaluations in one place.",
            section_title="Recently Published Assessments",
            empty_msg="No assessments published yet. Open Assessment Catalog to check again soon.",
        )

    @app.route("/instructor-dashboard")
    @role_required("instructor")
    def instructor_dashboard():
        db = get_db()
        user = get_current_user()
        stats = _build_role_stats(db, user)
        recent = db.execute(
            """
            SELECT id, title, subject, type, status, duration_minutes, created_at
            FROM assessments
            WHERE instructor_id = ?
            ORDER BY updated_at DESC
            LIMIT 5
            """,
            (user["id"],),
        ).fetchall()
        return render_template(
            "dashboard.html",
            active_page="dashboard",
            stats=stats,
            recent_items=[dict(r) for r in recent],
            role_heading=f"Instructor Hub — {user['name']}",
            role_subtitle="Create multi-section assessments, assign student groups, and evaluate submissions.",
            section_title="Your Recent Assessments",
            empty_msg="You haven't created any assessments yet. Click '+ Create New Assessment' to start.",
        )

    @app.route("/admin-dashboard")
    @role_required("admin")
    def admin_dashboard():
        db = get_db()
        stats = _build_role_stats(db, get_current_user())
        logs = db.execute(
            """
            SELECT user_name, user_role, action, details, ip_address, created_at
            FROM audit_logs
            ORDER BY id DESC
            LIMIT 8
            """
        ).fetchall()
        return render_template(
            "dashboard.html",
            active_page="dashboard",
            stats=stats,
            recent_items=[dict(r) for r in logs],
            role_heading="Admin Command Center",
            role_subtitle="Monitor users, oversee assessments, inspect audit logs, and configure branding.",
            section_title="Recent Audit Activity",
            empty_msg="No activity logs recorded yet.",
        )

    # ---------- Shared Calendar View ----------

    @app.route("/calendar")
    @login_required
    def calendar_page():
        return render_template("calendar.html", active_page="calendar")

    @app.route("/api/calendar/events", methods=["GET"])
    @login_required
    def api_calendar_events():
        db = get_db()
        user = get_current_user()
        role = user["role"]
        events = []

        if role == "student":
            rows = db.execute(
                """
                SELECT a.id, a.title, a.subject, a.type, a.duration_minutes, a.due_date,
                       u.name AS instructor_name,
                       (SELECT s.status FROM submissions s WHERE s.assessment_id = a.id AND s.student_id = ? AND s.is_archived = 0 ORDER BY s.id DESC LIMIT 1) AS sub_status
                FROM assessments a
                JOIN users u ON u.id = a.instructor_id
                WHERE a.status = 'published'
                  AND a.due_date != ''
                  AND (
                    a.visibility = 'public'
                    OR EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = a.group_id AND gm.student_id = ?)
                  )
                ORDER BY a.due_date ASC
                """,
                (user["id"], user["id"]),
            ).fetchall()
            for r in rows:
                st = r["sub_status"] or "upcoming"
                events.append({
                    "id": r["id"],
                    "date": r["due_date"],
                    "title": r["title"],
                    "meta": f"{r['subject']} · {r['type']} · {r['duration_minutes']} min",
                    "badge": "Evaluated" if st == "evaluated" else ("Pending" if st == "pending" else ("In Progress" if st == "in_progress" else "Upcoming")),
                    "tone": "emerald" if st == "evaluated" else ("amber" if st in ("pending", "in_progress") else "indigo"),
                    "url": url_for("assessments.student_submissions") if st in ("pending", "evaluated") else url_for("assessments.take_assessment", assessment_id=r["id"]),
                })

        elif role == "instructor":
            rows = db.execute(
                """
                SELECT a.id, a.title, a.subject, a.type, a.status, a.due_date,
                       (SELECT COUNT(*) FROM submissions s WHERE s.assessment_id = a.id AND s.status = 'pending' AND s.is_archived = 0) AS pending_count
                FROM assessments a
                WHERE a.instructor_id = ? AND a.due_date != '' AND a.status != 'archived'
                ORDER BY a.due_date ASC
                """,
                (user["id"],),
            ).fetchall()
            for r in rows:
                pending_n = r["pending_count"] or 0
                events.append({
                    "id": r["id"],
                    "date": r["due_date"],
                    "title": r["title"],
                    "meta": f"{r['subject']} · {r['status'].title()} · {pending_n} pending eval",
                    "badge": f"{pending_n} Pending" if pending_n > 0 else r["status"].title(),
                    "tone": "amber" if pending_n > 0 else ("emerald" if r["status"] == "published" else "sky"),
                    "url": url_for("instructor.evaluate_submissions", assessment_id=r["id"]) if pending_n > 0 else url_for("instructor.edit_assessment", assessment_id=r["id"]),
                })

        else:
            rows = db.execute(
                """
                SELECT a.id, a.title, a.subject, a.status, a.due_date, a.is_flagged, u.name AS instructor_name
                FROM assessments a
                JOIN users u ON u.id = a.instructor_id
                WHERE a.due_date != '' AND a.status != 'archived'
                ORDER BY a.due_date ASC
                """
            ).fetchall()
            for r in rows:
                flagged = bool(r["is_flagged"])
                events.append({
                    "id": r["id"],
                    "date": r["due_date"],
                    "title": r["title"],
                    "meta": f"{r['subject']} · By {r['instructor_name']}",
                    "badge": "Flagged" if flagged else r["status"].title(),
                    "tone": "rose" if flagged else "indigo",
                    "url": url_for("admin.oversight", q=r["title"]),
                })

        return jsonify({"ok": True, "events": events})

    # ---------- Profile & Settings Pages ----------

    @app.route("/profile")
    @login_required
    def profile_page():
        db = get_db()
        user = get_current_user()
        stats = _build_role_stats(db, user)
        return render_template("profile.html", active_page="profile", stats=stats)

    @app.route("/settings")
    @login_required
    def settings_page():
        return render_template("settings.html", active_page="settings")

    # ---------- Profile APIs ----------

    @app.route("/api/profile", methods=["POST"])
    @login_required
    def api_profile_update():
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        institute_code = (data.get("institute_code") or "").strip()

        if len(name) < 2:
            return jsonify({"ok": False, "error": "Name must be at least 2 characters."}), 400
        if len(name) > 80:
            return jsonify({"ok": False, "error": "Name must be under 80 characters."}), 400

        db = get_db()
        db.execute(
            "UPDATE users SET name = ?, institute_code = ? WHERE id = ?",
            (name, institute_code[:40], user["id"]),
        )
        db.commit()
        updated = dict(db.execute(
            "SELECT id, name, email, role, institute_code, avatar, status FROM users WHERE id = ?",
            (user["id"],),
        ).fetchone())
        log_audit(updated, "PROFILE_UPDATED", "Updated profile name/code.")
        return jsonify({"ok": True, "user": updated})

    @app.route("/api/profile/avatar", methods=["POST"])
    @login_required
    def api_profile_avatar():
        user = get_current_user()
        file = request.files.get("avatar")
        if not file or not file.filename:
            return jsonify({"ok": False, "error": "Please choose an image file."}), 400

        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            return jsonify({"ok": False, "error": "Allowed formats: PNG, JPG, JPEG, WEBP."}), 400

        if not _is_valid_image_header(file):
            return jsonify({"ok": False, "error": "Invalid image file content."}), 400

        filename = f"avatar_{user['id']}_{uuid.uuid4().hex[:10]}{ext}"
        upload_dir = os.path.abspath(app.config["UPLOAD_FOLDER"])
        dest_path = os.path.abspath(os.path.join(upload_dir, filename))
        if not dest_path.startswith(upload_dir + os.sep):
            return jsonify({"ok": False, "error": "Invalid upload path."}), 400

        file.save(dest_path)

        old_avatar = user.get("avatar") or ""
        if old_avatar.startswith("/static/uploads/"):
            old_name = os.path.basename(old_avatar)
            old_path = os.path.abspath(os.path.join(upload_dir, old_name))
            if old_path.startswith(upload_dir + os.sep) and os.path.exists(old_path) and old_path != dest_path:
                try:
                    os.remove(old_path)
                except OSError:
                    pass

        avatar_url = f"/static/uploads/{filename}"
        db = get_db()
        db.execute("UPDATE users SET avatar = ? WHERE id = ?", (avatar_url, user["id"]))
        db.commit()
        log_audit(user, "AVATAR_UPDATED", "Uploaded a new profile photo.")
        return jsonify({"ok": True, "avatar": avatar_url})

    @app.route("/api/profile/password", methods=["POST"])
    @login_required
    def api_profile_password():
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        current_pw = data.get("current_password") or ""
        new_pw = data.get("new_password") or ""
        confirm_pw = data.get("confirm_password") or ""

        if not current_pw or not new_pw:
            return jsonify({"ok": False, "error": "Current and new passwords are required."}), 400
        if len(new_pw) < 6:
            return jsonify({"ok": False, "error": "New password must be at least 6 characters."}), 400
        if new_pw != confirm_pw:
            return jsonify({"ok": False, "error": "New password and confirm password do not match."}), 400

        db = get_db()
        row = db.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not row or not check_password_hash(row["password_hash"], current_pw):
            return jsonify({"ok": False, "error": "Current password is incorrect."}), 401

        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_pw), user["id"]),
        )
        db.execute(
            """
            INSERT INTO notifications (user_id, title, message, type)
            VALUES (?, ?, ?, ?)
            """,
            (user["id"], "Password Changed", "Your account password was updated successfully.", "warning"),
        )
        db.commit()
        log_audit(user, "PASSWORD_CHANGED", "User changed account password.")
        return jsonify({"ok": True, "message": "Password updated successfully."})

    # ---------- Shared APIs: Notifications, Global Search, UAP Bot ----------

    @app.route("/api/notifications", methods=["GET"])
    @login_required
    def api_notifications():
        db = get_db()
        user = get_current_user()
        rows = db.execute(
            """
            SELECT id, title, message, type, is_read, created_at
            FROM notifications
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT 15
            """,
            (user["id"],),
        ).fetchall()
        unread = sum(1 for r in rows if r["is_read"] == 0)
        return jsonify({
            "ok": True,
            "unread": unread,
            "items": [dict(r) for r in rows],
        })

    @app.route("/api/notifications/read", methods=["POST"])
    @login_required
    def api_notifications_read():
        db = get_db()
        user = get_current_user()
        db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user["id"],))
        db.commit()
        return jsonify({"ok": True})

    @app.route("/api/search", methods=["GET"])
    @login_required
    def api_search():
        db = get_db()
        user = get_current_user()
        q = (request.args.get("q") or "").strip()
        if len(q) < 2:
            return jsonify({"ok": True, "assessments": [], "users": []})

        pattern = f"%{q}%"
        if user["role"] == "student":
            a_rows = db.execute(
                """
                SELECT id, title, subject, type, status
                FROM assessments a
                WHERE a.status = 'published'
                  AND (
                    a.visibility = 'public'
                    OR EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = a.group_id AND gm.student_id = ?)
                  )
                  AND (a.title LIKE ? OR a.subject LIKE ? OR a.tags LIKE ?)
                LIMIT 6
                """,
                (user["id"], pattern, pattern, pattern),
            ).fetchall()
            u_rows = []
        elif user["role"] == "instructor":
            a_rows = db.execute(
                """
                SELECT id, title, subject, type, status
                FROM assessments
                WHERE instructor_id = ? AND (title LIKE ? OR subject LIKE ? OR tags LIKE ?)
                LIMIT 6
                """,
                (user["id"], pattern, pattern, pattern),
            ).fetchall()
            u_rows = []
        else:
            a_rows = db.execute(
                """
                SELECT id, title, subject, type, status
                FROM assessments
                WHERE title LIKE ? OR subject LIKE ? OR tags LIKE ?
                LIMIT 6
                """,
                (pattern, pattern, pattern),
            ).fetchall()
            u_rows = db.execute(
                """
                SELECT id, name, email, role, status
                FROM users
                WHERE name LIKE ? OR email LIKE ?
                LIMIT 6
                """,
                (pattern, pattern),
            ).fetchall()

        return jsonify({
            "ok": True,
            "assessments": [dict(r) for r in a_rows],
            "users": [dict(r) for r in u_rows],
        })

    @app.route("/api/uap-bot", methods=["POST"])
    @login_required
    def api_uap_bot():
        db = get_db()
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        lang = (data.get("lang") or "en").strip()
        attachment_name = (data.get("attachment_name") or "").strip()[:120]

        if not message and not attachment_name:
            return jsonify({"ok": False, "error": "Please type a message or attach a file."}), 400

        reply = _generate_uap_bot_reply(db, user, message, lang=lang, attachment_name=attachment_name)
        return jsonify({"ok": True, "reply": reply})

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)