"""Tests for Compiled View Memory — artifact storage, handles, and script execution."""

from __future__ import annotations

from pathlib import Path

import pytest

from jfyi.analytics import AnalyticsEngine
from jfyi.config import Settings
from jfyi.database import Database
from jfyi.server import dispatch_tool

# ── Fixtures ───────────────────────────────────────────────────────────────────


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "test.db")
    d.create_user("user@example.com")
    return d


@pytest.fixture
def analytics(db):
    return AnalyticsEngine(db)


def _use_settings(monkeypatch, **overrides) -> Settings:
    """Replace jfyi.config.settings with a fresh Settings built from ``overrides`` only."""
    monkeypatch.delenv("JFYI_ENABLE_LOCAL_SCRIPTS", raising=False)
    monkeypatch.delenv("JFYI_SINGLE_USER_MODE", raising=False)
    s = Settings(_env_file=None, **overrides)
    monkeypatch.setattr("jfyi.config.settings", s)
    return s


@pytest.fixture(autouse=True)
def _local_scripts_on(monkeypatch):
    # The execution tests below need the tool on; the switch tests override this.
    _use_settings(monkeypatch, enable_local_scripts=True)


# ── DB migration ───────────────────────────────────────────────────────────────


def test_migration_creates_artifacts_table(db):
    # If the table exists, this query won't fail.
    with db._conn() as conn:
        conn.execute("SELECT id FROM artifacts LIMIT 0")


def test_migration_version_is_current(db):
    with db._conn() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == Database.SCHEMA_VERSION == 17


# ── artifact_store ─────────────────────────────────────────────────────────────


def test_artifact_store_creates_file(db, tmp_path):
    artifact = db.artifact_store(1, "hello world", "log")
    assert Path(artifact["path"]).exists()
    assert Path(artifact["path"]).read_text() == "hello world"


def test_artifact_store_records_metadata(db):
    artifact = db.artifact_store(1, "data", "diff", session_id="sess1")
    assert artifact["type"] == "diff"
    assert artifact["session_id"] == "sess1"
    assert artifact["size_bytes"] == len(b"data")


def test_artifact_store_with_compiled_view(db):
    artifact = db.artifact_store(1, "raw content", "log", compiled_view="Short summary.")
    assert artifact["compiled_view"] == "Short summary."


# ── artifact_get / list / delete ───────────────────────────────────────────────


def test_artifact_get_returns_row(db):
    a = db.artifact_store(1, "content", "log")
    result = db.artifact_get(1, a["id"])
    assert result is not None
    assert result["id"] == a["id"]


def test_artifact_get_wrong_user_returns_none(db):
    db.create_user("other@example.com")
    a = db.artifact_store(1, "content", "log")
    assert db.artifact_get(2, a["id"]) is None


def test_artifact_list_all(db):
    db.artifact_store(1, "a", "log")
    db.artifact_store(1, "b", "diff")
    assert len(db.artifact_list(1)) == 2


def test_artifact_list_by_session(db):
    db.artifact_store(1, "a", "log", session_id="s1")
    db.artifact_store(1, "b", "log", session_id="s2")
    result = db.artifact_list(1, session_id="s1")
    assert len(result) == 1
    assert result[0]["session_id"] == "s1"


def test_artifact_delete_removes_file_and_row(db):
    a = db.artifact_store(1, "content", "log")
    path = Path(a["path"])
    assert path.exists()
    assert db.artifact_delete(1, a["id"]) is True
    assert not path.exists()
    assert db.artifact_get(1, a["id"]) is None


def test_artifact_delete_wrong_user(db):
    db.create_user("other@example.com")
    a = db.artifact_store(1, "content", "log")
    assert db.artifact_delete(2, a["id"]) is False
    assert Path(a["path"]).exists()


def test_artifact_set_compiled_view(db):
    a = db.artifact_store(1, "raw data", "profile")
    db.artifact_set_compiled_view(a["id"], "Computed summary.")
    result = db.artifact_get(1, a["id"])
    assert result["compiled_view"] == "Computed summary."
    assert result["compiled_view_at"] is not None


# ── MCP tool dispatch ──────────────────────────────────────────────────────────


