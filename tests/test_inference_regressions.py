"""Regression tests for the inference engine's bookkeeping of processed events."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from jfyi.analytics import AnalyticsEngine
from jfyi.database import Database
from jfyi.inference import InferenceEngine
from jfyi.llm import LLMResponse


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "test.db")
    d.create_user("test@example.com")
    AnalyticsEngine(d).record_interaction(
        user_id=1,
        agent_name="agent",
        session_id="s1",
        prompt="p",
        response="r",
        was_corrected=True,
        correction_latency_s=3.0,
        correction_summary="Split the change into smaller commits",
    )
    return d


def _engine(db, text: str) -> InferenceEngine:
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=LLMResponse(text=text, tokens=10))
    return InferenceEngine(db, llm)


async def test_deleting_an_inferred_note_does_not_requeue_its_event(db):
    engine = _engine(db, '{"text": "I prefer small diffs", "category": "style"}')
    await engine._tick()
    notes = db.get_notes(1)
    assert len(notes) == 1

    # The developer rejects the inference. The event must stay processed —
    # otherwise the next tick infers the very same note again.
    assert db.delete_note(1, notes[0]["id"])
    assert db.get_uninferred_friction_events(1) == []
    await engine._tick()
    assert db.get_notes(1) == []


@pytest.mark.parametrize(
    "reply",
    ["not json at all", "[1, 2, 3]", '{"text": ""}', '{"text": ["a", "list"]}'],
)
async def test_unusable_llm_output_is_not_retried_forever(db, reply):
    engine = _engine(db, reply)
    await engine._tick()
    assert db.get_notes(1) == []
    # The event is consumed: retrying an event the model cannot turn into a
    # note would burn the daily token budget and starve newer events.
    assert db.get_uninferred_friction_events(1) == []
    await engine._tick()
    assert engine._llm.complete.await_count == 1


def _make_v16_db(tmp_path):
    """Build a database whose inference_log has the v16 shape and one processed event."""
    import sqlite3

    db_path = tmp_path / "v16.db"
    d = Database(db_path)
    d.create_user("test@example.com")
    AnalyticsEngine(d).record_interaction(
        user_id=1, agent_name="agent", session_id="s1", prompt="p", response="r", was_corrected=True
    )
    note_id = d.add_note(1, "inferred", "style", 0.3, "inferred")

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        DROP TABLE inference_log;
        CREATE TABLE inference_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            friction_event_id INTEGER NOT NULL
                REFERENCES friction_events(id) ON DELETE CASCADE,
            note_id INTEGER NOT NULL
                REFERENCES profile_notes(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            UNIQUE(friction_event_id)
        );
        CREATE INDEX idx_inference_log_user ON inference_log(user_id);
        PRAGMA user_version = 16;
    """)
    conn.execute(
        "INSERT INTO inference_log (user_id, friction_event_id, note_id, created_at)"
        " VALUES (1, 1, ?, '2026-01-01T00:00:00+00:00')",
        (note_id,),
    )
    conn.commit()
    conn.close()
    return db_path, note_id


def _schema_state(db_path):
    """Return (user_version, note_id NOT NULL flag, table names, inference_log rows)."""
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        notnull = next(
            r[3] for r in conn.execute("PRAGMA table_info(inference_log)") if r[1] == "note_id"
        )
        rows = conn.execute("SELECT friction_event_id, note_id FROM inference_log").fetchall()
    finally:
        conn.close()
    return version, notnull, tables, rows


def test_migration_v16_to_v17_preserves_inference_log(tmp_path):
    """The v17 rebuild keeps existing rows and makes note_id nullable / SET NULL."""
    db_path, note_id = _make_v16_db(tmp_path)

    d2 = Database(db_path)
    with d2._conn() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == Database.SCHEMA_VERSION
        rows = conn.execute("SELECT friction_event_id, note_id FROM inference_log").fetchall()
    assert [tuple(r) for r in rows] == [(1, note_id)]

    assert d2.delete_note(1, note_id)
    with d2._conn() as conn:
        rows = conn.execute("SELECT friction_event_id, note_id FROM inference_log").fetchall()
    assert [tuple(r) for r in rows] == [(1, None)]
    assert d2.get_uninferred_friction_events(1) == []


class _Interrupted(Exception):
    pass


class _InterruptingConn:
    """Wrap a connection and fail at the ``fail_at``-th step after the migration's BEGIN.

    Steps are the rebuild statements, then the user_version bump, then the commit.
    """

    def __init__(self, conn, fail_at):
        self._conn = conn
        self._fail_at = fail_at
        self._step = None

    def _tick(self):
        if self._step is None:
            return
        if self._step == self._fail_at:
            raise _Interrupted
        self._step += 1

    def execute(self, sql, *args):
        self._tick()
        cur = self._conn.execute(sql, *args)
        if sql.startswith("BEGIN"):
            self._step = 0
        return cur

    def commit(self):
        self._tick()
        return self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("fail_at", range(len(Database._V17_REBUILD) + 2))
def test_migration_v16_to_v17_interrupted_at_any_step_rolls_back(tmp_path, fail_at):
    """An interruption anywhere in the rebuild leaves the full v16 schema; a rerun completes."""
    import sqlite3

    db_path, note_id = _make_v16_db(tmp_path)
    d = Database.__new__(Database)
    d.db_path = db_path

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with pytest.raises(_Interrupted):
            d._migrate_17_onwards(_InterruptingConn(conn, fail_at), 16)
    finally:
        conn.close()

    version, notnull, tables, rows = _schema_state(db_path)
    assert version == 16
    assert notnull == 1
    assert "inference_log_v17" not in tables
    assert rows == [(1, note_id)]

    Database(db_path)
    version, notnull, tables, rows = _schema_state(db_path)
    assert version == Database.SCHEMA_VERSION
    assert notnull == 0
    assert "inference_log_v17" not in tables
    assert rows == [(1, note_id)]


def test_migration_v16_to_v17_survives_process_kill_after_drop(tmp_path):
    """A process killed right after the old table is dropped loses nothing on restart."""
    import os
    import subprocess
    import sys
    import textwrap

    db_path, note_id = _make_v16_db(tmp_path)
    script = textwrap.dedent(f"""
        import os, sqlite3
        from jfyi.database import Database

        class KillAfterDrop:
            def __init__(self, conn):
                self._conn = conn
            def execute(self, sql, *args):
                cur = self._conn.execute(sql, *args)
                if sql.strip().startswith("DROP TABLE inference_log"):
                    os._exit(3)
                return cur
            def __getattr__(self, name):
                return getattr(self._conn, name)

        d = Database.__new__(Database)
        d.db_path = {str(db_path)!r}
        conn = sqlite3.connect(d.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        d._migrate_17_onwards(KillAfterDrop(conn), 16)
    """)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    proc = subprocess.run([sys.executable, "-c", script], env=env, timeout=60)
    assert proc.returncode == 3

    version, notnull, tables, rows = _schema_state(db_path)
    assert version == 16
    assert notnull == 1
    assert "inference_log_v17" not in tables
    assert rows == [(1, note_id)]

    Database(db_path)
    version, notnull, _, rows = _schema_state(db_path)
    assert version == Database.SCHEMA_VERSION
    assert notnull == 0
    assert rows == [(1, note_id)]
