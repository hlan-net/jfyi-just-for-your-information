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


def test_migration_v16_to_v17_preserves_inference_log(tmp_path):
    """The v17 rebuild keeps existing rows and makes note_id nullable / SET NULL."""
    import sqlite3

    db_path = tmp_path / "v16.db"
    d = Database(db_path)
    d.create_user("test@example.com")
    AnalyticsEngine(d).record_interaction(
        user_id=1, agent_name="agent", session_id="s1", prompt="p", response="r", was_corrected=True
    )
    note_id = d.add_note(1, "inferred", "style", 0.3, "inferred")

    # Recreate the v16 shape of the table, with one processed event in it.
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
        PRAGMA user_version = 16;
    """)
    conn.execute(
        "INSERT INTO inference_log (user_id, friction_event_id, note_id, created_at)"
        " VALUES (1, 1, ?, '2026-01-01T00:00:00+00:00')",
        (note_id,),
    )
    conn.commit()
    conn.close()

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
