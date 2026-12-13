"""Tests for the built-in OAuth authorization server used by MCP clients."""

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from fastapi.testclient import TestClient

import jfyi.web.app as web_app
from jfyi.analytics import AnalyticsEngine
from jfyi.auth import create_session_cookie, verify_mcp_jwt
from jfyi.config import settings
from jfyi.database import Database
from jfyi.web.app import create_app

REDIRECT = "http://localhost:9999/callback"
VERIFIER = "a-sufficiently-long-pkce-code-verifier-0123456789abcdef"


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "single_user_mode", False)
    monkeypatch.setattr(settings, "base_url", None)
    db = Database(tmp_path / "test.db")
    db.create_user("test@example.com")
    c = TestClient(create_app(db, AnalyticsEngine(db)), follow_redirects=False)
    c.cookies.set("jfyi_session", create_session_cookie(1))
    return c


def _authorize(client, **extra) -> str:
    params = {"client_id": "cli", "redirect_uri": REDIRECT, "state": "xyz", **extra}
    resp = client.get("/mcp/oauth/authorize", params=params)
    assert resp.status_code == 307, resp.text
    location = urlparse(resp.headers["location"])
    query = parse_qs(location.query)
    assert query["state"] == ["xyz"]
    return query["code"][0]


def _token(client, code: str, redirect_uri: str | None = REDIRECT, **extra):
    """Redeem a code; like the MCP SDK clients, send redirect_uri unless told not to."""
    data = {"grant_type": "authorization_code", "code": code, "client_id": "cli", **extra}
    if redirect_uri is not None:
        data["redirect_uri"] = redirect_uri
    return client.post("/mcp/oauth/token", data=data)


def test_discovery_advertises_pkce(client):
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert "S256" in meta["code_challenge_methods_supported"]


def test_pkce_flow_issues_token_with_real_lifetime(client):
    code = _authorize(client, code_challenge=_s256(VERIFIER), code_challenge_method="S256")
    resp = _token(client, code, code_verifier=VERIFIER)
    assert resp.status_code == 200
    body = resp.json()
    payload = verify_mcp_jwt(body["access_token"])
    assert payload is not None
    assert payload["sub"] == "1"
    # expires_in must describe the token actually issued, not an aspirational value.
    assert payload["exp"] - payload["iat"] == 365 * 86400
    assert body["expires_in"] == payload["exp"] - payload["iat"]


def test_mcp_jwt_lifetime_is_exact_across_a_second_boundary(monkeypatch):
    """exp and iat must come from one clock read, or exp - iat can be a second short."""
    import jfyi.auth

    clock = iter([999.9999, 1000.0001])
    monkeypatch.setattr(jfyi.auth.time, "time", lambda: next(clock, 1000.0001))
    token = jfyi.auth.create_mcp_jwt(1, expires_in_days=1)
    payload = jwt.decode(token, options={"verify_signature": False})
    assert payload["exp"] - payload["iat"] == 86400


def test_token_rejects_missing_or_wrong_verifier(client):
    challenge = _s256(VERIFIER)
    code = _authorize(client, code_challenge=challenge, code_challenge_method="S256")
    assert _token(client, code).status_code == 400

    code = _authorize(client, code_challenge=challenge, code_challenge_method="S256")
    resp = _token(client, code, code_verifier="not-the-verifier")
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_plain_challenge_and_no_challenge(client):
    code = _authorize(client, code_challenge=VERIFIER)
    assert _token(client, code, code_verifier=VERIFIER).status_code == 200

    code = _authorize(client)
    assert _token(client, code).status_code == 200


def test_unknown_challenge_method_rejected(client):
    resp = client.get(
        "/mcp/oauth/authorize",
        params={
            "client_id": "cli",
            "redirect_uri": REDIRECT,
            "state": "xyz",
            "code_challenge": "abc",
            "code_challenge_method": "S512",
        },
    )
    assert resp.status_code == 400


MALFORMED_PKCE_VALUES = ["", " ", "\t \n", "a", "a" * 42, "a" * 129, "a" * 42 + "+", "a" * 42 + " "]


@pytest.mark.parametrize("challenge", MALFORMED_PKCE_VALUES)
@pytest.mark.parametrize("method", [None, "S256", "plain"])
def test_authorize_rejects_malformed_challenge(client, challenge, method):
    params = {"client_id": "cli", "redirect_uri": REDIRECT, "state": "xyz"}
    params["code_challenge"] = challenge
    if method is not None:
        params["code_challenge_method"] = method
    resp = client.get("/mcp/oauth/authorize", params=params)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"
    assert "location" not in resp.headers


def test_authorize_without_challenge_still_binds_redirect_uri(client):
    """PKCE stays optional; a code issued without it is bound to its redirect_uri."""
    code = _authorize(client)
    assert _token(client, code, redirect_uri="http://localhost:1/other").status_code == 400
    code = _authorize(client)
    assert _token(client, code, redirect_uri=None).status_code == 400
    code = _authorize(client)
    assert _token(client, code).status_code == 200


