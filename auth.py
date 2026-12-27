from datetime import datetime, timedelta, timezone
from functools import wraps
import jwt
from flask import current_app, jsonify, redirect, request, url_for
from database import get_db

DASHBOARD_ENDPOINTS = {
    "student": "student_dashboard",
    "instructor": "instructor_dashboard",
    "admin": "admin_dashboard",
}


def get_dashboard_url(role):
    endpoint = DASHBOARD_ENDPOINTS.get(role, "login_page")
    return url_for(endpoint)


def create_token(user_row, hours=24):
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_row["id"]),
        "name": user_row["name"],
        "email": user_row["email"],
        "role": user_row["role"],
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=hours)).timestamp()),
    }
    token = jwt.encode(payload, current_app.config["JWT_SECRET"], algorithm="HS256")
    return token.decode("utf-8") if isinstance(token, bytes) else token


def decode_token(token):
    try:
        return jwt.decode(
            token,
            current_app.config["JWT_SECRET"],
            algorithms=["HS256"],
        )
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


def _extract_token():
    cookie_token = request.cookies.get("access_token")
    if cookie_token:
        return cookie_token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header.split(" ", 1)[1].strip()
    return None


def get_current_user():
    token = _extract_token()
    if not token:
        return None
    payload = decode_token(token)
    if not payload or "sub" not in payload:
        return None
    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError):
        return None

    db = get_db()
    user = db.execute(
        """
        SELECT id, name, email, role, institute_code, avatar, status, created_at
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    ).fetchone()

    if not user or user["status"] != "active":
        return None
    return dict(user)


def _is_api_request():
    return request.path.startswith("/api/")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_current_user()
        if not user:
            if _is_api_request():
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect(url_for("login_page"))
        return view(*args, **kwargs)
    return wrapped


def role_required(*allowed_roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user:
                if _is_api_request():
                    return jsonify({"ok": False, "error": "Authentication required."}), 401
                return redirect(url_for("login_page"))
            if user["role"] not in allowed_roles:
                if _is_api_request():
                    return jsonify({"ok": False, "error": "Access denied for your role."}), 403
                return redirect(get_dashboard_url(user["role"]))
            return view(*args, **kwargs)
        return wrapped
    return decorator


def log_audit(user, action, details=""):
    db = get_db()
    if user:
        user_id = user.get("id")
        user_name = user.get("name", "Unknown")
        user_role = user.get("role", "unknown")
    else:
        user_id = None
        user_name = "Anonymous"
        user_role = "guest"
    ip_addr = request.headers.get("X-Forwarded-For", request.remote_addr or "")
    ip_addr = ip_addr.split(",")[0].strip()
    db.execute(
        """
        INSERT INTO audit_logs (user_id, user_name, user_role, action, details, ip_address)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (user_id, user_name, user_role, action, details, ip_addr),
    )
    db.commit()