async def test_store_artifact_tool_returns_handle(db, analytics):
    result = await dispatch_tool(
        "store_artifact",
        {"content": "big log content", "type": "log", "session_id": "s1"},
        db,
        analytics,
        user_id=1,
    )
    text = result[0].text
    assert "artifact:" in text
    assert "type:log" in text
    assert "size:" in text


async def test_store_artifact_tool_with_compiled_view(db, analytics):
    result = await dispatch_tool(
        "store_artifact",
        {"content": "log", "type": "log", "compiled_view": "Short summary."},
        db,
        analytics,
        user_id=1,
    )
    assert "Short summary." in result[0].text


async def test_run_local_script_reads_artifact(db, analytics):
    await dispatch_tool(
        "store_artifact",
        {"content": "line1\nline2\nline3", "type": "log"},
        db,
        analytics,
        user_id=1,
    )
    artifact_id = db.artifact_list(1)[0]["id"]

    result = await dispatch_tool(
        "run_local_script",
        {
            "artifact_id": artifact_id,
            "script": "with open(artifact_path) as f: print(f.read().strip())",
        },
        db,
        analytics,
        user_id=1,
    )
    assert "line1" in result[0].text
    assert "line2" in result[0].text


async def test_run_local_script_caps_output_at_50_lines(db, analytics):
    content = "\n".join(str(i) for i in range(100))
    await dispatch_tool(
        "store_artifact", {"content": content, "type": "log"}, db, analytics, user_id=1
    )
    artifact_id = db.artifact_list(1)[0]["id"]

    result = await dispatch_tool(
        "run_local_script",
        {
            "artifact_id": artifact_id,
            "script": "with open(artifact_path) as f:\n    for line in f: print(line, end='')",
        },
        db,
        analytics,
        user_id=1,
    )
    output_lines = result[0].text.splitlines()
    assert any("truncated" in line for line in output_lines)
    assert len(output_lines) <= 52  # 50 lines + truncation notice


async def test_run_local_script_unknown_artifact(db, analytics):
    result = await dispatch_tool(
        "run_local_script",
        {"artifact_id": "nonexistent", "script": "print('hi')"},
        db,
        analytics,
        user_id=1,
    )
    assert "not found" in result[0].text.lower()


# ── run_local_script switch (JFYI_ENABLE_LOCAL_SCRIPTS) ────────────────────────


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"single_user_mode": True}, True),  # default in single-user mode: on
        ({"single_user_mode": False}, False),  # default in multi-user mode: off
        ({"single_user_mode": False, "enable_local_scripts": True}, True),  # explicit opt-in
        ({"single_user_mode": True, "enable_local_scripts": False}, False),  # explicit opt-out
    ],
)
def test_local_scripts_enabled_resolution(monkeypatch, overrides, expected):
    assert _use_settings(monkeypatch, **overrides).local_scripts_enabled is expected


def test_local_scripts_switch_read_from_env(monkeypatch):
    monkeypatch.setenv("JFYI_SINGLE_USER_MODE", "false")
    monkeypatch.setenv("JFYI_ENABLE_LOCAL_SCRIPTS", "true")
    assert Settings(_env_file=None).local_scripts_enabled is True
    monkeypatch.setenv("JFYI_SINGLE_USER_MODE", "true")
    monkeypatch.setenv("JFYI_ENABLE_LOCAL_SCRIPTS", "false")
    assert Settings(_env_file=None).local_scripts_enabled is False
    monkeypatch.delenv("JFYI_ENABLE_LOCAL_SCRIPTS")
    assert Settings(_env_file=None).enable_local_scripts is None


async def _run_script(db, analytics, via_router: bool = False):
    await dispatch_tool("store_artifact", {"content": "x", "type": "log"}, db, analytics, user_id=1)
    args = {"artifact_id": db.artifact_list(1)[0]["id"], "script": "print('ran')"}
    if via_router:
        return await dispatch_tool(
            "discover_tools",
            {"tool_name": "run_local_script", "arguments": args},
            db,
            analytics,
            user_id=1,
        )
    return await dispatch_tool("run_local_script", args, db, analytics, user_id=1)


def _listed_tools(text: str) -> set[str]:
    # Entries look like "  <name>[ [always-on]] — <description>"; descriptions of
    # other tools (store_artifact) may mention run_local_script by name.
    return {ln.split()[0] for ln in text.splitlines() if ln.startswith("  ")}


