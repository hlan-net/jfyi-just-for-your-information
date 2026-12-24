"""Rule delivery: project matching, delivery records and budget omissions."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from jfyi.analytics import AnalyticsEngine
from jfyi.auth import create_session_cookie
from jfyi.config import settings
from jfyi.database import Database, same_project
from jfyi.server import dispatch_tool
from jfyi.web.app import create_app


@pytest.fixture
def ctx(tmp_path):
    db = Database(tmp_path / "test.db")
    db.create_user("dev@example.com")
    return db, AnalyticsEngine(db)


@pytest.fixture
def client(ctx):
    c = TestClient(create_app(*ctx))
    c.cookies.set("jfyi_session", create_session_cookie(1))
    return c


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("jfyi", "https://github.com/acme/jfyi.git", True),
        ("JFYI/", "git@github.com:acme/jfyi.git", True),
        ("acme/jfyi", "ssh://git@github.com/acme/jfyi", True),
        ("https://github.com/acme/jfyi", "git@github.com:acme/jfyi.git", True),
        ("https://github.com/acme/jfyi", "https://github.com/other/jfyi", False),
        ("fyi", "https://github.com/acme/jfyi", False),
        ("", "jfyi", False),
        ("", "", False),
    ],
)
def test_same_project(a, b, expected):
    assert same_project(a, b) is expected
    assert same_project(b, a) is expected


def _served(db, session_id):
    with db._conn() as conn:
        rows = conn.execute(
            "SELECT rule_id FROM rule_injections WHERE user_id = 1 AND session_id = ?",
            (session_id,),
        ).fetchall()
    return {r["rule_id"] for r in rows}


def test_plugin_receives_rule_scoped_by_remote_url(client, ctx):
    ctx[0].add_rule(1, "url rule", scope="project", project_id="https://github.com/acme/jfyi.git")
    assert "url rule" in client.get("/api/export/agents-md?project_context=jfyi").text
    assert "url rule" not in client.get("/api/export/agents-md?project_context=other").text


def test_export_records_delivery_only_for_a_session(client, ctx):
    db, _ = ctx
    rule_id = db.add_rule(1, "global rule")
    db.add_rule(1, "elsewhere", scope="project", project_id="other")

    for query in ("", "?session_id="):
        client.get(f"/api/export/agents-md{query}")
    assert client.get("/api/developer/constitution-budget").json()["rule_count"] == 0

    client.get("/api/export/agents-md?project_context=jfyi&session_id=ses-1")
    assert _served(db, "ses-1") == {rule_id}
    assert client.get("/api/developer/constitution-budget").json()["rule_count"] == 1


async def test_dashboard_names_the_rules_agents_do_not_get(client, ctx, monkeypatch):
    db, _ = ctx
    monkeypatch.setattr(settings, "constitution_token_budget", 8)
    kept = db.add_rule(1, "one two three four", confidence=0.9)
    dropped = db.add_rule(1, "five six seven eight", confidence=0.4)
    project = db.add_rule(1, "nine ten", scope="project", project_id="jfyi", confidence=0.1)

    body = client.get("/api/profile/rules/delivery").json()
    assert body == {"budget": 8, "omitted_rule_ids": [dropped]}
    assert {kept, project}.isdisjoint(body["omitted_rule_ids"])

    result = await dispatch_tool("get_developer_profile", {"project_context": ""}, *ctx)
    assert "one two three four" in result[0].text
    assert "five six" not in result[0].text
