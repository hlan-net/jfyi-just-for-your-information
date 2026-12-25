"""JFYI Web Dashboard - FastAPI backend serving REST API and static UI."""

from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

if TYPE_CHECKING:
    from ..inference import InferenceEngine
    from ..summarizer import Summarizer

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .. import __version__
from ..analytics import AnalyticsEngine
from ..auth import (
    create_mcp_jwt,
    create_session_cookie,
    get_oauth_client_name,
    mcp_user_id_from_headers,
    oauth,
    register_oauth_clients,
    verify_session_cookie,
)
from ..config import settings
from ..database import Database
from ..dlp import redact
from ..llm import create_llm_client

STATIC_DIR = Path(__file__).parent / "static"
LOCAL_USER_EMAIL = "local@jfyi.internal"
ERR_USER_NOT_FOUND = "User not found"
ERR_PROVIDER_NOT_FOUND = "Provider not found"
SETTING_REGISTRATION_OPEN = "registration_open"


class SynthesisConfigBody(BaseModel):
    provider: str  # 'anthropic' | 'openai' | 'server' (server-managed endpoint)
    model: str = ""  # empty + 'server' = discover from /v1/models
    api_key: str | None = None  # None = keep existing stored key; unused for 'server'
    base_url: str | None = None


# A rule's confidence is a probability-like weight; the decay and budget code
# assumes it stays within [0, 1].
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]
# Below this many interactions on either side, a before/after rate is mostly noise.
RULE_IMPACT_MIN_INTERACTIONS = 20
RuleScope = Literal["global", "project", "agent"]


class SynthesizeRequest(BaseModel):
    note_ids: list[int]
    priorities: dict[str, int]  # JSON object keys are always strings


class SynthesizedNoteItem(BaseModel):
    text: str
    category: str = "general"
    confidence: Confidence = 0.9
    source_note_ids: list[int] | None = None


class SynthesizeApplyRequest(BaseModel):
    synthesized: list[SynthesizedNoteItem]
    source_note_ids: list[int]


class NoteCreate(BaseModel):
    text: str
    category: str = "general"
    confidence: Confidence = 1.0
    agent_name: str | None = None


class NoteUpdate(BaseModel):
    text: str
    category: str
    confidence: Confidence
    agent_name: str | None = None


class NotesDismiss(BaseModel):
    note_ids: list[int]
    dismissed: bool = True


class RuleCreate(BaseModel):
    text: str
    category: str = "general"
    source_note_ids: list[int] = []
    scope: RuleScope = "global"
    project_id: str | None = None
    confidence: Confidence = 0.5


class RuleValidateRequest(BaseModel):
    text: str


class RuleUpdate(BaseModel):
    text: str
    category: str
    scope: RuleScope = "global"
    project_id: str | None = None
    confidence: Confidence | None = None


class InteractionCreate(BaseModel):
    agent_name: str
    session_id: str | None = None
    prompt: str | None = None
    response: str | None = None
    correction_summary: str | None = None
    was_corrected: bool | None = None
    correction_latency_s: float | None = None
    num_edits: int = 0
    model: str | None = None


class JournalEntryCreate(BaseModel):
    title: str
    content_md: str = ""
    entry_type: str = "note"
    entry_date: str | None = None
    project_id: str | None = None
    tags: list[str] | None = None
    friction_summary: str | None = None


class JournalEntryUpdate(BaseModel):
    title: str | None = None
    content_md: str | None = None
    entry_type: str | None = None
    entry_date: str | None = None
    project_id: str | None = None
    tags: list[str] | None = None
    friction_summary: str | None = None
    source: str | None = None


class IdpCreate(BaseModel):
    name: str
    provider: str  # 'github', 'google', 'entra', 'custom_oidc'
    client_id: str
    client_secret: str
    discovery_url: str | None = None  # Required when provider == 'custom_oidc'
    # Optional provider-assigned secret identifier (e.g. Entra ID Secret ID GUID)
    client_secret_id: str | None = None


class UserUpdate(BaseModel):
    is_admin: bool


# ── Dependencies ────────────────────────────────────────────────────────────


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_analytics(request: Request) -> AnalyticsEngine:
    return request.app.state.analytics


def get_current_user(request: Request, db: Database = Depends(get_db)) -> dict[str, Any]:
    if settings.single_user_mode:
        user = db.get_user_by_email(LOCAL_USER_EMAIL)
        if user:
            return user

    user_id = None
    session_cookie = request.cookies.get("jfyi_session")
    if session_cookie:
        payload = verify_session_cookie(session_cookie)
        if payload:
            user_id = payload.get("user_id")

    if not user_id:
        user_id = mcp_user_id_from_headers(request.headers)

    if not user_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=401, detail=ERR_USER_NOT_FOUND)
    return user


