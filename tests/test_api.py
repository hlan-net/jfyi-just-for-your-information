"""Tests for the JFYI web dashboard API."""

import json

import pytest
from fastapi.testclient import TestClient

from jfyi.analytics import AnalyticsEngine
from jfyi.auth import create_session_cookie
from jfyi.database import Database
from jfyi.web.app import create_app


@pytest.fixture
def client(tmp_path):
    db = Database(tmp_path / "test.db")
    db.create_user("test@example.com")
    analytics = AnalyticsEngine(db)
    app = create_app(db, analytics)
    client = TestClient(app)

    # Inject session cookie for user_id = 1
    session_cookie = create_session_cookie(1)
    client.cookies.set("jfyi_session", session_cookie)

    return client


def test_get_notes_empty(client):
    resp = client.get("/api/profile/notes")
    assert resp.status_code == 200
    assert resp.json() == []


def test_create_note(client):
    resp = client.post(
        "/api/profile/notes",
        json={"text": "Prefers early returns", "category": "style", "confidence": 0.9},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["text"] == "Prefers early returns"
    assert "id" in data


def test_delete_note(client):
    create = client.post("/api/profile/notes", json={"text": "temp note", "category": "general"})
    note_id = create.json()["id"]
    resp = client.delete(f"/api/profile/notes/{note_id}")
    assert resp.status_code == 204
    assert client.get("/api/profile/notes").json() == []


def test_update_note(client):
    create = client.post("/api/profile/notes", json={"text": "Old", "category": "general"})
    note_id = create.json()["id"]
    resp = client.put(
        f"/api/profile/notes/{note_id}",
        json={"text": "New", "category": "style", "confidence": 0.8},
    )
    assert resp.status_code == 200
    assert resp.json()["text"] == "New"


# ── Curated rules ─────────────────────────────────────────────────────────────


def test_get_rules_empty(client):
    resp = client.get("/api/profile/rules")
    assert resp.status_code == 200
    assert resp.json() == []


def test_create_rule_with_source_notes(client):
    n1 = client.post("/api/profile/notes", json={"text": "obs 1", "category": "style"}).json()["id"]
    n2 = client.post("/api/profile/notes", json={"text": "obs 2", "category": "style"}).json()["id"]
    resp = client.post(
        "/api/profile/rules",
        json={
            "text": "Prefer composition over inheritance",
            "category": "architecture",
            "source_note_ids": [n1, n2],
        },
    )
    assert resp.status_code == 201
    rule = resp.json()
    assert rule["text"] == "Prefer composition over inheritance"
    rules = client.get("/api/profile/rules").json()
    assert sorted(rules[0]["source_note_ids"]) == sorted([n1, n2])


def test_update_rule(client):
    create = client.post(
        "/api/profile/rules", json={"text": "Old", "category": "general", "source_note_ids": []}
    )
    rule_id = create.json()["id"]
    resp = client.put(f"/api/profile/rules/{rule_id}", json={"text": "New", "category": "style"})
    assert resp.status_code == 200
    assert resp.json()["text"] == "New"


def test_delete_rule(client):
    create = client.post(
        "/api/profile/rules",
        json={"text": "temp", "category": "general", "source_note_ids": []},
    )
    rule_id = create.json()["id"]
    resp = client.delete(f"/api/profile/rules/{rule_id}")
    assert resp.status_code == 204
    assert client.get("/api/profile/rules").json() == []


def test_get_agent_analytics_empty(client):
    resp = client.get("/api/analytics/agents")
    assert resp.status_code == 200
    assert resp.json() == []


def test_record_interaction_api(client):
    resp = client.post(
        "/api/interactions",
        json={
            "agent_name": "test-agent",
            "prompt": "Hello",
            "response": "Hi there",
            "was_corrected": False,
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["agent_name"] == "test-agent"
    assert "friction_score" in data


def test_get_agent_analytics_after_interaction(client):
    client.post(
        "/api/interactions",
        json={"agent_name": "agent-a", "prompt": "p", "response": "r", "was_corrected": False},
    )
    resp = client.get("/api/analytics/agents")
    assert resp.status_code == 200
    agents = resp.json()
    assert len(agents) == 1
    assert agents[0]["name"] == "agent-a"
    assert agents[0]["alignment_score"] == pytest.approx(100.0)


def test_get_friction_events(client):
    client.post(
        "/api/interactions",
        json={
            "agent_name": "agent-b",
            "prompt": "p",
            "response": "r",
            "was_corrected": True,
            "correction_latency_s": 15.0,
        },
    )
    resp = client.get("/api/analytics/friction-events")
    assert resp.status_code == 200
    events = resp.json()
    assert len(events) == 1
    assert events[0]["event_type"] == "correction"


# ── Agent Provenance ───────────────────────────────────────────────────────────


def test_create_note_with_agent_name(client):
    resp = client.post(
        "/api/profile/notes",
        json={
            "text": "Prefer composition",
            "category": "architecture",
            "agent_name": "claude-sonnet-4-6",
        },
    )
    assert resp.status_code == 201
    notes = client.get("/api/profile/notes").json()
    assert notes[0]["agent_name"] == "claude-sonnet-4-6"


def test_create_note_without_agent_name(client):
    resp = client.post("/api/profile/notes", json={"text": "No agent"})
    assert resp.status_code == 201
    notes = client.get("/api/profile/notes").json()
    assert notes[0]["agent_name"] is None


# ── Admin About endpoint ──────────────────────────────────────────────────────


def test_admin_about_returns_metadata(client):
    resp = client.get("/api/admin/about")
    assert resp.status_code == 200
    data = resp.json()
    for key in (
        "jfyi_version",
        "chromadb_version",
        "image_digest",
        "deploy_time",
        "session_ttl_seconds",
        "vector_db_enabled",
        "summarizer_enabled",
    ):
        assert key in data
    assert isinstance(data["session_ttl_seconds"], int)


def test_admin_about_requires_admin(tmp_path, monkeypatch):
    monkeypatch.setattr("jfyi.web.app.settings.single_user_mode", False)
    db = Database(tmp_path / "test.db")
    db.create_user("admin@example.com")  # first user → admin
    db.create_user("plain@example.com")  # second user → non-admin
    analytics = AnalyticsEngine(db)
    app = create_app(db, analytics)
    c = TestClient(app)
    c.cookies.set("jfyi_session", create_session_cookie(2))
    resp = c.get("/api/admin/about")
    assert resp.status_code == 403


def test_admin_about_reports_env_overrides(client, monkeypatch):
    monkeypatch.setenv("JFYI_IMAGE_DIGEST", "sha256:deadbeef")
    monkeypatch.setenv("JFYI_DEPLOY_TIME", "2025-01-15T12:00:00Z")
    resp = client.get("/api/admin/about")
    assert resp.status_code == 200
    data = resp.json()
    assert data["image_digest"] == "sha256:deadbeef"
    assert data["deploy_time"] == "2025-01-15T12:00:00Z"


# ── Configurable session TTL ──────────────────────────────────────────────────


def test_session_ttl_setting_default():
    from jfyi.config import settings as live_settings

    assert live_settings.session_ttl_seconds >= 60


def test_session_cookie_expires_server_side(monkeypatch):
    import time

    from jfyi.auth import create_session_cookie, verify_session_cookie

    cookie = create_session_cookie(7)
    assert verify_session_cookie(cookie) == {"user_id": 7}

    # The same cookie value, presented after the TTL has passed, is refused.
    issued = time.time()
    monkeypatch.setattr(time, "time", lambda: issued + 86400 * 2)
    assert verify_session_cookie(cookie) is None


def test_untimestamped_legacy_session_cookie_is_rejected():
    from itsdangerous import URLSafeSerializer

    from jfyi.auth import verify_session_cookie
    from jfyi.config import settings as live_settings

    legacy = URLSafeSerializer(live_settings.jwt_secret.get_secret_value()).dumps({"user_id": 7})
    assert verify_session_cookie(legacy) is None


# ── Synthesize apply (note → curated rules) ───────────────────────────────────


def test_synthesize_apply_creates_curated_rules(client):
    n1 = client.post(
        "/api/profile/notes", json={"text": "uses dict comprehensions", "category": "style"}
    ).json()["id"]
    n2 = client.post(
        "/api/profile/notes", json={"text": "prefers list comp over loops", "category": "style"}
    ).json()["id"]

    resp = client.post(
        "/api/profile/notes/synthesize/apply",
        json={
            "synthesized": [
                {
                    "text": "Prefer comprehensions over loops",
                    "category": "style",
                    "confidence": 0.95,
                }
            ],
            "source_note_ids": [n1, n2],
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["added"] == 1
    assert body["source_count"] == 2

    rules = client.get("/api/profile/rules").json()
    assert len(rules) == 1
    assert rules[0]["text"] == "Prefer comprehensions over loops"
    assert sorted(rules[0]["source_note_ids"]) == sorted([n1, n2])

    # Notes are evidence — they remain after synthesis.
    notes = client.get("/api/profile/notes").json()
    assert len(notes) == 2


def test_synthesize_apply_per_rule_provenance(client):
    n1 = client.post(
        "/api/profile/notes", json={"text": "uses dict comprehensions", "category": "style"}
    ).json()["id"]
    n2 = client.post(
        "/api/profile/notes", json={"text": "prefers asyncio over threads", "category": "workflow"}
    ).json()["id"]

    resp = client.post(
        "/api/profile/notes/synthesize/apply",
        json={
            "synthesized": [
                {
                    "text": "Prefer comprehensions",
                    "category": "style",
                    "confidence": 0.95,
                    "source_note_ids": [n1],
                },
                {
                    "text": "Use asyncio",
                    "category": "workflow",
                    "confidence": 0.9,
                    "source_note_ids": [n2],
                },
            ],
            "source_note_ids": [n1, n2],
        },
    )
    assert resp.status_code == 201
    assert resp.json()["added"] == 2

    rules = {r["text"]: r for r in client.get("/api/profile/rules").json()}
    assert rules["Prefer comprehensions"]["source_note_ids"] == [n1]
    assert rules["Use asyncio"]["source_note_ids"] == [n2]


def test_synthesize_apply_fallback_to_batch_when_no_per_rule_ids(client):
    n1 = client.post("/api/profile/notes", json={"text": "note one", "category": "style"}).json()[
        "id"
    ]
    n2 = client.post("/api/profile/notes", json={"text": "note two", "category": "style"}).json()[
        "id"
    ]

    resp = client.post(
        "/api/profile/notes/synthesize/apply",
        json={
            "synthesized": [
                {"text": "Combined rule", "category": "style", "confidence": 0.9},
            ],
            "source_note_ids": [n1, n2],
        },
    )
    assert resp.status_code == 201
    rules = client.get("/api/profile/rules").json()
    assert sorted(rules[0]["source_note_ids"]) == sorted([n1, n2])


def test_synthesize_apply_model_id_outside_batch_is_rejected(client):
    n1 = client.post("/api/profile/notes", json={"text": "note one", "category": "style"}).json()[
        "id"
    ]
    n2 = client.post("/api/profile/notes", json={"text": "note two", "category": "style"}).json()[
        "id"
    ]
    rogue_id = 99999

    resp = client.post(
        "/api/profile/notes/synthesize/apply",
        json={
            "synthesized": [
                {
                    "text": "Rule citing rogue note",
                    "category": "style",
                    "confidence": 0.9,
                    "source_note_ids": [n1, rogue_id],
                },
            ],
            "source_note_ids": [n1, n2],
        },
    )
    assert resp.status_code == 201
    rules = client.get("/api/profile/rules").json()
    assert rogue_id not in rules[0]["source_note_ids"]
    assert n1 in rules[0]["source_note_ids"]


# ── Synthesis config API ──────────────────────────────────────────────────────


def test_get_synthesis_config_not_configured(client):
    resp = client.get("/api/profile/synthesis-config")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False}


def test_save_synthesis_config_roundtrip(client):
    resp = client.put(
        "/api/profile/synthesis-config",
        json={
            "provider": "anthropic",
            "model": "claude-haiku-4-5-20251001",
            "api_key": "sk-ant-test",
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "saved"}

    cfg = client.get("/api/profile/synthesis-config").json()
    assert cfg["configured"] is True
    assert cfg["provider"] == "anthropic"
    assert cfg["model"] == "claude-haiku-4-5-20251001"
    assert cfg["has_key"] is True


def test_save_synthesis_config_allows_keeping_key_for_same_provider(client):
    # Save initial config
    client.put(
        "/api/profile/synthesis-config",
        json={
            "provider": "anthropic",
            "model": "claude-haiku-4-5-20251001",
            "api_key": "sk-ant-test",
        },
    )
    # Update model without supplying key — same provider, should succeed
    resp = client.put(
        "/api/profile/synthesis-config",
        json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
    )
    assert resp.status_code == 200
    cfg = client.get("/api/profile/synthesis-config").json()
    assert cfg["model"] == "claude-sonnet-4-5"
    assert cfg["has_key"] is True


def test_save_synthesis_config_requires_new_key_when_provider_changes(client):
    # Save initial Anthropic config
    client.put(
        "/api/profile/synthesis-config",
        json={
            "provider": "anthropic",
            "model": "claude-haiku-4-5-20251001",
            "api_key": "sk-ant-test",
        },
    )
    # Switch to openai WITHOUT providing a new key — must be rejected
    resp = client.put(
        "/api/profile/synthesis-config",
        json={"provider": "openai", "model": "llama3", "base_url": "http://localhost:11434/v1"},
    )
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "provider" in detail.lower() or "key" in detail.lower()


def test_save_synthesis_config_accepts_provider_change_with_new_key(client):
    # Save initial Anthropic config
    client.put(
        "/api/profile/synthesis-config",
        json={
            "provider": "anthropic",
            "model": "claude-haiku-4-5-20251001",
            "api_key": "sk-ant-test",
        },
    )
    # Switch to openai WITH a new key — must succeed
    resp = client.put(
        "/api/profile/synthesis-config",
        json={
            "provider": "openai",
            "model": "llama3",
            "api_key": "ollama",
            "base_url": "http://localhost:11434/v1",
        },
    )
    assert resp.status_code == 200
    cfg = client.get("/api/profile/synthesis-config").json()
    assert cfg["provider"] == "openai"
    assert cfg["model"] == "llama3"


def test_save_synthesis_config_rejects_unknown_provider(client):
    resp = client.put(
        "/api/profile/synthesis-config",
        json={"provider": "unknown", "model": "some-model", "api_key": "key"},
    )
    assert resp.status_code == 400


# ── Cold-start interview ───────────────────────────────────────────────────────


def test_get_interview_returns_questions(client):
    resp = client.get("/api/profile/interview")
    assert resp.status_code == 200
    questions = resp.json()
    assert len(questions) >= 3
    for q in questions:
        assert "id" in q
        assert "category" in q
        assert "question" in q
        assert "placeholder" in q


def test_interview_questions_cover_expected_categories(client):
    resp = client.get("/api/profile/interview")
    categories = {q["category"] for q in resp.json()}
    assert "style" in categories
    assert "testing" in categories
    assert "architecture" in categories


def test_interview_requires_auth(tmp_path, monkeypatch):
    monkeypatch.setattr("jfyi.web.app.settings.single_user_mode", False)
    db = Database(tmp_path / "test.db")
    db.create_user("test@example.com")
    analytics = AnalyticsEngine(db)
    app = create_app(db, analytics)
    c = TestClient(app)
    resp = c.get("/api/profile/interview")
    assert resp.status_code == 401


# ── Server-managed synthesis provider (AISA / in-cluster endpoint) ─────────────


def test_save_synthesis_config_server_provider_needs_no_key(client):
    resp = client.put(
        "/api/profile/synthesis-config",
        json={"provider": "server", "model": ""},
    )
    assert resp.status_code == 200
    cfg = client.get("/api/profile/synthesis-config").json()
    assert cfg["provider"] == "server"
    assert cfg["model"] == ""
    assert cfg["has_key"] is True  # the server endpoint carries its own credentials


def test_switching_from_server_to_direct_provider_requires_key(client):
    client.put("/api/profile/synthesis-config", json={"provider": "server"})
    resp = client.put(
        "/api/profile/synthesis-config", json={"provider": "openai", "model": "llama3"}
    )
    assert resp.status_code == 400


def _two_notes(client) -> list[int]:
    ids = []
    for text in ("Use small functions", "Prefer early returns"):
        resp = client.post(
            "/api/profile/notes", json={"text": text, "category": "style", "confidence": 0.8}
        )
        ids.append(resp.json()["id"])
    return ids


def test_synthesize_with_server_provider_unconfigured_returns_400(client):
    from unittest.mock import patch

    note_ids = _two_notes(client)
    client.put("/api/profile/synthesis-config", json={"provider": "server"})

    with patch("jfyi.synthesizer.create_llm_client", return_value=None):
        resp = client.post(
            "/api/profile/notes/synthesize",
            json={"note_ids": note_ids, "priorities": {str(i): 3 for i in note_ids}},
        )
    assert resp.status_code == 400
    assert "not configured" in resp.json()["detail"]


def test_synthesize_with_server_provider_uses_server_endpoint(client):
    from unittest.mock import AsyncMock, patch

    from jfyi.llm import LLMConfig, LLMResponse

    note_ids = _two_notes(client)
    client.put("/api/profile/synthesis-config", json={"provider": "server", "model": "qwen3:8b"})

    fake = AsyncMock()
    fake.config = LLMConfig("openai", "aisa", "http://aisa/v1", None, "openai_env")
    fake.complete.return_value = LLMResponse(
        json.dumps(
            [
                {
                    "text": "Keep functions small",
                    "category": "style",
                    "confidence": 0.9,
                    "source_note_ids": note_ids,
                }
            ]
        ),
        50,
    )
    with (
        patch("jfyi.synthesizer.create_llm_client", return_value=fake),
        patch("jfyi.synthesizer.LLMClient", return_value=fake) as pinned,
    ):
        resp = client.post(
            "/api/profile/notes/synthesize",
            json={"note_ids": note_ids, "priorities": {str(i): 3 for i in note_ids}},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["synthesized"][0]["text"] == "Keep functions small"
    # The user's pinned model overrides the server default.
    assert pinned.call_args.args[0].model == "qwen3:8b"


def test_llm_models_endpoint_unconfigured(client):
    from unittest.mock import patch

    with patch("jfyi.web.app.create_llm_client", return_value=None):
        resp = client.get("/api/llm/models")
    assert resp.status_code == 200
    assert resp.json() == {"configured": False, "models": []}


def test_llm_models_endpoint_lists_models_without_key(client):
    from unittest.mock import AsyncMock, patch

    from jfyi.llm import LLMConfig

    fake = AsyncMock()
    fake.config = LLMConfig("openai", "aisa-secret", "http://aisa/v1", None, "openai_env")
    fake.list_models.return_value = ["qwen3:8b", "llama3"]
    with patch("jfyi.web.app.create_llm_client", return_value=fake):
        resp = client.get("/api/llm/models")
    data = resp.json()
    assert data["configured"] is True
    assert data["provider"] == "openai"
    assert data["base_url"] == "http://aisa/v1"
    assert data["models"] == ["qwen3:8b", "llama3"]
    assert "aisa-secret" not in resp.text


# ── Input validation ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("confidence", [-0.1, 1.5, 100])
def test_out_of_range_confidence_is_rejected(client, confidence):
    note = client.post("/api/profile/notes", json={"text": "n", "confidence": confidence})
    assert note.status_code == 422
    rule = client.post("/api/profile/rules", json={"text": "r", "confidence": confidence})
    assert rule.status_code == 422


def test_unknown_rule_scope_is_rejected(client):
    resp = client.post("/api/profile/rules", json={"text": "r", "scope": "everywhere"})
    assert resp.status_code == 422
    for scope in ("global", "project", "agent"):
        body = {"text": f"r {scope}", "scope": scope, "project_id": "p"}
        resp = client.post("/api/profile/rules", json=body)
        assert resp.status_code == 201, resp.text


def test_synthesize_rejects_non_numeric_priority_keys(client):
    client.put(
        "/api/profile/synthesis-config",
        json={"provider": "anthropic", "model": "m", "api_key": "sk-ant-test"},
    )
    ids = [
        client.post("/api/profile/notes", json={"text": f"note {i}"}).json()["id"] for i in range(2)
    ]
    resp = client.post(
        "/api/profile/notes/synthesize", json={"note_ids": ids, "priorities": {"first": 1}}
    )
    assert resp.status_code == 422


def test_negative_limits_do_not_lift_the_cap(client):
    for _ in range(3):
        client.post(
            "/api/interactions",
            json={
                "agent_name": "agent-b",
                "prompt": "p",
                "response": "r",
                "was_corrected": True,
                "correction_latency_s": 15.0,
            },
        )
    # SQLite treats LIMIT -1 as "no limit".
    assert client.get("/api/analytics/friction-events?limit=-1").json() == []
    assert client.get("/api/developer/vibe-matches?limit=-1").json() == []
    assert client.get("/api/developer/trend?days=-5").status_code == 200
    assert client.get("/api/developer/rule-accumulation?weeks=-5").status_code == 200


def test_friction_events_read_runs_off_the_event_loop(client, monkeypatch):
    """The SQLite read must run in a worker thread, not on the event loop."""
    import asyncio

    calls: list[bool] = []
    original = Database.get_friction_events

    def recording(self, *args, **kwargs):
        try:
            asyncio.get_running_loop()
            calls.append(True)
        except RuntimeError:
            calls.append(False)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Database, "get_friction_events", recording)
    assert client.get("/api/analytics/friction-events").status_code == 200
    assert calls == [False]


# ── Notes Inbox status ────────────────────────────────────────────────────────


def _notes_by_id(client) -> dict:
    return {n["id"]: n for n in client.get("/api/profile/notes").json()}


def test_note_status_follows_citing_rules(client):
    cited, other = _two_notes(client)
    assert {n["status"] for n in _notes_by_id(client).values()} == {"new"}

    rule_id = client.post(
        "/api/profile/rules", json={"text": "A rule", "source_note_ids": [cited]}
    ).json()["id"]
    notes = _notes_by_id(client)
    assert (notes[cited]["status"], notes[cited]["rule_count"]) == ("used", 1)
    assert (notes[other]["status"], notes[other]["rule_count"]) == ("new", 0)

    client.delete(f"/api/profile/rules/{rule_id}")
    assert _notes_by_id(client)[cited]["status"] == "new"


def test_dismiss_and_restore_notes(client):
    a, b = _two_notes(client)
    resp = client.post("/api/profile/notes/dismiss", json={"note_ids": [a, 99999]})
    assert resp.status_code == 200
    assert resp.json() == {"updated": 1}
    notes = _notes_by_id(client)
    assert notes[a]["status"] == "dismissed"
    assert notes[b]["status"] == "new"

    client.post("/api/profile/notes/dismiss", json={"note_ids": [a], "dismissed": False})
    assert _notes_by_id(client)[a]["status"] == "new"


def test_synthesize_apply_keeps_previewed_confidence(client):
    note_ids = _two_notes(client)
    client.post(
        "/api/profile/notes/synthesize/apply",
        json={
            "synthesized": [{"text": "Rule", "confidence": 0.85}],
            "source_note_ids": note_ids,
        },
    )
    assert client.get("/api/profile/rules").json()[0]["confidence"] == pytest.approx(0.85)


def test_synthesize_sends_existing_rules_and_flags_duplicates(client):
    from unittest.mock import AsyncMock, patch

    from jfyi.llm import LLMResponse

    note_ids = _two_notes(client)
    client.post("/api/profile/rules", json={"text": "Keep functions small", "category": "style"})
    client.put("/api/profile/synthesis-config", json={"provider": "server"})

    fake = AsyncMock()
    fake.complete.return_value = LLMResponse(
        json.dumps([{"text": "Keep functions small"}, {"text": "Write tests first"}]), 50
    )
    with patch("jfyi.synthesizer.create_llm_client", return_value=fake):
        resp = client.post(
            "/api/profile/notes/synthesize", json={"note_ids": note_ids, "priorities": {}}
        )
    assert resp.status_code == 200, resp.text
    assert "EXISTING RULES:\n- (style) Keep functions small" in fake.complete.call_args.args[1]
    repeated, fresh = resp.json()["synthesized"]
    assert repeated["warnings"][0]["rule_text"] == "Keep functions small"
    assert fresh["warnings"] == []


def test_synthesized_rule_without_sources_leaves_the_notes_new(client):
    ids = [client.post("/api/profile/notes", json={"text": t}).json()["id"] for t in ("a", "b")]
    item = {"text": "Rule", "category": "style", "confidence": 0.9, "source_note_ids": []}
    resp = client.post(
        "/api/profile/notes/synthesize/apply",
        json={"synthesized": [item], "source_note_ids": ids},
    )
    assert resp.status_code == 201
    assert client.get("/api/profile/rules").json()[0]["source_note_ids"] == []
    assert {n["status"] for n in client.get("/api/profile/notes").json()} == {"new"}
