"""JFYI Command-Line Interface."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer
from rich.console import Console

from . import __version__

app = typer.Typer(name="jfyi", help="JFYI — Just For Your Information MCP Server & Analytics Hub")
console = Console()


def _get_db_and_analytics(data_dir: Path):
    from .analytics import AnalyticsEngine
    from .config import settings
    from .database import Database
    from .retrieval import create_retriever
    from .server import _TOOL_CATALOGUE
    from .vector import create_vector_store

    vs = None
    if settings.enable_vector_db:
        vs = create_vector_store(settings.chromadb_host, settings.chromadb_port)
    db = Database(data_dir / "jfyi.db", vector_store=vs)
    analytics = AnalyticsEngine(db)
    retriever = None
    if settings.itr_enabled:
        retriever = create_retriever(vs, _TOOL_CATALOGUE)
    return db, analytics, retriever


def _ephemeral_secret_warning(settings) -> str | None:
    """Return a warning when the signing secret will not survive a restart.

    ``jwt_secret`` defaults to a random per-process value. Outside single-user
    mode that silently invalidates every MCP token and dashboard session each
    time the process restarts.
    """
    if settings.single_user_mode or "jwt_secret" in settings.model_fields_set:
        return None
    return (
        "JFYI_JWT_SECRET is not set: a random secret was generated for this process. "
        "Every MCP token and dashboard session stops working when the server restarts. "
        "Set JFYI_JWT_SECRET to a long random value to keep them valid."
    )


def _warn_if_ephemeral_secret() -> None:
    from .config import settings

    message = _ephemeral_secret_warning(settings)
    if message:
        console.print(f"[bold yellow]WARNING:[/bold yellow] {message}")


async def _authenticate(request, db, settings) -> int | None:
    from .auth import mcp_user_id_from_headers

    # The user lookups are synchronous SQLite reads; run them off the event loop
    # so an authenticated request does not stall every other connection.
    if settings.single_user_mode:
        user = await asyncio.to_thread(db.get_user_by_email, "local@jfyi.internal")
        return user["id"] if user else None

    # A valid signature is not enough: the token outlives the account, so a
    # deleted user's token must stop working.
    user_id = mcp_user_id_from_headers(request.headers)
    if user_id is None or not await asyncio.to_thread(db.get_user_by_id, user_id):
        return None
    return user_id


def _unauthorized(request=None):
    from starlette.responses import JSONResponse

    from .config import settings

    base_url = (settings.base_url or (str(request.base_url) if request else "")).rstrip("/")
    metadata_url = f"{base_url}/.well-known/oauth-authorization-server"
    return JSONResponse(
        {"error": "invalid_token", "error_description": "Unauthorized"},
        status_code=401,
        headers={"www-authenticate": f'Bearer realm="jfyi", resource_metadata="{metadata_url}"'},
    )


def _init_options(mcp_server):
    from mcp.server.lowlevel.server import NotificationOptions
    from mcp.server.models import InitializationOptions

    return InitializationOptions(
        server_name="jfyi",
        server_version=__version__,
        capabilities=mcp_server.get_capabilities(
            notification_options=NotificationOptions(),
            experimental_capabilities={},
        ),
    )


def _session_principal(user_id: int):
    """The SDK principal that binds a legacy SSE session to a JFYI user.

    ``SseServerTransport`` records ``scope["user"]`` when a session opens and
    answers 404 to any message whose ``scope["user"]`` differs, so setting the
    same principal on both requests ties the session to the user who opened it.
    """
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    return AuthenticatedUser(
        AccessToken(token="", client_id=f"jfyi-user:{user_id}", scopes=[], subject=str(user_id))
    )


def _build_sse_handler(db, analytics, sse_transport, build_mcp_server, settings, retriever=None):
    """Legacy MCP SSE transport (GET to open long-poll; POST /mcp/messages/ for JSON-RPC)."""
    from starlette.requests import Request

    async def handle_sse(request: Request):
        user_id = await _authenticate(request, db, settings)
        if not user_id:
            return _unauthorized(request)

        mcp_server = build_mcp_server(db, analytics, user_id=user_id, retriever=retriever)

        class SseResponse:
            async def __call__(self, scope, receive, send):
                scope = {**scope, "user": _session_principal(user_id)}
                async with sse_transport.connect_sse(scope, receive, send) as (
                    read_stream,
                    write_stream,
                ):
                    await mcp_server.run(read_stream, write_stream, _init_options(mcp_server))

        return SseResponse()

    return handle_sse


def _build_message_handler(db, sse_transport, settings):
    """Authenticate every JSON-RPC message posted to a legacy SSE session.

    The SDK's SSE client posts messages with the same headers (and token) it
    opened the stream with, so each message is authenticated like any other
    MCP request: a deleted account's session stops accepting messages, and a
    session only accepts messages from the user who opened it.
    """
    from starlette.requests import Request

    async def handle_message(scope, receive, send):
        request = Request(scope, receive)
        user_id = await _authenticate(request, db, settings)
        if not user_id:
            return await _unauthorized(request)(scope, receive, send)
        scope = {**scope, "user": _session_principal(user_id)}
        await sse_transport.handle_post_message(scope, receive, send)

    return handle_message


def _build_streamable_handler(db, analytics, build_mcp_server, settings, retriever=None):
    """MCP Streamable HTTP transport (single POST endpoint, stateless per request).

    Authentication is HTTP-level (401 + ``WWW-Authenticate`` carrying the OAuth
    resource metadata), and the MCP server is built per request, bound to the
    authenticated user. The SDK's ``StreamableHTTPSessionManager`` in stateless
    mode owns the per-request transport lifecycle — including terminating it
    once the response is written, so no server task outlives the request.
    """
    import logging

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.requests import Request

    # The manager announces every start/stop at INFO; per request that is noise.
    logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.WARNING)

    async def handle_streamable(request: Request):
        user_id = await _authenticate(request, db, settings)
        if not user_id:
            return _unauthorized(request)

        mcp_server = build_mcp_server(db, analytics, user_id=user_id, retriever=retriever)

        class StreamableResponse:
            async def __call__(self, scope, receive, send):
                manager = StreamableHTTPSessionManager(
                    app=mcp_server, stateless=True, json_response=False
                )
                async with manager.run():
                    await manager.handle_request(scope, receive, send)

        return StreamableResponse()

    return handle_streamable


def _mount_mcp_routes(web_app, db, analytics, retriever=None):
    """Attach both MCP transports to the dashboard app.

    - ``GET /mcp/sse`` opens a legacy SSE long-poll stream; its JSON-RPC
      messages arrive on ``POST /mcp/messages/``, each authenticated and
      bound to the user who opened the stream.
    - ``POST /mcp`` (canonical) and ``POST /mcp/sse`` are MCP Streamable HTTP,
      stateless per request — the transport Claude Code, Gemini, Cursor and
      opencode use. A fresh MCP server bound to the authenticated user is built
      for every request, so a JFYI restart cannot strand a live session.

    Kept separate from ``serve()`` so the route table and the per-request
    handlers can be exercised in tests through an ASGI client.
    """
    from mcp.server.sse import SseServerTransport

    from .config import settings
    from .server import build_mcp_server

    sse_transport = SseServerTransport("/mcp/messages/")

    handle_sse = _build_sse_handler(
        db,
        analytics,
        sse_transport,
        build_mcp_server,
        settings,
        retriever=retriever,
    )
    handle_message = _build_message_handler(db, sse_transport, settings)
    handle_streamable = _build_streamable_handler(
        db,
        analytics,
        build_mcp_server,
        settings,
        retriever=retriever,
    )

    web_app.add_route("/mcp/sse", handle_sse, methods=["GET", "HEAD", "OPTIONS"])
    web_app.add_route("/mcp", handle_streamable, methods=["POST", "DELETE"])
    web_app.add_route("/mcp/sse", handle_streamable, methods=["POST", "DELETE"])
    web_app.mount("/mcp/messages/", app=handle_message)
    return web_app


@app.command()
def serve(
    host: str = typer.Option("0.0.0.0", help="Host to bind the MCP server"),
    port: int = typer.Option(8080, help="Port for SSE/HTTP transport"),
    transport: str = typer.Option("sse", help="Transport type: 'sse' or 'stdio'"),
    data_dir: Path = typer.Option(Path("/data"), help="Directory for persistent storage"),
) -> None:
    """Start the JFYI MCP server."""
    db, analytics, retriever = _get_db_and_analytics(data_dir)

    from .inference import create_inference_engine
    from .summarizer import create_summarizer

    summarizer = create_summarizer(db)
    inference_engine = create_inference_engine(db)

    if transport == "stdio":
        console.print(f"[cyan]Starting JFYI MCP server v{__version__} (stdio transport)…[/cyan]")
        from .server import run_stdio

        asyncio.run(
            run_stdio(
                db,
                analytics,
                summarizer=summarizer,
                inference_engine=inference_engine,
                retriever=retriever,
            )
        )
    else:
        console.print(
            f"[cyan]Starting JFYI MCP server v{__version__} (SSE) on {host}:{port}…[/cyan]"
        )
        _warn_if_ephemeral_secret()
        import uvicorn

        from .web.app import create_app

        web_app = create_app(
            db, analytics, summarizer=summarizer, inference_engine=inference_engine
        )
        _mount_mcp_routes(web_app, db, analytics, retriever=retriever)

        uvicorn.run(web_app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="*")


@app.command()
def dashboard(
    host: str = typer.Option("0.0.0.0", help="Host to bind the web dashboard"),
    port: int = typer.Option(3000, help="Port for the dashboard"),
    data_dir: Path = typer.Option(Path("/data"), help="Directory for persistent storage"),
) -> None:
    """Start the JFYI web dashboard only."""
    import uvicorn

    db, analytics, _retriever = _get_db_and_analytics(data_dir)
    from .web.app import create_app

    web_app = create_app(db, analytics)
    _warn_if_ephemeral_secret()
    console.print(f"[cyan]Starting JFYI Dashboard v{__version__} on http://{host}:{port}[/cyan]")
    uvicorn.run(web_app, host=host, port=port)
