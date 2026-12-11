import time
from typing import Any

import jwt
from authlib.integrations.starlette_client import OAuth
from itsdangerous import URLSafeTimedSerializer

from .config import settings
from .database import Database

oauth = OAuth()

# A static dictionary we can use to map provider configs
OAUTH_CONFIGS = {
    "github": {
        "api_base_url": "https://api.github.com/",
        "access_token_url": "https://github.com/login/oauth/access_token",
        "authorize_url": "https://github.com/login/oauth/authorize",
        "userinfo_endpoint": "https://api.github.com/user",
        "client_kwargs": {"scope": "read:user user:email"},
    },
    "google": {
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
        "client_kwargs": {"scope": "openid email profile"},
    },
    "entra": {
        "server_metadata_url": "https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration",
        "client_kwargs": {"scope": "openid email profile"},
    },
}


def get_oauth_client_name(idp: dict) -> str:
    """Return the authlib client name (and auth callback path segment) for an IdP.

    Built-in providers use their provider string so existing OAuth app callback
    URLs (e.g. /auth/callback/github) remain unchanged. Custom OIDC providers
    use their integer id as a string (e.g. /auth/callback/101).
    """
    if idp["provider"] in OAUTH_CONFIGS:
        return idp["provider"]
    return str(idp["id"])


def register_oauth_clients(db: Database) -> None:
    """Register all identity providers found in the database with authlib."""
    for idp in db.get_identity_providers():
        client_name = get_oauth_client_name(idp)

        if client_name in oauth._clients:
            continue

        if idp["provider"] in OAUTH_CONFIGS:
            config = OAUTH_CONFIGS[idp["provider"]].copy()
        elif idp["provider"] == "custom_oidc" and idp.get("discovery_url"):
            config = {
                "server_metadata_url": idp["discovery_url"],
                "client_kwargs": {"scope": "openid email profile"},
            }
        else:
            continue

        config["client_id"] = idp["client_id"]
        config["client_secret"] = idp["client_secret"]
        oauth.register(name=client_name, **config)


def get_oauth_client(name: str):
    """Get a registered OAuth client."""
    return oauth.create_client(name)


# ── JWT and Cookies ────────────────────────────────────────────────────────


def create_mcp_jwt(user_id: int, expires_in_days: int = 365) -> str:
    """Create a long-lived JWT for MCP client authentication."""
    # One clock read for both claims, so exp - iat is exactly the lifetime even
    # when the call straddles a second boundary.
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "exp": now + (expires_in_days * 86400),
        "iat": now,
        "iss": "jfyi",
        "type": "mcp",
    }
    return jwt.encode(payload, settings.jwt_secret.get_secret_value(), algorithm="HS256")


def verify_mcp_jwt(token: str) -> dict[str, Any] | None:
    """Verify an MCP JWT and return its payload."""
    try:
        payload = jwt.decode(
            token, settings.jwt_secret.get_secret_value(), algorithms=["HS256"], issuer="jfyi"
        )
        if payload.get("type") != "mcp":
            return None
        return payload
    except jwt.InvalidTokenError:
        return None


def mcp_user_id_from_headers(headers: Any) -> int | None:
    """Resolve the user id from an MCP token carried in request headers.

    Accepted carriers, in order: ``Authorization: Bearer <token>`` (scheme is
    case-insensitive), ``X-MCP-Token`` and ``X-Agy-Token`` (Antigravity CLI).
    Returns None when no valid token is present. The caller is responsible for
    checking that the user still exists.
    """
    token = None
    auth_header = headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = headers.get("x-mcp-token")
    if not token:
        token = headers.get("x-agy-token")
    if not token:
        return None

    payload = verify_mcp_jwt(token)
    if not payload or "sub" not in payload:
        return None
    try:
        return int(payload["sub"])
    except (ValueError, TypeError):
        return None


def create_session_cookie(user_id: int) -> str:
    """Create a signed, timestamped session cookie value."""
    serializer = URLSafeTimedSerializer(settings.jwt_secret.get_secret_value())
    return serializer.dumps({"user_id": user_id})


def verify_session_cookie(cookie_val: str) -> dict[str, Any] | None:
    """Verify a signed session cookie and return its payload.

    The signature carries the issue time, and a cookie older than
    ``session_ttl_seconds`` is rejected. The browser-side ``max-age`` alone is
    not an expiry: a copied cookie value would otherwise stay valid for as long
    as the signing secret does.
    """
    serializer = URLSafeTimedSerializer(settings.jwt_secret.get_secret_value())
    try:
        return serializer.loads(cookie_val, max_age=settings.session_ttl_seconds)
    except Exception:
        return None