@pytest.mark.parametrize("challenge", ["", " ", "\t"])
@pytest.mark.parametrize("method", [None, "S256", "plain"])
@pytest.mark.parametrize("verifier", [None, "", " ", "\t", VERIFIER])
def test_stored_empty_or_blank_challenge_never_verifies(challenge, method, verifier):
    code_data = {"code_challenge": challenge, "code_challenge_method": method}
    assert web_app._pkce_verified(code_data, verifier) is False


@pytest.mark.parametrize("value", MALFORMED_PKCE_VALUES)
def test_malformed_challenge_or_verifier_never_verifies(value):
    """Both sides must have the RFC 7636 syntax, even when they are equal."""
    assert web_app._pkce_verified({"code_challenge": value}, value) is False
    assert web_app._pkce_verified({"code_challenge": VERIFIER}, value) is False


@pytest.mark.parametrize("value", ["a" * 43, "a" * 128, "Az09-._~" + "b" * 35])
def test_well_formed_plain_challenge_verifies(value):
    assert web_app._pkce_verified({"code_challenge": value}, value) is True


def test_no_stored_challenge_needs_no_verifier():
    assert web_app._pkce_verified({"code_challenge": None}, None) is True


def test_code_is_single_use(client):
    code = _authorize(client)
    assert _token(client, code).status_code == 200
    assert _token(client, code).status_code == 400


def test_code_expires(client, monkeypatch):
    code = _authorize(client)
    real = web_app.OAUTH_CODE_TTL_SECONDS
    import time

    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + real + 1)
    resp = _token(client, code)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_wrong_client_id_rejected(client):
    code = _authorize(client)
    resp = client.post(
        "/mcp/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "other",
            "redirect_uri": REDIRECT,
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_client"


def test_non_loopback_redirect_rejected(client):
    resp = client.get(
        "/mcp/oauth/authorize",
        params={"client_id": "cli", "redirect_uri": "https://evil.example/cb", "state": "s"},
    )
    assert resp.status_code == 400


def test_unauthenticated_authorize_redirects_to_login(client):
    client.cookies.clear()
    resp = client.get(
        "/mcp/oauth/authorize",
        params={"client_id": "cli", "redirect_uri": REDIRECT, "state": "s"},
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == "/"
    set_cookie = resp.headers.get("set-cookie", "")
    assert "oauth_next" in set_cookie
    assert "secure" in set_cookie.lower()
    assert "httponly" in set_cookie.lower()


def test_authorize_with_session_for_missing_account_redirects_to_login(client):
    client.app.state.db.delete_user(1)
    resp = client.get(
        "/mcp/oauth/authorize",
        params={"client_id": "cli", "redirect_uri": REDIRECT, "state": "s"},
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == "/"
    assert "oauth_next" in resp.headers.get("set-cookie", "")


# ── redirect_uri at the token endpoint (RFC 6749 §4.1.3) ───────────────────────


@pytest.mark.parametrize("pkce", [False, True])
def test_matching_redirect_uri_is_accepted(client, pkce):
    extra = {"code_challenge": _s256(VERIFIER), "code_challenge_method": "S256"} if pkce else {}
    code = _authorize(client, **extra)
    verifier = {"code_verifier": VERIFIER} if pkce else {}
    assert _token(client, code, redirect_uri=REDIRECT, **verifier).status_code == 200


@pytest.mark.parametrize("pkce", [False, True])
@pytest.mark.parametrize(
    "other",
    [
        "http://localhost:9999/other",
        "http://localhost:9999/callback/",
        "http://127.0.0.1:9999/callback",
    ],
)
def test_mismatched_redirect_uri_is_rejected(client, pkce, other):
    extra = {"code_challenge": _s256(VERIFIER), "code_challenge_method": "S256"} if pkce else {}
    code = _authorize(client, **extra)
    verifier = {"code_verifier": VERIFIER} if pkce else {}
    resp = _token(client, code, redirect_uri=other, **verifier)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"
    # The failed attempt consumed the code.
    assert _token(client, code, **verifier).status_code == 400


def test_omitted_redirect_uri_is_rejected_without_pkce(client):
    code = _authorize(client)
    resp = _token(client, code, redirect_uri=None)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_omitted_redirect_uri_is_accepted_with_verified_pkce(client):
    """PKCE already binds the code to the client that started the flow."""
    code = _authorize(client, code_challenge=_s256(VERIFIER), code_challenge_method="S256")
    assert _token(client, code, redirect_uri=None, code_verifier=VERIFIER).status_code == 200


def test_omitted_redirect_uri_does_not_bypass_pkce(client):
    code = _authorize(client, code_challenge=_s256(VERIFIER), code_challenge_method="S256")
    resp = _token(client, code, redirect_uri=None, code_verifier="not-the-verifier")
    assert resp.status_code == 400
