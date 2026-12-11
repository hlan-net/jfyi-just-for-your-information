"""Tests for the IdP login callback (``GET /auth/callback/{provider}``)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from jfyi.analytics import AnalyticsEngine
from jfyi.auth import create_session_cookie, verify_session_cookie
from jfyi.config import settings
from jfyi.database import Database
from jfyi.web.app import create_app


class _FakeOAuthClient:
    """Stands in for an authlib client: the IdP round-trip always succeeds."""

    def __init__(self, sub: str, email: str) -> None:
        self._userinfo = {"sub": sub, "email": email, "name": "Test User"}

    async def authorize_access_token(self, request):
        return {"userinfo": self._userinfo}


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "test.db")


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(settings, "single_user_mode", False)
    monkeypatch.setattr(settings, "base_url", None)
    return TestClient(create_app(db, AnalyticsEngine(db)), follow_redirects=False)


def _callback(client, sub="sub-1", email="a@example.com"):
    fake = _FakeOAuthClient(sub, email)
    with (
        patch("jfyi.web.app.register_oauth_clients"),
        patch("jfyi.web.app.oauth.create_client", return_value=fake),
    ):
        return client.get("/auth/callback/google")


def _session_user(resp) -> int | None:
    cookie = resp.cookies.get("jfyi_session")
    payload = verify_session_cookie(cookie) if cookie else None
    return payload["user_id"] if payload else None


def test_first_login_creates_admin_and_sets_session(client, db):
    resp = _callback(client)
    assert resp.status_code == 307
    user_id = _session_user(resp)
    assert user_id is not None
    assert db.get_user_by_id(user_id)["is_admin"]
    assert db.get_user_by_identity("google", "sub-1")["id"] == user_id


def test_returning_identity_logs_into_same_account(client, db):
    first = _session_user(_callback(client))
    client.cookies.clear()
    assert _session_user(_callback(client)) == first
    assert len(db.list_users()) == 1


def test_registration_closed_blocks_new_accounts(client, db):
    _callback(client)  # bootstrap admin
    client.cookies.clear()
    db.set_setting("registration_open", "false")
    resp = _callback(client, sub="sub-2", email="b@example.com")
    assert resp.headers["location"] == "/login?error=registration_closed"
    assert len(db.list_users()) == 1


def test_malformed_merge_intent_cookie_is_ignored(client, db):
    """The merge-intent cookie is client-controlled; garbage must not 500 the login."""
    client.cookies.set("jfyi_merge_intent", "not-a-number")
    resp = _callback(client)
    assert resp.status_code == 307
    assert _session_user(resp) is not None


def test_merge_intent_for_another_user_does_not_merge(client, db):
    admin = _session_user(_callback(client))
    other = db.create_user(email="other@example.com", name="Other")
    db.link_identity(other, "google", "sub-other")

    # Logged in as admin, but the intent cookie names a different account.
    client.cookies.set("jfyi_session", create_session_cookie(admin))
    client.cookies.set("jfyi_merge_intent", str(other))
    _callback(client, sub="sub-other", email="other@example.com")
    assert db.get_user_by_id(other) is not None
    assert db.get_user_by_identity("google", "sub-other")["id"] == other


def test_login_resumes_pending_mcp_oauth_flow(client):
    pending = "http://testserver/mcp/oauth/authorize?client_id=cli&state=s"
    client.cookies.set("oauth_next", pending)
    resp = _callback(client)
    assert resp.headers["location"] == "/mcp/oauth/authorize?client_id=cli&state=s"


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/phish",
        "//evil.example/mcp/oauth/authorize",
        "https://evil.example/somewhere?next=/mcp/oauth/authorize",
        "/api/admin/users",
    ],
)
def test_oauth_next_cookie_cannot_redirect_elsewhere(client, target):
    """oauth_next is an unsigned cookie; it must never become an open redirect."""
    client.cookies.set("oauth_next", target)
    resp = _callback(client)
    location = resp.headers["location"]
    assert location == "/" or location.startswith("/mcp/oauth/authorize")
    assert "evil.example" not in location