def get_admin_user(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if not current_user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden")
    return current_user


CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
AdminUser = Annotated[dict[str, Any], Depends(get_admin_user)]
DBDep = Annotated[Database, Depends(get_db)]
AnalyticsDep = Annotated[AnalyticsEngine, Depends(get_analytics)]


# ── API Registration ────────────────────────────────────────────────────────


def _validate_and_save_idp(body: IdpCreate, db: Database) -> int:
    """Shared validation + persistence logic for both setup and admin IdP endpoints."""
    from ..auth import OAUTH_CONFIGS

    supported = set(OAUTH_CONFIGS) | {"custom_oidc"}
    if body.provider not in supported:
        supported_str = ", ".join(sorted(supported))
        raise HTTPException(
            status_code=400,
            detail=f"Unknown provider '{body.provider}'. Supported: {supported_str}",
        )
    if body.provider == "custom_oidc" and not body.discovery_url:
        raise HTTPException(status_code=400, detail="discovery_url is required for custom_oidc")

    idp_id = db.add_identity_provider(
        body.name,
        body.provider,
        body.client_id,
        body.client_secret,
        body.discovery_url,
        body.client_secret_id,
    )
    client_name = get_oauth_client_name({"provider": body.provider, "id": idp_id})
    if client_name in oauth._clients:
        oauth._clients.pop(client_name)
    register_oauth_clients(db)
    return idp_id


def _register_admin_idps_api(app: FastAPI) -> None:
    @app.get("/api/admin/idps")
    async def list_idps(request: Request, admin: AdminUser, db: DBDep) -> dict[str, Any]:
        base = (settings.base_url or str(request.base_url)).rstrip("/")
        providers = db.get_identity_providers()
        masked = [
            {
                "id": p["id"],
                "name": p["name"],
                "provider": p["provider"],
                "client_id": p["client_id"],
                "client_secret_hint": p["client_secret"][:4] + "****",
                "client_secret_id": p.get("client_secret_id"),
                "callback_url": f"{base}/auth/callback/{get_oauth_client_name(p)}",
                "created_at": p["created_at"],
            }
            for p in providers
        ]
        return {"providers": masked}

    @app.post(
        "/api/admin/idps",
        responses={400: {"description": "Invalid provider"}},
    )
    async def add_idp(body: IdpCreate, admin: AdminUser, db: DBDep) -> dict[str, Any]:
        idp_id = _validate_and_save_idp(body, db)
        return {"status": "success", "id": idp_id}

    @app.delete(
        "/api/admin/idps/{idp_id}",
        responses={
            400: {"description": "Cannot remove the last identity provider"},
            404: {"description": ERR_PROVIDER_NOT_FOUND},
        },
    )
    async def delete_idp(idp_id: int, admin: AdminUser, db: DBDep) -> dict[str, Any]:
        providers = db.get_identity_providers()
        if len(providers) <= 1:
            raise HTTPException(
                status_code=400,
                detail="Cannot remove the last identity provider — no one could log in.",
            )
        idp = next((p for p in providers if p["id"] == idp_id), None)
        success = db.delete_identity_provider(idp_id)
        if not success:
            raise HTTPException(status_code=404, detail=ERR_PROVIDER_NOT_FOUND)
        if idp:
            client_name = get_oauth_client_name(idp)
            if client_name in oauth._clients:
                oauth._clients.pop(client_name)
        return {"status": "success"}


class SettingsUpdate(BaseModel):
    registration_open: bool


def _register_admin_settings_api(app: FastAPI) -> None:
    @app.get("/api/admin/settings")
    async def get_settings(admin: AdminUser, db: DBDep) -> dict[str, Any]:
        return {"registration_open": db.get_setting(SETTING_REGISTRATION_OPEN, "true") == "true"}

    @app.put("/api/admin/settings")
    async def update_settings(body: SettingsUpdate, admin: AdminUser, db: DBDep) -> dict[str, Any]:
        db.set_setting(SETTING_REGISTRATION_OPEN, "true" if body.registration_open else "false")
        return {"registration_open": body.registration_open}

    @app.get("/api/admin/about")
    async def get_about(admin: AdminUser) -> dict[str, Any]:
        """Surface deploy / runtime metadata for the admin About page.

        Values come from environment variables baked in at deploy time
        (`JFYI_IMAGE_DIGEST`, `JFYI_DEPLOY_TIME`) plus runtime introspection
        of the chromadb client library version.
        """
        import os

        try:
            import chromadb  # type: ignore

            chromadb_version = getattr(chromadb, "__version__", "unknown")
        except ImportError:
            chromadb_version = None
        return {
            "jfyi_version": __version__,
            "chromadb_version": chromadb_version,
            "image_digest": os.environ.get("JFYI_IMAGE_DIGEST"),
            "deploy_time": os.environ.get("JFYI_DEPLOY_TIME"),
            "session_ttl_seconds": settings.session_ttl_seconds,
            "vector_db_enabled": settings.enable_vector_db,
            "summarizer_enabled": settings.summarizer_enabled,
        }


def _register_admin_api(app: FastAPI) -> None:
    @app.get("/api/admin/users")
    async def get_all_users(admin: AdminUser, db: DBDep) -> dict[str, Any]:
        users = db.list_users()
        for u in users:
            u["identities"] = db.list_user_identities(u["id"])
        return {"users": users}

    @app.put(
        "/api/admin/users/{user_id}",
        responses={
            400: {"description": "Cannot revoke your own admin status"},
            404: {"description": ERR_USER_NOT_FOUND},
        },
    )
    async def update_user(
        user_id: int, body: UserUpdate, admin: AdminUser, db: DBDep
    ) -> dict[str, Any]:
        if user_id == admin["id"] and not body.is_admin:
            raise HTTPException(status_code=400, detail="Cannot revoke your own admin status")
        success = db.update_user_admin(user_id, body.is_admin)
        if not success:
            raise HTTPException(status_code=404, detail=ERR_USER_NOT_FOUND)
        return {"status": "success"}

    @app.delete(
        "/api/admin/users/{user_id}",
        responses={
            400: {"description": "Cannot delete your own account"},
            404: {"description": ERR_USER_NOT_FOUND},
        },
    )
    async def delete_user(user_id: int, admin: AdminUser, db: DBDep) -> dict[str, Any]:
        if user_id == admin["id"]:
            raise HTTPException(status_code=400, detail="Cannot delete your own account")
        success = db.delete_user(user_id)
        if not success:
            raise HTTPException(status_code=404, detail=ERR_USER_NOT_FOUND)
        return {"status": "success"}

    @app.delete(
        "/api/admin/users/{user_id}/identities/{provider}",
        responses={404: {"description": "Identity not found"}},
    )
    async def delete_user_identity(
        user_id: int, provider: str, admin: AdminUser, db: DBDep
    ) -> dict[str, Any]:
        success = db.unlink_identity(user_id, provider)
        if not success:
            raise HTTPException(status_code=404, detail="Identity not found")
        return {"status": "success"}


def _register_system_api(app: FastAPI) -> None:
    @app.get("/api/system/status")
    async def get_system_status(db: DBDep) -> dict[str, Any]:
        init_status = db.is_initialized()
        idp_list = [
            {
                "id": p["id"],
                "name": p["name"],
                "provider": p["provider"],
                "auth_key": get_oauth_client_name(p),
            }
            for p in db.get_identity_providers()
        ]
        return {
            "has_idp": init_status["has_idp"] or settings.single_user_mode,
            "has_admin": init_status["has_admin"] or settings.single_user_mode,
            "is_ready": init_status["is_ready"] or settings.single_user_mode,
            "providers": idp_list,
            "single_user_mode": settings.single_user_mode,
            "version": __version__,
        }

    @app.post(
        "/api/system/idp",
        responses={403: {"description": "System already initialized with an admin"}},
    )
    async def configure_idp(body: IdpCreate, db: DBDep) -> dict[str, Any]:
        init_status = db.is_initialized()
        if init_status["has_admin"] and init_status["has_idp"]:
            raise HTTPException(
                status_code=403,
                detail="System already initialized. Use the Admin panel (/admin) to manage identity providers.",  # noqa: E501
            )
        idp_id = _validate_and_save_idp(body, db)
        return {"status": "success", "id": idp_id}


OAUTH_AUTHORIZE_PATH = "/mcp/oauth/authorize"


def _oauth_resume_path(next_url: str) -> str | None:
    """Where to send the browser after login to resume an MCP OAuth flow.

    ``oauth_next`` is a plain cookie, so its value cannot be trusted as a
    redirect target. Only the authorize endpoint is ever stored in it; return
    that as a same-origin relative path and ignore anything else.
    """
    from urllib.parse import urlsplit

    parts = urlsplit(next_url)
    if parts.path != OAUTH_AUTHORIZE_PATH:
        return None
    return f"{OAUTH_AUTHORIZE_PATH}?{parts.query}" if parts.query else OAUTH_AUTHORIZE_PATH


def _register_auth_api(app: FastAPI) -> None:
    @app.get("/auth/login/{provider}", responses={404: {"description": "Provider not found"}})
    async def login(request: Request, provider: str, db: DBDep, merge: bool = False):
        register_oauth_clients(db)
        client = oauth.create_client(provider)
        if not client:
            raise HTTPException(status_code=404, detail="Provider not found")

        redirect_uri = str(request.url_for("auth_callback", provider=provider))
        if settings.base_url:
            redirect_uri = settings.base_url.rstrip("/") + f"/auth/callback/{provider}"

        response = await client.authorize_redirect(request, redirect_uri)

        # If a merge was requested, set a secure short-lived cookie to track intent.
        # This prevents CSRF-style merge attacks.
        if merge:
            session_cookie = request.cookies.get("jfyi_session")
            if session_cookie:
                payload = verify_session_cookie(session_cookie)
                if payload:
                    response.set_cookie(
                        "jfyi_merge_intent",
                        str(payload["user_id"]),
                        httponly=True,
                        secure=True,
                        max_age=300,  # 5 minutes
                        samesite="Lax",
                    )
        return response

    @app.get("/auth/callback/{provider}", responses={404: {"description": "Provider not found"}})
    async def auth_callback(request: Request, provider: str, db: DBDep):
        register_oauth_clients(db)
        client = oauth.create_client(provider)
        if not client:
            raise HTTPException(status_code=404, detail="Provider not found")

        token = await client.authorize_access_token(request)
        if provider == "github":
            resp = await client.get("user", token=token)
            user_data = resp.json()
            sub = str(user_data["id"])
            email = user_data.get("email") or f"{sub}@github.local"
            name = user_data.get("name") or user_data.get("login")
        else:
            userinfo = token.get("userinfo")
            if not userinfo:
                userinfo = await client.userinfo(token=token)
            sub = str(userinfo["sub"])
            email = userinfo.get("email") or f"{sub}@{provider}.local"
            name = userinfo.get("name", "")

        # 1. Identify the JFYI account tied to this login identity
        auth_user = db.get_user_by_identity(provider, sub)

        # 2. Check for an active session (user is already logged in)
        session_cookie = request.cookies.get("jfyi_session")
        session_user_id = None
        if session_cookie:
            payload = verify_session_cookie(session_cookie)
            if payload:
                session_user_id = int(payload["user_id"])

        # 3. Check for a secure merge intent
        merge_intent_id = None
        merge_cookie = request.cookies.get("jfyi_merge_intent")
        if merge_cookie:
            # The cookie is client-controlled; a malformed value means "no intent",
            # not a 500 in the middle of a login.
            try:
                merge_intent_id = int(merge_cookie)
            except ValueError:
                merge_intent_id = None

        # CASE A: User is logged in AND explicitly requested a merge
        if session_user_id and merge_intent_id == session_user_id:
            if auth_user:
                # Merge the newly authenticated account (auth_user) into the session account
                if auth_user["id"] != session_user_id:
                    await asyncio.to_thread(db.merge_accounts, auth_user["id"], session_user_id)
            else:
                # This identity isn't tied to any JFYI user yet; just link it.
                db.link_identity(session_user_id, provider, sub)

            response = RedirectResponse(url="/")
            response.delete_cookie("jfyi_merge_intent")
            return response

        # CASE B: Identity linking (user is logged in but no merge parameter)
        if session_user_id and not auth_user:
            try:
                db.link_identity(session_user_id, provider, sub)
            except Exception:
                pass  # Already linked or collision
            return RedirectResponse(url="/")

        # CASE C: Normal login or new registration
        if auth_user:
            user_id = auth_user["id"]
        else:
            # We NO LONGER auto-link by email alone (security risk).
            # If the user isn't found by identity, they must register a new account.
            init_status = db.is_initialized()
            if init_status["has_admin"]:
                reg_open = db.get_setting(SETTING_REGISTRATION_OPEN, "true") == "true"
                if not reg_open:
                    return RedirectResponse(url="/login?error=registration_closed")
            is_admin = not init_status["has_admin"]
            user_id = db.create_user(email=email, name=name, is_admin=is_admin)
            db.link_identity(user_id, provider, sub)

        response = RedirectResponse(url="/")
        cookie_val = create_session_cookie(user_id)
        response.set_cookie(
            "jfyi_session",
            cookie_val,
            httponly=True,
            secure=True,
            max_age=settings.session_ttl_seconds,
            samesite="Lax",
        )
        response.delete_cookie("jfyi_merge_intent")
        next_url = request.cookies.get("oauth_next")
        if next_url:
            resume = _oauth_resume_path(next_url)
            if resume:
                response.headers["Location"] = resume
            response.delete_cookie("oauth_next")
        return response

    @app.post("/auth/logout")
    async def logout():
        response = RedirectResponse(url="/login")
        response.delete_cookie("jfyi_session")
        return response

    @app.get("/api/me")
    async def get_me(user: CurrentUser):
        return user

    @app.get("/api/me/identities")
    async def get_my_identities(user: CurrentUser, db: DBDep):
        return {"identities": db.list_user_identities(user["id"])}

    @app.post("/api/keys")
    async def generate_mcp_key(user: CurrentUser):
        token = create_mcp_jwt(user["id"])
        return {"mcp_api_key": token}


def _register_profile_api(app: FastAPI) -> None:
    # ── Notes (raw observation tier) ──────────────────────────────────────────
    @app.get("/api/profile/interview")
    async def get_interview_questions(_: CurrentUser) -> list[dict[str, Any]]:
        """Return the cold-start profile interview question set.

        Each question maps to a profile note category. The dashboard posts each
        answered question as a raw note via POST /api/profile/notes so the
        developer can review and promote them into rules through the normal flow.
        """
        return [
            {
                "id": "style",
                "category": "style",
                "question": "How do you prefer code to be structured?",
                "placeholder": (
                    "e.g. prefer small functions, early returns, "
                    "avoid deep nesting, functional over OOP…"
                ),
            },
            {
                "id": "testing",
                "category": "testing",
                "question": "What are your testing expectations?",
                "placeholder": (
                    "e.g. always write tests first, unit tests for all public "
                    "functions, integration tests over mocks…"
                ),
            },
            {
                "id": "architecture",
                "category": "architecture",
                "question": "What architectural patterns do you value?",
                "placeholder": (
                    "e.g. single responsibility, thin controllers, "
                    "explicit over implicit, avoid premature abstraction…"
                ),
            },
            {
                "id": "workflow",
                "category": "workflow",
                "question": "How do you like to work with an AI agent?",
                "placeholder": (
                    "e.g. small focused changes, always explain reasoning, "
                    "ask before refactoring, no unsolicited cleanup…"
                ),
            },
            {
                "id": "docs",
                "category": "docs",
                "question": "What are your documentation preferences?",
                "placeholder": (
                    "e.g. comments only for non-obvious WHY, "
                    "no docstrings on trivial functions, keep READMEs current…"
                ),
            },
        ]

    @app.get("/api/profile/notes")
    async def get_notes(
        current_user: CurrentUser, db: DBDep, category: str | None = None
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(db.get_notes, user_id=current_user["id"], category=category)

    @app.post("/api/profile/notes", status_code=201)
    async def create_note(body: NoteCreate, current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        note_id = db.add_note(
            user_id=current_user["id"],
            text=body.text,
            category=body.category,
            confidence=body.confidence,
            source="manual",
            agent_name=body.agent_name,
        )
        return {
            "id": note_id,
            "text": body.text,
            "category": body.category,
            "confidence": body.confidence,
            "agent_name": body.agent_name,
        }

    @app.put("/api/profile/notes/{note_id}", responses={404: {"description": "Note not found"}})
    async def update_note(
        note_id: int, body: NoteUpdate, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        ok = db.update_note(
            current_user["id"],
            note_id,
            body.text,
            body.category,
            body.confidence,
            body.agent_name,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Note not found")
        return {"id": note_id, **body.model_dump()}

    @app.delete(
        "/api/profile/notes/{note_id}",
        status_code=204,
        responses={404: {"description": "Note not found"}},
    )
    async def delete_note(note_id: int, current_user: CurrentUser, db: DBDep) -> None:
        ok = db.delete_note(current_user["id"], note_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Note not found")

    @app.post("/api/profile/notes/dismiss")
    async def dismiss_notes(
        body: NotesDismiss, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        """Set notes aside without deleting them; ``dismissed: false`` restores them."""
        updated = await asyncio.to_thread(
            db.set_notes_dismissed, current_user["id"], body.note_ids, body.dismissed
        )
        return {"updated": updated}

    # ── Rules (curated constitution tier) ─────────────────────────────────────
    @app.get("/api/profile/rules")
    async def get_rules(
        current_user: CurrentUser,
        db: DBDep,
        category: str | None = None,
        project_context: str | None = None,
    ) -> list[dict[str, Any]]:
        return db.get_rules(
            user_id=current_user["id"], category=category, project_context=project_context
        )

    @app.get("/api/profile/rules/delivery")
    async def get_rule_delivery(current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        """Which rules the token budget keeps from agents."""
        from ..constitution import omitted_rules

        omitted = await asyncio.to_thread(omitted_rules, db, current_user["id"])
        return {"budget": settings.constitution_token_budget, "omitted": omitted}

    @app.post("/api/profile/rules/validate")
    async def validate_rule(
        body: RuleValidateRequest, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        warnings = await asyncio.to_thread(
            db.validate_rule_candidate, current_user["id"], body.text
        )
        return {"warnings": warnings}

    @app.post("/api/profile/rules", status_code=201)
    async def create_rule(body: RuleCreate, current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        rule_id = db.add_rule(
            user_id=current_user["id"],
            text=body.text,
            category=body.category,
            source_note_ids=body.source_note_ids,
            scope=body.scope,
            project_id=body.project_id,
            confidence=body.confidence,
        )
        return {
            "id": rule_id,
            "text": body.text,
            "category": body.category,
            "source_note_ids": body.source_note_ids,
            "scope": body.scope,
            "project_id": body.project_id,
            "confidence": body.confidence,
        }

    @app.put("/api/profile/rules/{rule_id}", responses={404: {"description": "Rule not found"}})
    async def update_rule(
        rule_id: int, body: RuleUpdate, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        ok = db.update_rule(
            current_user["id"],
            rule_id,
            body.text,
            body.category,
            scope=body.scope,
            project_id=body.project_id,
            confidence=body.confidence,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Rule not found")
        return {"id": rule_id, **body.model_dump()}

    @app.delete(
        "/api/profile/rules/{rule_id}",
        status_code=204,
        responses={404: {"description": "Rule not found"}},
    )
    async def delete_rule(rule_id: int, current_user: CurrentUser, db: DBDep) -> None:
        ok = db.delete_rule(current_user["id"], rule_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Rule not found")


def _register_synthesis_api(app: FastAPI) -> None:
    from ..synthesizer import SERVER_PROVIDER, USER_PROVIDERS

    @app.get("/api/llm/models")
    async def get_server_llm_models(current_user: CurrentUser) -> dict[str, Any]:
        """Describe the server-managed inference endpoint and the models it advertises.

        Never returns the key. Used by the dashboard's rule-synthesis dialog to
        offer the 'server' provider and to populate its model picker from
        ``GET /v1/models`` (OpenAI-compatible endpoints only).
        """
        client = create_llm_client(timeout_s=10.0)
        if client is None:
            return {"configured": False, "models": []}
        info: dict[str, Any] = {"configured": True, **client.config.public(), "models": []}
        try:
            info["models"] = await client.list_models()
        except Exception as exc:
            info["error"] = f"Model discovery failed: {exc}"
        return info

    @app.get("/api/profile/synthesis-config")
    async def get_synthesis_config(current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        cfg = db.get_synthesis_config(current_user["id"])
        if not cfg:
            return {"configured": False}
        return {
            "configured": True,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "base_url": cfg["base_url"],
            "has_key": bool(cfg["api_key"]) or cfg["provider"] == SERVER_PROVIDER,
        }

    @app.put(
        "/api/profile/synthesis-config",
        responses={400: {"description": "Invalid provider or missing api_key"}},
    )
    async def save_synthesis_config(
        body: SynthesisConfigBody, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        if body.provider == SERVER_PROVIDER:
            # The server-managed endpoint carries its own credentials; the user
            # only (optionally) pins a model. Nothing secret is stored.
            db.save_synthesis_config(current_user["id"], SERVER_PROVIDER, body.model, "", None)
            return {"status": "saved"}
        if body.provider not in USER_PROVIDERS:
            raise HTTPException(
                status_code=400, detail="provider must be 'anthropic', 'openai' or 'server'"
            )
        if not body.model:
            raise HTTPException(status_code=400, detail="model is required")
        existing = db.get_synthesis_config(current_user["id"])
        # Switching providers silently reusing the old key is the primary source of
        # confusing 401/auth errors.  Require an explicit new key on provider change.
        if existing and existing["provider"] != body.provider and not body.api_key:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Changing provider from '{existing['provider']}' to '{body.provider}' "
                    "requires a new API key — the saved key belongs to a different provider."
                ),
            )
        api_key = body.api_key or (existing["api_key"] if existing else None)
        if not api_key:
            raise HTTPException(status_code=400, detail="api_key is required")
        db.save_synthesis_config(
            current_user["id"], body.provider, body.model, api_key, body.base_url
        )
        return {"status": "saved"}

    @app.post(
        "/api/profile/notes/synthesize",
        responses={
            400: {"description": "No config or insufficient notes"},
            422: {"description": "priorities keys are not note ids"},
            502: {"description": "LLM synthesis failed"},
        },
    )
    async def synthesize_notes(
        body: SynthesizeRequest, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        from ..synthesizer import RuleSynthesizer

        cfg = db.get_synthesis_config(current_user["id"])
        if not cfg:
            raise HTTPException(
                status_code=400,
                detail="No synthesis model configured. Save a model config first.",
            )

        all_notes = db.get_notes(current_user["id"])
        notes = [n for n in all_notes if n["id"] in body.note_ids]
        if len(notes) < 2:
            raise HTTPException(status_code=400, detail="Select at least 2 notes to synthesize.")

        try:
            priorities = {int(k): v for k, v in body.priorities.items()}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="priorities keys must be note ids") from exc
        if cfg["provider"] == SERVER_PROVIDER:
            synthesizer = RuleSynthesizer.from_server_config(model=cfg["model"] or None)
            if synthesizer is None:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Server-managed inference is not configured on this JFYI instance "
                        "(JFYI_ANTHROPIC_API_KEY or OPENAI_BASE_URL + OPENAI_API_KEY). "
                        "Choose another provider."
                    ),
                )
        else:
            synthesizer = RuleSynthesizer.from_user_config(
                provider=cfg["provider"],
                model=cfg["model"],
                api_key=cfg["api_key"],
                base_url=cfg["base_url"],
            )
        # Proposals become global rules, so a project's own rule must not hold one back.
        all_rules = await asyncio.to_thread(db.get_rules, current_user["id"])
        existing_rules = [r for r in all_rules if r["scope"] == "global"]
        try:
            synthesized = await synthesizer.synthesize(notes, priorities, existing_rules)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Synthesis failed: {exc}") from exc
        # The model may repeat an existing rule anyway; the preview flags it.
        for item in synthesized:
            item["warnings"] = await asyncio.to_thread(
                db.validate_rule_candidate, current_user["id"], item["text"]
            )

        return {"synthesized": synthesized, "source_count": len(notes)}

    @app.post("/api/profile/notes/synthesize/apply", status_code=201)
    async def apply_synthesized_notes(
        body: SynthesizeApplyRequest, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        """Persist LLM-drawn rules from a set of source notes.

        Notes are sources, rules are conclusions — applying does not touch
        the source notes. Each synthesized item becomes a row in
        `profile_rules` with rule_note_links populated from `source_note_ids`.
        An item whose source list is empty gets no links: linking it to every
        selected note would mark notes as used that the rule does not draw from.
        Only a client that leaves the list out altogether gets all of them.
        """

        def _sync_apply() -> int:
            allowed = set(body.source_note_ids)
            added_count = 0
            for item in body.synthesized:
                rule_text = item.text
                if settings.dlp_enabled:
                    rule_text, _ = redact(rule_text)
                cited = item.source_note_ids
                if cited is None:
                    cited = body.source_note_ids
                per_rule_ids = [nid for nid in cited if nid in allowed]
                db.add_rule(
                    user_id=current_user["id"],
                    text=rule_text,
                    category=item.category,
                    source_note_ids=per_rule_ids,
                    confidence=item.confidence,
                )
                added_count += 1
            return added_count

        added = await asyncio.to_thread(_sync_apply)
        return {"added": added, "source_count": len(body.source_note_ids)}


def _register_analytics_api(app: FastAPI) -> None:
    @app.get("/api/analytics/agents")
    async def get_agent_analytics(
        current_user: CurrentUser, analytics: AnalyticsDep
    ) -> list[dict[str, Any]]:
        profiles = analytics.get_agent_profiles(user_id=current_user["id"])
        return [
            {
                "name": p.name,
                "model": p.model,
                "total_interactions": p.total_interactions,
                "correction_rate_pct": p.correction_rate_pct,
                "avg_correction_latency_s": p.avg_correction_latency_s,
                "avg_friction_score": p.avg_friction_score,
                "sessions": p.sessions,
                "alignment_score": p.alignment_score,
            }
            for p in sorted(profiles, key=lambda x: x.alignment_score, reverse=True)
        ]

    @app.get("/api/analytics/friction-events")
    async def get_friction_events(
        current_user: CurrentUser, db: DBDep, agent_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            db.get_friction_events,
            user_id=current_user["id"],
            agent_id=agent_id,
            limit=max(limit, 0),
        )

    @app.post("/api/interactions", status_code=201)
    async def record_interaction(
        body: InteractionCreate, current_user: CurrentUser, analytics: AnalyticsDep
    ) -> dict[str, Any]:
        session_id = body.session_id or str(uuid.uuid4())
        friction = analytics.record_interaction(
            user_id=current_user["id"],
            agent_name=body.agent_name,
            session_id=session_id,
            prompt=body.prompt,
            response=body.response,
            correction_summary=body.correction_summary,
            was_corrected=body.was_corrected,
            correction_latency_s=body.correction_latency_s,
            num_edits=body.num_edits,
            model=body.model,
        )
        return {
            "agent_name": friction.agent_name,
            "session_id": friction.session_id,
            "friction_score": friction.score,
            "factors": friction.factors,
        }


def _register_developer_api(app: FastAPI) -> None:
    @app.get("/api/developer/summary")
    async def developer_summary(current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        return await asyncio.to_thread(db.developer_summary, current_user["id"])

    @app.get("/api/developer/trend")
    async def developer_trend(
        current_user: CurrentUser, db: DBDep, days: int = 30
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            db.developer_trend, current_user["id"], days=max(1, min(days, 365))
        )

    @app.get("/api/developer/friction-by-agent")
    async def developer_friction_by_agent(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(db.developer_friction_by_agent, current_user["id"])

    @app.get("/api/developer/rule-accumulation")
    async def developer_rule_accumulation(
        current_user: CurrentUser, db: DBDep, weeks: int = 12
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            db.developer_rule_accumulation, current_user["id"], weeks=max(1, min(weeks, 52))
        )

    @app.get("/api/developer/latency-distribution")
    async def developer_latency_distribution(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(db.developer_latency_distribution, current_user["id"])

    @app.get("/api/developer/rule-confidence")
    async def developer_rule_confidence(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(db.developer_rule_confidence, current_user["id"])

    @app.get("/api/developer/retirement-queue")
    async def developer_retirement_queue(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        from ..config import settings

        return await asyncio.to_thread(
            db.get_retirement_queue, current_user["id"], settings.rule_retirement_threshold
        )

    @app.get("/api/developer/rule-effectiveness")
    async def developer_rule_effectiveness(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(db.get_rule_effectiveness, current_user["id"])

    @app.get("/api/developer/rule-impact")
    async def developer_rule_impact(
        current_user: CurrentUser, db: DBDep, days: int = 30
    ) -> dict[str, Any]:
        days = max(1, min(days, 365))
        rules = await asyncio.to_thread(
            db.get_rule_impact, current_user["id"], days, RULE_IMPACT_MIN_INTERACTIONS
        )
        return {"days": days, "min_interactions": RULE_IMPACT_MIN_INTERACTIONS, "rules": rules}

    @app.post("/api/developer/run-decay")
    async def developer_run_decay(current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        from ..config import settings

        decayed = await asyncio.to_thread(
            db.run_rule_decay,
            current_user["id"],
            settings.rule_decay_delta,
            settings.rule_decay_window,
            settings.rule_decay_min_confidence,
        )
        return {"decayed_count": len(decayed), "decayed_rule_ids": decayed}

    @app.get("/api/developer/constitution-budget")
    async def developer_constitution_budget(current_user: CurrentUser, db: DBDep) -> dict[str, Any]:
        return await asyncio.to_thread(db.get_constitution_budget, current_user["id"])

    @app.get("/api/developer/vibe-matches")
    async def developer_vibe_matches(
        current_user: CurrentUser, db: DBDep, limit: int = 20
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            db.get_vibe_matches, current_user["id"], limit=max(0, min(limit, 100))
        )

    @app.get("/api/analytics/friction-clusters")
    async def analytics_friction_clusters(
        current_user: CurrentUser, db: DBDep
    ) -> list[dict[str, Any]]:
        from ..clustering import get_clusters_for_user

        return await asyncio.to_thread(get_clusters_for_user, db, current_user["id"])


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ERR_JOURNAL_NOT_FOUND = "Journal entry not found"
ERR_INVALID_ENTRY_TYPE = "Invalid entry type"
RESPONSES_422: dict[int | str, dict[str, Any]] = {422: {"description": "Validation error"}}
RESPONSES_JOURNAL_ITEM: dict[int | str, dict[str, Any]] = {
    404: {"description": ERR_JOURNAL_NOT_FOUND},
    422: {"description": "Validation error"},
}


def _validate_journal_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not _DATE_RE.match(value):
        raise HTTPException(status_code=422, detail="entry_date must be YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="entry_date is not a valid calendar date"
        ) from exc
    return value


def _register_journal_read_api(app: FastAPI) -> None:
    """Read endpoints for Developer & Work Journal."""

    @app.get("/api/journal", responses=RESPONSES_422)
    async def list_journal(
        current_user: CurrentUser,
        db: DBDep,
        from_date: str | None = None,
        to_date: str | None = None,
        project_id: str | None = None,
        type: str | None = None,
        source: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if type and type != "all" and type not in Database.JOURNAL_ENTRY_TYPES:
            raise HTTPException(status_code=422, detail=ERR_INVALID_ENTRY_TYPE)
        return await asyncio.to_thread(
            db.journal_list,
            user_id=current_user["id"],
            from_date=_validate_journal_date(from_date),
            to_date=_validate_journal_date(to_date),
            project_id=project_id,
            entry_type=type,
            source=source,
            limit=limit,
        )

    @app.get("/api/journal/{entry_id}", responses=RESPONSES_JOURNAL_ITEM)
    async def get_journal_entry(
        entry_id: int, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        entry = await asyncio.to_thread(db.journal_get, current_user["id"], entry_id)
        if not entry:
            raise HTTPException(status_code=404, detail=ERR_JOURNAL_NOT_FOUND)
        return entry


def _redact_journal_fields(
    title: str | None,
    content: str | None,
    friction: str | None = None,
    project_id: str | None = None,
    tags: list[str] | None = None,
) -> tuple[str | None, str | None, str | None, str | None, list[str] | None]:
    if not settings.dlp_enabled:
        return title, content, friction, project_id, tags
    r_title = redact(title)[0] if title is not None else None
    r_content = redact(content)[0] if content is not None else None
    r_friction = redact(friction)[0] if friction is not None else None
    r_project = redact(project_id)[0] if project_id is not None else None
    r_tags = [redact(t)[0] for t in tags] if tags is not None else None
    return r_title, r_content, r_friction, r_project, r_tags


def _register_journal_create(app: FastAPI) -> None:
    """Create endpoint for Developer & Work Journal."""

    @app.post("/api/journal", status_code=201, responses=RESPONSES_422)
    async def create_journal_entry(
        body: JournalEntryCreate, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        if body.entry_type not in Database.JOURNAL_ENTRY_TYPES:
            raise HTTPException(status_code=422, detail=ERR_INVALID_ENTRY_TYPE)
        if not body.title.strip():
            raise HTTPException(status_code=422, detail="Title must not be empty")
        title, content, friction, project_id, tags = _redact_journal_fields(
            body.title, body.content_md, body.friction_summary, body.project_id, body.tags
        )
        try:
            entry_id = await asyncio.to_thread(
                db.journal_add,
                user_id=current_user["id"],
                title=title or "",
                content_md=content or "",
                entry_type=body.entry_type,
                source="manual",
                entry_date=_validate_journal_date(body.entry_date),
                project_id=project_id,
                tags=tags,
                friction_summary=friction,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        entry = await asyncio.to_thread(db.journal_get, current_user["id"], entry_id)
        assert entry is not None
        return entry


def _validate_journal_update_body(body: JournalEntryUpdate) -> None:
    if body.entry_type is not None and body.entry_type not in Database.JOURNAL_ENTRY_TYPES:
        raise HTTPException(status_code=422, detail=ERR_INVALID_ENTRY_TYPE)
    if body.source is not None and body.source != "manual":
        raise HTTPException(status_code=422, detail="Only promotion to 'manual' is allowed")


async def _resolve_update_source(
    db: Database, user_id: int, entry_id: int, requested: str | None
) -> str | None:
    if requested is not None:
        return requested
    entry = await asyncio.to_thread(db.journal_get, user_id, entry_id)
    if entry and entry.get("source") == "agent":
        return "manual"
    return None


def _register_journal_update(app: FastAPI) -> None:
    """Update endpoint for Developer & Work Journal."""

    @app.put("/api/journal/{entry_id}", responses=RESPONSES_JOURNAL_ITEM)
    async def update_journal_entry(
        entry_id: int, body: JournalEntryUpdate, current_user: CurrentUser, db: DBDep
    ) -> dict[str, Any]:
        _validate_journal_update_body(body)
        fields = body.model_fields_set
        title, content, friction, project_id, tags = _redact_journal_fields(
            body.title,
            body.content_md,
            body.friction_summary,
            body.project_id,
            body.tags if "tags" in fields else None,
        )
        source = await _resolve_update_source(db, current_user["id"], entry_id, body.source)
        try:
            ok = await asyncio.to_thread(
                db.journal_update,
                current_user["id"],
                entry_id,
                title=title,
                content_md=content,
                entry_type=body.entry_type,
                entry_date=_validate_journal_date(body.entry_date),
                project_id=project_id,
                tags=tags if "tags" in fields else None,
                friction_summary=friction,
                clear_project="project_id" in fields and body.project_id is None,
                clear_friction="friction_summary" in fields and body.friction_summary is None,
                source=source,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail=ERR_JOURNAL_NOT_FOUND)
        entry = await asyncio.to_thread(db.journal_get, current_user["id"], entry_id)
        assert entry is not None
        return entry


def _register_journal_delete(app: FastAPI) -> None:
    """Delete endpoint for Developer & Work Journal."""

    @app.delete(
        "/api/journal/{entry_id}",
        status_code=204,
        responses={404: {"description": ERR_JOURNAL_NOT_FOUND}},
    )
    async def delete_journal_entry(entry_id: int, current_user: CurrentUser, db: DBDep) -> None:
        ok = await asyncio.to_thread(db.journal_delete, current_user["id"], entry_id)
        if not ok:
            raise HTTPException(status_code=404, detail=ERR_JOURNAL_NOT_FOUND)


def _register_journal_api(app: FastAPI) -> None:
    """Developer & Work Journal — REST CRUD, strictly scoped to the current user."""
    _register_journal_read_api(app)
    _register_journal_create(app)
    _register_journal_update(app)
    _register_journal_delete(app)


class ClientRegistration(BaseModel):
    client_name: str
    client_uri: str | None = None
    redirect_uris: list[str]
    grant_types: list[str] = ["authorization_code", "refresh_token"]
    response_types: list[str] = ["code"]
    token_endpoint_auth_method: str = "none"


def _agents_md_response(
    rules: list[dict[str, Any]],
    omitted: int,
    project_context: str | None,
) -> Response:
    """Render budget-capped rules as a CLAUDE.md / AGENTS.md markdown block."""
    from ..prompt import count_tokens, render_read_only_block

    project_note = f" (+ project rules for '{project_context}')" if project_context else ""
    lines = [
        "<!-- JFYI Developer Constitution — auto-generated; do not edit manually -->",
        "<!-- Regenerate: GET /api/export/agents-md -->",
        f"<!-- {len(rules)} rule(s){project_note}"
        f" · {count_tokens(render_read_only_block(rules))} tokens -->",
    ]
    if omitted:
        lines.append(f"<!-- {omitted} rule(s) omitted by token budget -->")
    lines.extend(["", "## Developer Constitution", ""])
    for r in rules:
        category = r.get("category", "general")
        lines.append(f"- [{category}] {r.get('text', r.get('rule', ''))}")

    safe_context = (
        "".join(c for c in project_context if c.isalnum() or c in ("-", "_"))
        if project_context
        else ""
    )
    fname = "AGENTS.md" if not safe_context else f"AGENTS-{safe_context}.md"
    return Response(
        content="\n".join(lines),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


def _register_export_api(app: FastAPI) -> None:
    """Routes that export user-scoped data to JSON or CSV for backup/analysis."""
    from ..exports import (
        AGENT_STATS_FIELDS,
        INTERACTION_FIELDS,
        RULE_FIELDS,
        all_bundle,
        analytics_bundle,
        filename,
        parse_json_field,
        profile_bundle,
        rows_to_csv,
        to_json,
    )

    def _csv_response(content: str, kind: str) -> Response:
        return Response(
            content=content,
            media_type="text/csv",
            headers={"Content-Disposition": (f'attachment; filename="{filename(kind, "csv")}"')},
        )

    def _json_response(payload: Any, kind: str) -> Response:
        return Response(
            content=to_json(payload),
            media_type="application/json",
            headers={"Content-Disposition": (f'attachment; filename="{filename(kind, "json")}"')},
        )

    @app.get("/api/export/profile")
    async def export_profile(
        current_user: CurrentUser, db: DBDep, format: str = "json"
    ) -> Response:
        uid = current_user["id"]
        rules = await asyncio.to_thread(db.get_rules, user_id=uid)
        if format == "csv":
            return _csv_response(rows_to_csv(rules, RULE_FIELDS), "profile")
        notes = await asyncio.to_thread(db.get_notes, user_id=uid)
        return _json_response(profile_bundle(rules, notes), "profile")

    @app.get("/api/export/interactions")
    async def export_interactions(
        current_user: CurrentUser,
        db: DBDep,
        format: str = "json",
        since: str | None = None,
    ) -> Response:
        rows = await asyncio.to_thread(
            db.export_interactions, user_id=current_user["id"], since=since
        )
        if format == "csv":
            return _csv_response(rows_to_csv(rows, INTERACTION_FIELDS), "interactions")
        # Parse the JSON-stringified `metadata` column so the JSON export is
        # single-encoded throughout (avoids a JSON string inside a JSON payload).
        parse_json_field(rows, "metadata")
        return _json_response(rows, "interactions")

    @app.get("/api/export/analytics")
    async def export_analytics(
        current_user: CurrentUser, db: DBDep, format: str = "json"
    ) -> Response:
        uid = current_user["id"]
        agents = await asyncio.to_thread(db.get_agent_stats, user_id=uid)
        if format == "csv":
            return _csv_response(rows_to_csv(agents, AGENT_STATS_FIELDS), "analytics")
        vibe = await asyncio.to_thread(db.get_vibe_matches, user_id=uid, limit=1000)
        clusters = await asyncio.to_thread(db.get_friction_clusters, user_id=uid)
        return _json_response(analytics_bundle(agents, vibe, clusters), "analytics")

    @app.get("/api/export/agents-md")
    async def export_agents_md(
        current_user: CurrentUser,
        db: DBDep,
        project_context: str | None = None,
        project_remote: str | None = None,
        session_id: str | None = None,
    ) -> Response:
        """The constitution as Markdown.

        The Claude Code plugin passes ``session_id``: the rules are then recorded
        as delivered to that session. A plain download records nothing. It also
        passes the checkout's git remote as ``project_remote``.
        """
        from starlette.background import BackgroundTask

        from ..constitution import is_session_id, record_delivery, select_rules
        from ..prompt import count_tokens, render_read_only_block

        uid = current_user["id"]
        rules, omitted = await asyncio.to_thread(
            select_rules,
            db,
            uid,
            project_context=project_context,
            project_remote=project_remote,
        )
        response = _agents_md_response(rules, len(omitted), project_context)
        if is_session_id(session_id) and rules:
            tokens = count_tokens(render_read_only_block(rules))
            # After the response: a slow write must not use up the hook's time limit.
            response.background = BackgroundTask(
                record_delivery, db, uid, rules, tokens, session_id
            )
        return response

    @app.get("/api/export/all")
    async def export_all(current_user: CurrentUser, db: DBDep) -> Response:
        uid = current_user["id"]
        # Run all DB queries in a thread so the route doesn't block the loop.
        bundle = await asyncio.to_thread(
            lambda: all_bundle(
                rules=db.get_rules(user_id=uid),
                notes=db.get_notes(user_id=uid),
                interactions=db.export_interactions(user_id=uid),
                agents=db.get_agent_stats(user_id=uid),
                vibe_matches=db.get_vibe_matches(user_id=uid, limit=10000),
                friction_clusters=db.get_friction_clusters(user_id=uid),
                friction_events=db.get_friction_events(user_id=uid, limit=10000),
            )
        )
        return _json_response(bundle, "backup")


# Authorization codes are single-use and short-lived (RFC 6749 §4.1.2 recommends ≤10 min).
OAUTH_CODE_TTL_SECONDS = 600
# What POST /mcp/oauth/token reports as expires_in — must match the issued JWT's lifetime.
MCP_TOKEN_TTL_DAYS = 365
# RFC 7636 §4.1/§4.2: code_verifier and code_challenge are 43–128 unreserved characters.
_PKCE_VALUE_RE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")


def _pkce_value_ok(value: Any) -> bool:
    """True when ``value`` has the RFC 7636 code_verifier / code_challenge syntax."""
    return isinstance(value, str) and _PKCE_VALUE_RE.fullmatch(value) is not None


def _pkce_verified(code_data: dict[str, Any], code_verifier: Any) -> bool:
    """Check the RFC 7636 code_verifier against the challenge stored with the code.

    A code issued without a challenge has nothing to verify. Once a challenge was
    sent, the verifier is mandatory — otherwise an intercepted code could be
    redeemed by anyone, since MCP clients are public (no client secret). A
    challenge or verifier outside the RFC 7636 syntax (43–128 unreserved
    characters) never verifies.
    """
    import base64
    import hashlib
    import hmac

    challenge = code_data.get("code_challenge")
    if challenge is None:
        return True
    if not _pkce_value_ok(challenge) or not _pkce_value_ok(code_verifier):
        return False
    method = code_data.get("code_challenge_method") or "plain"
    if method == "S256":
        digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
        expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    elif method == "plain":
        expected = code_verifier
    else:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), str(challenge).encode("utf-8"))


def _redirect_uri_matches(code_data: dict[str, Any], redirect_uri: Any) -> bool:
    """Check the token request's redirect_uri against the one the code was issued for.

    RFC 6749 §4.1.3: when ``/authorize`` received a redirect_uri (it always does
    here), the token request must repeat it and the two must be identical. A
    code issued with a PKCE challenge may omit it: the verified code_verifier
    already binds the code to the client that started the flow (OAuth 2.1,
    RFC 9700 §2.1.1). When it is sent, it must match either way.
    """
    if redirect_uri is None:
        return bool(code_data.get("code_challenge"))
    return redirect_uri == code_data["redirect_uri"]


def _register_oauth_server_api(app: FastAPI) -> None:
    import secrets
    import time
    from urllib.parse import urlencode, urlparse

    _ALLOWED_REDIRECT_HOSTS = {"localhost", "127.0.0.1", "::1"}

    from fastapi.responses import JSONResponse

    @app.get("/.well-known/oauth-authorization-server")
    async def oauth_discovery(request: Request):
        base_url = str(request.base_url).rstrip("/")
        if settings.base_url:
            base_url = settings.base_url.rstrip("/")
        return {
            "issuer": base_url,
            "authorization_endpoint": f"{base_url}/mcp/oauth/authorize",
            "token_endpoint": f"{base_url}/mcp/oauth/token",
            "registration_endpoint": f"{base_url}/mcp/oauth/register",
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256", "plain"],
        }

    # For MCP dynamic registration
    @app.post("/mcp/oauth/register")
    async def oauth_register(client: ClientRegistration):
        client_id = f"mcp_client_{secrets.token_hex(8)}"
        return {
            "client_id": client_id,
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": client.grant_types,
            "response_types": client.response_types,
            "token_endpoint_auth_method": client.token_endpoint_auth_method,
        }

    # In-memory code store for simple OAuth flow
    # In a real production app, this should go to the SQLite DB
    auth_codes: dict[str, dict[str, Any]] = {}

    @app.get("/mcp/oauth/authorize", response_class=HTMLResponse)
    async def oauth_authorize(
        request: Request,
        client_id: str,
        redirect_uri: str,
        state: str,
        response_type: str = "code",
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
    ):
        # Ensure user is logged in
        user_id = None
        session_cookie = request.cookies.get("jfyi_session")
        if session_cookie:
            payload = verify_session_cookie(session_cookie)
            if payload:
                user_id = payload.get("user_id")

        # A session only counts while its account exists; otherwise sign in again.
        if user_id and not await asyncio.to_thread(request.app.state.db.get_user_by_id, user_id):
            user_id = None

        if not user_id:
            auth_url = str(request.url)
            response = RedirectResponse(url="/")
            response.set_cookie(
                "oauth_next",
                auth_url,
                httponly=True,
                secure=True,  # same policy as jfyi_session, which this flow resumes into
                max_age=300,
                samesite="lax",
            )
            return response

        # Validate redirect_uri: only localhost/loopback allowed (MCP CLI OAuth).
        parsed = urlparse(redirect_uri)
        if parsed.hostname not in _ALLOWED_REDIRECT_HOSTS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": "redirect_uri must target localhost",
                },
            )

        # PKCE is optional, but a code_challenge that is sent must be well-formed.
        if code_challenge is not None and not _pkce_value_ok(code_challenge):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": "code_challenge must be 43-128 unreserved characters",
                },
            )

        if code_challenge and (code_challenge_method or "plain") not in ("S256", "plain"):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": "code_challenge_method must be S256 or plain",
                },
            )

        # Drop expired codes so abandoned flows cannot grow the store without bound.
        now = time.monotonic()
        for stale in [c for c, d in auth_codes.items() if d["expires_at"] <= now]:
            auth_codes.pop(stale, None)

        # Generate authorization code
        code = secrets.token_urlsafe(32)
        auth_codes[code] = {
            "expires_at": now + OAUTH_CODE_TTL_SECONDS,
            "user_id": user_id,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
        }

        # Auto-approve for MCP CLI tools since they are initiating this locally
        redirect_params = {"code": code, "state": state}
        redirect_url = f"{redirect_uri}?{urlencode(redirect_params)}"
        return RedirectResponse(url=redirect_url)

    @app.post("/mcp/oauth/token")
    async def oauth_token(request: Request):
        form_data = await request.form()
        grant_type = form_data.get("grant_type")

        if grant_type == "authorization_code":
            code = form_data.get("code")
            client_id = form_data.get("client_id")

            if not isinstance(code, str) or code not in auth_codes:
                return JSONResponse(status_code=400, content={"error": "invalid_grant"})

            # Single use: the code is consumed even when a later check fails.
            code_data = auth_codes.pop(code)

            if code_data["expires_at"] <= time.monotonic():
                return JSONResponse(status_code=400, content={"error": "invalid_grant"})

            if code_data["client_id"] != client_id:
                return JSONResponse(status_code=400, content={"error": "invalid_client"})

            if not _pkce_verified(code_data, form_data.get("code_verifier")):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_grant",
                        "error_description": "PKCE verification failed",
                    },
                )

            if not _redirect_uri_matches(code_data, form_data.get("redirect_uri")):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_grant",
                        "error_description": "redirect_uri does not match the authorize request",
                    },
                )

            # Create a long-lived JWT for the MCP Server
            access_token = create_mcp_jwt(code_data["user_id"], MCP_TOKEN_TTL_DAYS)

            return {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": MCP_TOKEN_TTL_DAYS * 86400,
            }
        else:
            return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})


class ProxySchemeMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if "x-forwarded-proto" in request.headers:
            proto = request.headers["x-forwarded-proto"].split(",")[0].strip()
            request.scope["scheme"] = proto
        return await call_next(request)


def create_app(
    db: Database,
    analytics: AnalyticsEngine,
    summarizer: Summarizer | None = None,
    inference_engine: InferenceEngine | None = None,
) -> FastAPI:
    """Create and configure the FastAPI web dashboard."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        background_tasks = [
            asyncio.create_task(t.run()) for t in (summarizer, inference_engine) if t is not None
        ]
        yield
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)

    app = FastAPI(
        title="JFYI Dashboard",
        description="JFYI MCP Server & Analytics Hub - Web Dashboard",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(ProxySchemeMiddleware)

    app.state.db = db
    app.state.analytics = analytics

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.jwt_secret.get_secret_value(),
        max_age=settings.session_ttl_seconds,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if settings.single_user_mode:
        local_user = db.get_user_by_email(LOCAL_USER_EMAIL)
        if not local_user:
            db.create_user(email=LOCAL_USER_EMAIL, name="Local Admin", is_admin=True)

    _register_admin_api(app)
    _register_admin_idps_api(app)
    _register_admin_settings_api(app)
    _register_system_api(app)
    _register_auth_api(app)
    _register_profile_api(app)
    _register_synthesis_api(app)
    _register_analytics_api(app)
    _register_developer_api(app)
    _register_journal_api(app)
    _register_export_api(app)
    _register_oauth_server_api(app)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> str:
        index = STATIC_DIR / "index.html"
        if index.exists():
            return index.read_text()
        return "<h1>JFYI Dashboard</h1><p>Static files not found.</p>"

    @app.get("/reports/vibe-profile", response_class=HTMLResponse)
    async def vibe_profile_report(
        current_user: CurrentUser, db: DBDep, analytics: AnalyticsDep
    ) -> str:
        from ..reports import (
            build_vibe_profile,
            render_vibe_profile_html,
            synthesise_narrative,
        )

        # build_vibe_profile runs several synchronous DB queries; offload to a
        # thread so it doesn't block the event loop.
        sections = await asyncio.to_thread(build_vibe_profile, current_user["id"], db, analytics)
        narrative = await synthesise_narrative(sections)
        return render_vibe_profile_html(current_user, sections, narrative)

    return app
