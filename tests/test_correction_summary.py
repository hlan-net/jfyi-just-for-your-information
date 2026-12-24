"""record_interaction keeps what was corrected, and inference learns only from that."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from jfyi.analytics import MAX_CORRECTION_SUMMARY, AnalyticsEngine
from jfyi.database import Database
from jfyi.inference import InferenceEngine
from jfyi.llm import LLMResponse
from jfyi.server import dispatch_tool

SUMMARY = "Split one large commit into three; wants small, focused commits"


@pytest.fixture
def ctx(tmp_path):
    db = Database(tmp_path / "test.db")
    db.create_user("dev@example.com")
    return db, AnalyticsEngine(db)


async def _record(ctx, **arguments):
    return await dispatch_tool("record_interaction", {"agent_name": "claude", **arguments}, *ctx)


async def test_summary_becomes_the_event_description(ctx):
    await _record(ctx, correction_summary=SUMMARY)
    (event,) = ctx[0].get_friction_events(1)
    assert event["description"] == SUMMARY
    # The summary alone marks the output as corrected.
    assert ctx[0].get_agent_stats(1)[0]["correction_rate_pct"] == 100.0


async def test_accepted_output_needs_neither_prompt_nor_response(ctx):
    await _record(ctx, was_corrected=False)
    (row,) = ctx[0].export_interactions(1)
    assert (row["prompt_hash"], row["response_hash"], row["was_corrected"]) == (None, None, 0)
    assert ctx[0].get_friction_events(1) == []


async def test_summary_is_redacted_before_it_is_cut(ctx):
    token = "ghp_" + "a1B2" * 9
    text = "x" * (MAX_CORRECTION_SUMMARY - 10) + " " + token
    await _record(ctx, correction_summary=text)
    description = ctx[0].get_friction_events(1)[0]["description"]
    assert len(description) <= MAX_CORRECTION_SUMMARY
    assert "ghp_" not in description


async def test_inference_clears_empty_events_and_uses_the_summary(ctx):
    for _ in range(25):
        await _record(ctx, was_corrected=True, correction_latency_s=3.0)
    await _record(ctx, correction_summary=SUMMARY)
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value=LLMResponse(json.dumps({"text": "I prefer small commits"}), 10)
    )
    await InferenceEngine(ctx[0], llm)._tick()

    assert llm.complete.await_count == 1
    assert SUMMARY in llm.complete.call_args.args[1]
    assert [n["text"] for n in ctx[0].get_notes(1)] == ["I prefer small commits"]
    assert ctx[0].get_uninferred_friction_events(1) == []
