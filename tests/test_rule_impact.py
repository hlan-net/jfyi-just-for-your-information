"""Correction rate before and after a rule was created."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from jfyi.analytics import AnalyticsEngine
from jfyi.auth import create_session_cookie
from jfyi.database import Database
from jfyi.web.app import create_app

CREATED = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "test.db")
    d.create_user("dev@example.com")
    return d


def _rule(db, **kwargs) -> int:
    rule_id = db.add_rule(1, "Prefer small commits", **kwargs)
    with db._conn() as conn:
        conn.execute(
            "UPDATE profile_rules SET created_at = ? WHERE id = ?", (CREATED.isoformat(), rule_id)
        )
    return rule_id


def _outputs(db, day: int, total: int, corrected: int, user_id: int = 1) -> None:
    """Record ``total`` outputs ``day`` days from the rule's creation."""
    agent_id = db.get_or_create_agent(user_id, "claude")
    at = (CREATED + timedelta(days=day)).isoformat()
    for i in range(total):
        row_id = db.record_interaction(
            user_id, agent_id=agent_id, session_id="s", was_corrected=i < corrected
        )
        with db._conn() as conn:
            conn.execute("UPDATE interactions SET created_at = ? WHERE id = ?", (at, row_id))


def test_change_compares_equal_windows(db):
    rule_id = _rule(db)
    _outputs(db, -5, 20, 10)
    _outputs(db, 5, 20, 4)
    # Outside the 30-day windows, and another user: neither may count.
    _outputs(db, -40, 5, 5)
    _outputs(db, 40, 5, 5)
    _outputs(db, 5, 5, 5, user_id=db.create_user("other@example.com"))

    (impact,) = db.get_rule_impact(1)
    assert impact["rule_id"] == rule_id
    assert impact["before"] == {"interactions": 20, "correction_rate": 0.5}
    assert impact["after"] == {"interactions": 20, "correction_rate": 0.2}
    assert impact["change"] == pytest.approx(-0.3)


def test_no_change_reported_without_enough_data(db):
    _rule(db)
    _outputs(db, -30, 1, 0)
    _outputs(db, -5, 20, 10)
    _outputs(db, 5, 19, 0)
    (impact,) = db.get_rule_impact(1)
    assert impact["change"] is None
    assert impact["after"]["correction_rate"] == 0.0


def test_empty_sides_and_project_rules(db):
    _rule(db)
    _rule(db, scope="project", project_id="jfyi")
    (impact,) = db.get_rule_impact(1, min_interactions=0)
    assert impact["before"] == {"interactions": 0, "correction_rate": None}
    assert impact["change"] is None


def test_new_rule_is_compared_over_the_days_it_has_existed(db):
    """A day-old rule must not be compared with the month before it."""
    created = datetime.now(UTC) - timedelta(days=1)
    rule_id = _rule(db)
    with db._conn() as conn:
        conn.execute(
            "UPDATE profile_rules SET created_at = ? WHERE id = ?", (created.isoformat(), rule_id)
        )
    offset = (created - CREATED) / timedelta(days=1)
    _outputs(db, offset - 20, 30, 30)
    _outputs(db, offset - 0.5, 20, 5)
    _outputs(db, offset + 0.5, 20, 5)
    (impact,) = db.get_rule_impact(1)
    assert impact["window_days"] == 1.0
    assert impact["before"] == {"interactions": 20, "correction_rate": 0.25}
    assert impact["change"] == 0.0


@pytest.mark.parametrize(("corrected_after", "significant"), [(6, False), (1, True)])
def test_significance_separates_change_from_chance(db, corrected_after, significant):
    _rule(db)
    _outputs(db, -30, 1, 0)
    _outputs(db, -5, 20, 10)
    _outputs(db, 5, 20, corrected_after)
    assert db.get_rule_impact(1)[0]["significant"] is significant


def test_endpoint_is_per_user_and_clamps_days(db):
    rule_id = _rule(db)
    db.record_rule_injections(1, "ses-1", [rule_id])
    other = db.create_user("other@example.com", "Other")
    client = TestClient(create_app(db, AnalyticsEngine(db)))
    assert client.get("/api/developer/rule-impact").status_code == 401

    client.cookies.set("jfyi_session", create_session_cookie(1))
    body = client.get("/api/developer/rule-impact?days=9999").json()
    assert body["days"] == 365
    assert [(r["rule_id"], r["served_sessions"]) for r in body["rules"]] == [(rule_id, 1)]

    client.cookies.set("jfyi_session", create_session_cookie(other))
    assert client.get("/api/developer/rule-impact").json()["rules"] == []
