"""Correction rate before and after a rule was created."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from jfyi.database import Database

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