async def _listing(db, analytics) -> set[str]:
    result = await dispatch_tool("discover_tools", {}, db, analytics, user_id=1)
    return _listed_tools(result[0].text)


async def _schema(db, analytics) -> str:
    result = await dispatch_tool(
        "discover_tools", {"tool_name": "run_local_script"}, db, analytics, user_id=1
    )
    return result[0].text


@pytest.mark.parametrize(
    "overrides",
    [
        {"single_user_mode": False},
        {"single_user_mode": True, "enable_local_scripts": False},
    ],
)
@pytest.mark.parametrize("via_router", [False, True])
async def test_run_local_script_off_refuses_and_hides(
    db, analytics, monkeypatch, overrides, via_router
):
    _use_settings(monkeypatch, **overrides)
    result = await _run_script(db, analytics, via_router=via_router)
    assert "disabled" in result[0].text
    assert "ran" not in result[0].text
    assert "run_local_script" not in await _listing(db, analytics)
    schema = await _schema(db, analytics)
    assert schema.startswith("Unknown tool 'run_local_script'")
    assert "run_local_script" not in schema.split("Available:")[1]
    assert "store_artifact" in await _listing(db, analytics)


@pytest.mark.parametrize(
    "overrides",
    [
        {"single_user_mode": True},
        {"single_user_mode": False, "enable_local_scripts": True},
    ],
)
async def test_run_local_script_on_runs_and_is_listed(db, analytics, monkeypatch, overrides):
    _use_settings(monkeypatch, **overrides)
    result = await _run_script(db, analytics)
    assert result[0].text.strip() == "ran"
    assert "run_local_script" in await _listing(db, analytics)
    assert (await _schema(db, analytics)).startswith("Tool: run_local_script")


async def test_run_local_script_off_hidden_from_semantic_listing(db, analytics, monkeypatch):
    class _Retriever:
        def retrieve(self, query):
            return ["run_local_script", "store_artifact"]

    _use_settings(monkeypatch, single_user_mode=False)
    result = await dispatch_tool(
        "discover_tools", {"query": "filter a log"}, db, analytics, retriever=_Retriever()
    )
    assert _listed_tools(result[0].text) >= {"store_artifact"}
    assert "run_local_script" not in _listed_tools(result[0].text)


async def test_run_local_script_does_not_import_from_tmp(db, analytics):
    await dispatch_tool("store_artifact", {"content": "x", "type": "log"}, db, analytics, user_id=1)
    artifact_id = db.artifact_list(1)[0]["id"]
    result = await dispatch_tool(
        "run_local_script",
        {"artifact_id": artifact_id, "script": "import sys; print('/tmp' in sys.path)"},
        db,
        analytics,
        user_id=1,
    )
    assert result[0].text.strip() == "False"


async def test_run_local_script_tolerates_non_utf8_output(db, analytics):
    await dispatch_tool("store_artifact", {"content": "x", "type": "log"}, db, analytics, user_id=1)
    artifact_id = db.artifact_list(1)[0]["id"]
    result = await dispatch_tool(
        "run_local_script",
        {
            "artifact_id": artifact_id,
            "script": "import sys; sys.stdout.buffer.write(b'ok \\xff\\n')",
        },
        db,
        analytics,
        user_id=1,
    )
    assert result[0].text.startswith("ok")


async def test_run_local_script_timeout(db, analytics):
    await dispatch_tool("store_artifact", {"content": "x", "type": "log"}, db, analytics, user_id=1)
    artifact_id = db.artifact_list(1)[0]["id"]

    result = await dispatch_tool(
        "run_local_script",
        {"artifact_id": artifact_id, "script": "import time; time.sleep(30)"},
        db,
        analytics,
        user_id=1,
    )
    assert "timed out" in result[0].text.lower()


def test_delete_user_removes_artifact_files(db):
    """Artifact rows cascade with the user; the content on disk must go too."""
    other = db.create_user("other@example.com")
    mine = db.artifact_store(user_id=other, content="secret log", artifact_type="log")
    kept = db.artifact_store(user_id=1, content="keep me", artifact_type="log")
    assert Path(mine["path"]).exists()

    assert db.delete_user(other)

    assert not Path(mine["path"]).exists()
    assert Path(kept["path"]).exists()
    assert db.artifact_get(1, kept["id"]) is not None
