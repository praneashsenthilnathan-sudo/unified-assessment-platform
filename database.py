import os
import sqlite3
from flask import g, current_app
from werkzeug.security import generate_password_hash

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('student', 'instructor', 'admin')),
    institute_code TEXT DEFAULT '',
    avatar TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS student_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    instructor_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (instructor_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS group_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (group_id, student_id),
    FOREIGN KEY (group_id) REFERENCES student_groups (id) ON DELETE CASCADE,
    FOREIGN KEY (student_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    subject TEXT DEFAULT 'General',
    type TEXT NOT NULL DEFAULT 'MCQ' CHECK (type IN ('MCQ', 'Written', 'Mixed')),
    duration_minutes INTEGER NOT NULL DEFAULT 30,
    tags TEXT DEFAULT '',
    instructor_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'archived')),
    visibility TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public', 'group')),
    group_id INTEGER,
    due_date TEXT DEFAULT '',
    is_flagged INTEGER NOT NULL DEFAULT 0,
    flag_reason TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (instructor_id) REFERENCES users (id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES student_groups (id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id INTEGER NOT NULL,
    section_type TEXT NOT NULL CHECK (section_type IN ('mcq', 'short', 'long')),
    prompt TEXT NOT NULL,
    options_json TEXT DEFAULT '[]',
    correct_answers_json TEXT DEFAULT '[]',
    multi_select INTEGER NOT NULL DEFAULT 0,
    marks REAL NOT NULL DEFAULT 1,
    order_index INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (assessment_id) REFERENCES assessments (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress', 'pending', 'evaluated')),
    answers_json TEXT NOT NULL DEFAULT '{}',
    score REAL DEFAULT 0,
    max_score REAL DEFAULT 0,
    feedback TEXT DEFAULT '',
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    submitted_at TEXT DEFAULT '',
    evaluated_at TEXT DEFAULT '',
    evaluated_by INTEGER,
    is_archived INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (assessment_id) REFERENCES assessments (id) ON DELETE CASCADE,
    FOREIGN KEY (student_id) REFERENCES users (id) ON DELETE CASCADE,
    FOREIGN KEY (evaluated_by) REFERENCES users (id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'info' CHECK (type IN ('info', 'success', 'warning')),
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    user_name TEXT DEFAULT 'System',
    user_role TEXT DEFAULT 'system',
    action TEXT NOT NULL,
    details TEXT DEFAULT '',
    ip_address TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_users_role ON users (role);
CREATE INDEX IF NOT EXISTS idx_assessments_instructor ON assessments (instructor_id);
CREATE INDEX IF NOT EXISTS idx_assessments_status ON assessments (status);
CREATE INDEX IF NOT EXISTS idx_submissions_student ON submissions (student_id);
CREATE INDEX IF NOT EXISTS idx_submissions_assessment ON submissions (assessment_id);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications (user_id, is_read);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs (created_at);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        g.db = conn
    return g.db


def close_db(e=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)

    default_settings = [
        ("institute_name", "Unified Assessment Platform"),
        ("institute_logo", ""),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
        default_settings,
    )

    demo_users = [
        ("Platform Admin", "admin@uap.edu", "Admin@123", "admin", "UAP-HQ"),
        ("Dr. Priya Nair", "instructor@uap.edu", "Instructor@123", "instructor", "UAP-CS"),
        ("Arjun Kumar", "student@uap.edu", "Student@123", "student", "UAP-CS"),
    ]
    for name, email, raw_pw, role, inst_code in demo_users:
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if not existing:
            cur = conn.execute(
                """
                INSERT INTO users (name, email, password_hash, role, institute_code)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, email, generate_password_hash(raw_pw), role, inst_code),
            )
            conn.execute(
                """
                INSERT INTO notifications (user_id, title, message, type)
                VALUES (?, ?, ?, ?)
                """,
                (
                    cur.lastrowid,
                    "Welcome to UAP",
                    f"Your {role.title()} workspace is ready. Explore your dashboard.",
                    "info",
                ),
            )

    conn.commit()
    conn.close()


def get_branding(db):
    rows = db.execute("SELECT key, value FROM settings").fetchall()
    data = {row["key"]: row["value"] for row in rows}
    return {
        "institute_name": data.get("institute_name") or "Unified Assessment Platform",
        "institute_logo": data.get("institute_logo") or "",
    }