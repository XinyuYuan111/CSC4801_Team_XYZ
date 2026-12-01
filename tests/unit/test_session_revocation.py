"""Server-side login lifecycle and authorization after revocation."""

from datetime import timedelta

import pytest
from flask import request

from app import create_app
from app.db import get_db
from app.timeutils import to_iso, utc_now
from tests.conftest import FormClient


EMAIL = "session@example.test"
PASSWORD = "Registration123!"


def test_logout_revokes_only_the_current_login(client, app, db):
    assert client.register(EMAIL, PASSWORD, "Candidate", display_name="Member").status_code == 302
    first = db.execute("SELECT id FROM login_sessions").fetchone()["id"]
    other = FormClient(app.test_client())
    assert other.login(EMAIL, PASSWORD).status_code == 302
    assert db.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0] == 2

    assert client.logout().headers["Location"] == "/login"
    assert db.execute("SELECT id FROM login_sessions WHERE id = ?", (first,)).fetchone() is None
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 302
    assert dashboard.headers["Location"] == "/login"
    assert other.get("/dashboard").status_code == 200
    assert client.login(EMAIL, PASSWORD).status_code == 302
    assert client.get("/profile").status_code == 200
    assert db.execute("SELECT id FROM login_sessions WHERE id = ?", (first,)).fetchone() is None


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("during_request", [False, True], ids=["before-request", "after-authentication"])
def test_revoked_login_cannot_read_or_write_profile(client, app, db, method, during_request):
    # Revoke the only test login in the store, independently of the browser.
    def revoke():
        with app.app_context():
            assert get_db().execute("DELETE FROM login_sessions").rowcount == 1

    @app.before_request
    def revoke_after_user_load():
        if during_request and request.path == "/profile":
            revoke()

    assert client.register(EMAIL, PASSWORD, "Candidate", display_name="Original").status_code == 302
    if not during_request:
        revoke()
    if method == "GET":
        response = client.get("/profile")
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
        assert b"Original" not in response.data
    else:
        assert client.post("/profile", {"display_name": "Changed"}).status_code == 401
    assert db.execute("SELECT display_name FROM candidate_profiles").fetchone()[0] == "Original"


def test_signing_in_replaces_only_the_previous_browser_login(client, db):
    assert client.register(EMAIL, PASSWORD, "Candidate", display_name="Member").status_code == 302
    first = db.execute("SELECT id FROM login_sessions").fetchone()["id"]
    assert client.login(EMAIL, "incorrect").status_code == 401
    assert client.get("/profile").status_code == 200
    assert client.login(EMAIL, PASSWORD).status_code == 302
    rows = db.execute("SELECT id FROM login_sessions").fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] != first


def test_upgrade_preserves_accounts_and_requires_login_for_legacy_sessions(client, app, db):
    assert client.register(EMAIL, PASSWORD, "Candidate", display_name="Existing Member").status_code == 302
    with client._client.session_transaction() as state:
        state.pop("login_id")
    db.execute("DROP TABLE login_sessions")
    upgraded = create_app({"DATABASE": app.config["DATABASE"], "SECRET_KEY": app.config["SECRET_KEY"]})
    assert client.get("/profile").headers["Location"] == "/login"
    browser = FormClient(upgraded.test_client())
    assert browser.login(EMAIL, PASSWORD).status_code == 302
    assert b"Existing Member" in browser.get("/profile").data


def test_login_expiry_tracks_cookie_renewal_and_prunes_expired_rows(client, db):
    assert client.register(EMAIL, PASSWORD, "Candidate", display_name="Member").status_code == 302
    tomorrow = to_iso(utc_now() + timedelta(days=1))
    db.execute("UPDATE login_sessions SET expires_at = ?", (tomorrow,))
    assert client.post("/profile", {"display_name": "Updated"}).status_code == 302
    assert db.execute("SELECT expires_at FROM login_sessions").fetchone()[0] > tomorrow

    db.execute("UPDATE login_sessions SET expires_at = '2000-01-01T00:00:00Z'")
    assert client.get("/profile").headers["Location"] == "/login"
    assert client.login(EMAIL, PASSWORD).status_code == 302
    assert db.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0] == 1
