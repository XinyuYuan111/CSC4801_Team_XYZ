"""Account registration, authentication, and role checks (FP-AUTH-1..3)."""

import re
import sqlite3

from app.db import get_db, transaction, translate_integrity_error
from app.errors import AuthenticationError, AuthorizationError, NotFoundError, ValidationError
from app.security import hash_password, verify_password
from app.timeutils import utc_now_iso

ROLES = ("Candidate", "Employer")
MIN_PASSWORD_LEN = 8
NEW_PASSWORD_PATTERN = r"(?=.*[!-~])[ -~]+"
PASSWORD_CHARACTERS = "Use only English letters, digits, spaces, and keyboard punctuation. Include at least one non-space character."
DUPLICATE_EMAIL = "Email already registered"
# Use the registration hash settings once per process for missing-account checks.
_DUMMY_PASSWORD_HASH = hash_password("")

# The single-address syntax used by HTML email inputs (including single-label domains).
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_EMAIL = re.compile(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@" + _DOMAIN_LABEL + r"(?:\." + _DOMAIN_LABEL + r")*")


def _validate_email(email: str) -> str:
    email = (email or "").strip()
    if not _EMAIL.fullmatch(email):
        raise ValidationError("Enter a valid email address")
    return email.lower()


def register_user(email: str, password: str, role: str, display_name: str = "", company_name: str = "") -> int:
    """Create a user with the given role. Email identifiers are unique (FP-AUTH-1).

    Duplicate detection is the ``UNIQUE (email)`` constraint itself (checked
    inside the insert transaction), so concurrent duplicate registrations
    cannot create a second row and both observe the documented
    ``409 Email already registered`` outcome instead of a 500.
    """
    email = _validate_email(email)
    if role not in ROLES:
        raise ValidationError("Role must be Candidate or Employer")
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise ValidationError(f"Password must be at least {MIN_PASSWORD_LEN} characters")
    if not password.strip(" "):
        raise ValidationError("A password cannot contain only spaces.")
    if not re.fullmatch(NEW_PASSWORD_PATTERN, password):
        raise ValidationError(PASSWORD_CHARACTERS)
    if role == "Candidate" and not (display_name or "").strip():
        raise ValidationError("Display name is required for candidates")
    if role == "Employer" and not (company_name or "").strip():
        raise ValidationError("Company name is required for employers")

    db = get_db()
    password_hash = hash_password(password)
    try:
        with transaction():
            cur = db.execute(
                "INSERT INTO users (email, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (email, password_hash, role, utc_now_iso()),
            )
            user_id = cur.lastrowid
            if role == "Candidate":
                db.execute(
                    "INSERT INTO candidate_profiles (user_id, display_name, resume_text) VALUES (?, ?, '')",
                    (user_id, display_name.strip()),
                )
            else:
                db.execute(
                    "INSERT INTO company_profiles (user_id, company_name, description) VALUES (?, ?, '')",
                    (user_id, company_name.strip()),
                )
    except sqlite3.IntegrityError as exc:
        translate_integrity_error(exc, conflict_message=DUPLICATE_EMAIL)
    return user_id


def authenticate(email: str, password: str):
    """Return ``{id, email, role}`` on success, None on bad credentials.

    The caller cannot distinguish "unknown email" from "wrong password".
    Only non-secret fields are returned (FP-AUTH-2).
    """
    email = (email or "").strip().lower()
    user = get_db().execute(
        "SELECT id, email, role, password_hash FROM users WHERE email = ?", (email,)
    ).fetchone()
    password_hash = user["password_hash"] if user is not None else _DUMMY_PASSWORD_HASH
    password_matches = verify_password(password_hash, password or "")
    if user is None or not password_matches:
        return None
    return {"id": user["id"], "email": user["email"], "role": user["role"]}


def require_user(user_id) -> dict:
    """Load a user row or raise 404. Hashes are stripped from the result."""
    user = get_db().execute("SELECT id, email, role FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise NotFoundError("User not found")
    return dict(user)


def require_role(user: dict, role: str):
    if user["role"] != role:
        raise AuthorizationError("You do not have permission to perform this action")
    return user


def login_or_401(user_id) -> dict:
    if user_id is None:
        raise AuthenticationError("Please log in")
    return require_user(user_id)
