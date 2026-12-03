"""SQLite database access layer.

All user-controlled values are passed as bound parameters (FP-SEC-2): no SQL
string is ever built by concatenating user input. Skill lists are stored in
dedicated tables so the matching function reads normalized rows.
"""

import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app, g, has_request_context, session

from app.errors import AuthenticationError, ConflictError, NotFoundError
from app.timeutils import to_iso, utc_now


def object_id(value: int) -> int:
    """Reject IDs outside SQLite's signed INTEGER range as missing objects."""
    if not -(2**63) <= value < 2**63:
        raise NotFoundError("Object not found")
    return value


SESSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_generation AS SELECT hex(randomblob(16)) AS value;
CREATE TABLE IF NOT EXISTS login_sessions (
    id         TEXT PRIMARY KEY NOT NULL,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS login_sessions_expiry ON login_sessions(expires_at);
"""

SCHEMA = """
PRAGMA foreign_keys = ON;

-- Dependent rows use ON DELETE RESTRICT (never CASCADE) so a raced or buggy
-- delete can never silently destroy applications, slots, or bookings; the
-- service layer reports 409 instead (FP-EMP-2, FP-SCHED-1..2).

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('Candidate', 'Employer')),
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_profiles (
    user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    resume_text  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS candidate_skills (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    skill   TEXT NOT NULL,
    PRIMARY KEY (user_id, skill)
);

CREATE TABLE IF NOT EXISTS company_profiles (
    user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    company_name TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_skills (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    skill  TEXT NOT NULL,
    PRIMARY KEY (job_id, skill)
);

CREATE TABLE IF NOT EXISTS applications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE RESTRICT,
    candidate_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'Pending'
                 CHECK (status IN ('Pending', 'Interviewing', 'Rejected', 'Accepted')),
    created_at   TEXT NOT NULL,
    UNIQUE (job_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS interview_slots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE RESTRICT,
    employer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    start_utc   TEXT NOT NULL,
    end_utc     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    CHECK (end_utc > start_utc)
);

CREATE TABLE IF NOT EXISTS bookings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_id        INTEGER NOT NULL UNIQUE REFERENCES interview_slots(id) ON DELETE RESTRICT,
    application_id INTEGER NOT NULL UNIQUE REFERENCES applications(id) ON DELETE RESTRICT,
    created_at     TEXT NOT NULL
);
""" + SESSION_SCHEMA


def get_db() -> sqlite3.Connection:
    """Return the per-request SQLite connection (dict-like rows, autocommit)."""
    if "db" not in g:
        db = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        db.row_factory = sqlite3.Row
        # Autocommit mode: transactions are opened explicitly (see transaction()).
        db.isolation_level = None
        db.execute("PRAGMA foreign_keys = ON")
        g.db = db
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def session_generation() -> str:
    """The lifetime of the current dataset, shared by the server and seed CLI."""
    return get_db().execute("SELECT value FROM session_generation").fetchone()[0]


def _login_expiry() -> str:
    return to_iso(utc_now() + current_app.permanent_session_lifetime)


def start_login_session(user_id: int, previous_id: str | None) -> str:
    login_id = secrets.token_urlsafe(32)
    with transaction() as db:
        db.execute(
            "DELETE FROM login_sessions WHERE id = ? OR expires_at < ?",
            (previous_id, to_iso(utc_now())),
        )
        db.execute(
            "INSERT INTO login_sessions (id, user_id, expires_at) VALUES (?, ?, ?)",
            (login_id, user_id, _login_expiry()),
        )
    return login_id


def revoke_login_session(login_id: str):
    with transaction() as db:
        db.execute("DELETE FROM login_sessions WHERE id = ?", (login_id,))


def renew_login_session(login_id: str):
    get_db().execute(
        "UPDATE login_sessions SET expires_at = ? WHERE id = ? AND expires_at >= ?",
        (_login_expiry(), login_id, to_iso(utc_now())),
    )


def login_session_user(user_id, login_id):
    return get_db().execute(
        "SELECT u.id, u.email, u.role FROM login_sessions AS s JOIN users AS u ON u.id = s.user_id "
        "WHERE s.id = ? AND s.user_id = ? AND s.expires_at >= ?",
        (login_id, user_id, to_iso(utc_now())),
    ).fetchone()


def request_session_is_current() -> bool:
    if g.database_generation != session_generation():
        return False
    user_id = session.get("user_id")
    return user_id is None or login_session_user(user_id, session.get("login_id")) is not None


def translate_integrity_error(exc, conflict_message=None, missing_message=None):
    """Raise the documented outcome for a write that lost a race (always raises).

    A UNIQUE violation means a concurrent writer inserted first: raise the
    documented 409 Conflict. A FOREIGN KEY violation means the parent row
    vanished between the service check and the insert: raise 404 Not Found for
    the missing object. Anything else is re-raised unchanged.
    """
    text = str(exc)
    if conflict_message is not None and "UNIQUE" in text:
        raise ConflictError(conflict_message) from exc
    if missing_message is not None and "FOREIGN KEY" in text:
        raise NotFoundError(missing_message) from exc
    raise exc


@contextmanager
def read_snapshot():
    """Keep related SELECTs on one SQLite snapshot, reusing an outer transaction."""
    db = get_db()
    if db.in_transaction:
        yield
        return
    with db:
        db.execute("BEGIN")
        yield


@contextmanager
def transaction(immediate: bool = False):
    """Run a write transaction.

    ``immediate=True`` issues ``BEGIN IMMEDIATE``, taking the database write
    lock up front. Booking uses this so two concurrent booking attempts are
    serialized by SQLite; the UNIQUE constraints on bookings are the final
    backstop (FP-SCHED-3).
    """
    db = get_db()
    generation = g.get("database_generation") if has_request_context() else None
    # Check after taking the lock so a logout or reset cannot precede this write unnoticed.
    db.execute("BEGIN IMMEDIATE" if immediate or generation is not None else "BEGIN")
    try:
        if generation is not None and not request_session_is_current():
            raise AuthenticationError("Please log in")
        yield db
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def init_db():
    """Create all tables. Idempotent: safe to run on every start."""
    db = get_db()
    db.executescript(SCHEMA)


def reset_db():
    """Drop every application table and recreate the schema (demo reset)."""
    db = get_db()
    tables = [
        "login_sessions",
        "bookings",
        "interview_slots",
        "applications",
        "job_skills",
        "jobs",
        "candidate_skills",
        "company_profiles",
        "candidate_profiles",
        "users",
        "session_generation",
    ]
    # Publish the new schema and its generation together to existing connections.
    drops = "\n".join(f"DROP TABLE IF EXISTS {table};" for table in tables)
    try:
        db.executescript("BEGIN IMMEDIATE;\n" + drops + "\n" + SCHEMA + "\nCOMMIT;")
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def init_app(app):
    app.teardown_appcontext(close_db)
    path = Path(app.config["DATABASE"])
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        # Upgrade existing installations without resetting their accounts or data.
        with app.app_context():
            get_db().executescript(SESSION_SCHEMA)
