"""Rule delivery: project matching, delivery records and budget omissions."""

from __future__ import annotations

import sqlite3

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
        ("ssh://git@git.corp.com:2222/acme/jfyi.git", "https://git.corp.com/acme/jfyi", True),
        ("https://www.github.com/acme/jfyi", "github.com/acme/jfyi", True),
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
    assert body == {
        "budget": 8,
        "omitted": [
            {"project_id": None, "rule_ids": [dropped]},
            # The project rule ranks first there and costs the session both global rules.
            {"project_id": "jfyi", "rule_ids": [kept, dropped]},
        ],
    }
    assert project not in {i for o in body["omitted"] for i in o["rule_ids"]}

    result = await dispatch_tool("get_developer_profile", {"project_context": ""}, *ctx)
    assert "one two three four" in result[0].text
    assert "five six" not in result[0].text


def test_repositories_sharing_a_name_do_not_share_rules(client, ctx):
    db, _ = ctx
    for owner in ("a", "b"):
        db.add_rule(
            1, f"rule of {owner}", scope="project", project_id=f"https://github.com/{owner}/api"
        )
    db.add_rule(1, "bare rule", scope="project", project_id="api")

    unknown = client.get("/api/export/agents-md?project_context=api").text
    assert "bare rule" in unknown
    assert "rule of" not in unknown

    known = client.get(
        "/api/export/agents-md",
        params={"project_context": "api", "project_remote": "git@github.com:a/api.git"},
    ).text
    assert "bare rule" in known
    assert "rule of a" in known
    assert "rule of b" not in known


def test_rules_are_delivered_when_recording_fails(client, ctx, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    ctx[0].add_rule(1, "global rule")
    monkeypatch.setattr(ctx[0], "record_constitution_snapshot", locked)
    response = client.get("/api/export/agents-md?session_id=ses-1")
    assert response.status_code == 200
    assert "global rule" in response.text


def test_unusable_session_id_is_not_recorded(client, ctx):
    ctx[0].add_rule(1, "global rule")
    for bad in ("x" * 129, "a b"):
        assert client.get("/api/export/agents-md", params={"session_id": bad}).status_code == 200
        assert _served(ctx[0], bad) == set()


def test_decay_spares_rules_other_projects_cannot_receive(client, ctx):
    db, _ = ctx
    db.add_rule(1, "global rule")
    db.add_rule(1, "of project a", scope="project", project_id="a")
    db.add_rule(1, "agent rule", scope="agent")
    for i in range(5):
        client.get(f"/api/export/agents-md?project_context=b&session_id=s{i}")
    assert db.run_rule_decay(1, window=5) == []
