"""Tests for the JFYI database layer."""

import pytest

from jfyi.database import Database


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "test.db")
    d.create_user("test@example.com")
    return d


# ── Profile notes (raw, agent-captured) ────────────────────────────────────────


def test_add_and_get_note(db):
    note_id = db.add_note(1, "Prefers early returns", category="style", confidence=0.9)
    assert note_id > 0
    notes = db.get_notes(1)
    assert len(notes) == 1
    assert notes[0]["text"] == "Prefers early returns"
    assert notes[0]["category"] == "style"
    assert notes[0]["confidence"] == pytest.approx(0.9)


def test_get_notes_by_category(db):
    db.add_note(1, "Rule A", category="style")
    db.add_note(1, "Rule B", category="architecture")
    style_notes = db.get_notes(1, category="style")
    assert len(style_notes) == 1
    assert style_notes[0]["text"] == "Rule A"


def test_update_note(db):
    note_id = db.add_note(1, "Old rule", category="general")
    ok = db.update_note(1, note_id, "New rule", "style", 0.8)
    assert ok
    notes = db.get_notes(1)
    assert notes[0]["text"] == "New rule"
    assert notes[0]["category"] == "style"


def test_delete_note(db):
    note_id = db.add_note(1, "To delete", category="general")
    ok = db.delete_note(1, note_id)
    assert ok
    assert db.get_notes(1) == []


def test_delete_nonexistent_note(db):
    assert not db.delete_note(1, 9999)


def test_add_note_with_agent_name(db):
    note_id = db.add_note(1, "Use early returns", category="style", agent_name="claude-sonnet-4-6")
    notes = db.get_notes(1)
    assert notes[0]["id"] == note_id
    assert notes[0]["agent_name"] == "claude-sonnet-4-6"


def test_add_note_without_agent_name_is_null(db):
    db.add_note(1, "No agent rule", category="style")
    notes = db.get_notes(1)
    assert notes[0]["agent_name"] is None


def test_agent_name_preserved_across_notes(db):
    db.add_note(1, "Note from claude", category="style", agent_name="claude-sonnet-4-6")
    db.add_note(1, "Note from gemini", category="testing", agent_name="gemini-2.0-flash")
    db.add_note(1, "Manual note", category="architecture")
    notes = db.get_notes(1)
    agent_names = {n["text"]: n["agent_name"] for n in notes}
    assert agent_names["Note from claude"] == "claude-sonnet-4-6"
    assert agent_names["Note from gemini"] == "gemini-2.0-flash"
    assert agent_names["Manual note"] is None


# ── Profile rules (curated, composed from notes) ───────────────────────────────


def test_add_rule_with_no_source_notes(db):
    rule_id = db.add_rule(1, "Curated rule body", category="style")
    assert rule_id > 0
    rules = db.get_rules(1)
    assert len(rules) == 1
    assert rules[0]["text"] == "Curated rule body"
    assert rules[0]["category"] == "style"
    assert rules[0]["source_note_ids"] == []
    assert rules[0]["archived"] == 0


def test_add_rule_links_source_notes(db):
    n1 = db.add_note(1, "raw observation 1", category="style")
    n2 = db.add_note(1, "raw observation 2", category="style")
    rule_id = db.add_rule(1, "Composed style rule", category="style", source_note_ids=[n1, n2])
    rules = db.get_rules(1)
    assert rules[0]["id"] == rule_id
    assert sorted(rules[0]["source_note_ids"]) == sorted([n1, n2])


def test_add_rule_supports_multiple_rules_citing_same_note(db):
    """A note can be cited by many rules — both links coexist in rule_note_links."""
    n1 = db.add_note(1, "obs", category="style")
    rule1 = db.add_rule(1, "first rule", source_note_ids=[n1])
    rule2 = db.add_rule(1, "second rule", source_note_ids=[n1])
    rules = {r["id"]: r for r in db.get_rules(1)}
    assert n1 in rules[rule1]["source_note_ids"]
    assert n1 in rules[rule2]["source_note_ids"]


def test_update_rule(db):
    rule_id = db.add_rule(1, "old text", category="general")
    ok = db.update_rule(1, rule_id, "new text", "style")
    assert ok
    rules = db.get_rules(1)
    assert rules[0]["text"] == "new text"
    assert rules[0]["category"] == "style"


def test_delete_rule_leaves_source_notes_intact(db):
    """Deleting a rule (a conclusion) does not invalidate the source notes (evidence)."""
    n1 = db.add_note(1, "obs", category="style")
    rule_id = db.add_rule(1, "rule body", source_note_ids=[n1])
    assert db.delete_rule(1, rule_id) is True
    assert db.get_rules(1) == []
    notes = db.get_notes(1)
    assert len(notes) == 1
    assert notes[0]["id"] == n1
    assert notes[0]["text"] == "obs"


def test_delete_one_of_many_rules_keeps_other_links(db):
    """When a note is linked to multiple rules and one rule is deleted, the
    surviving rule keeps its link to the note."""
    n1 = db.add_note(1, "obs", category="style")
    rule_a = db.add_rule(1, "rule A", source_note_ids=[n1])
    rule_b = db.add_rule(1, "rule B", source_note_ids=[n1])

    db.delete_rule(1, rule_a)
    rules = db.get_rules(1)
    assert len(rules) == 1
    assert rules[0]["id"] == rule_b
    assert n1 in rules[0]["source_note_ids"]


def test_add_rule_drops_foreign_user_note_ids(db):
    """A rule for user 1 must not link to a note owned by user 2."""
    db.create_user("other@example.com")
    n_user1 = db.add_note(1, "user1 note")
    n_user2 = db.add_note(2, "user2 note")
    rule_id = db.add_rule(1, "rule body", source_note_ids=[n_user1, n_user2])
    rules = db.get_rules(1)
    assert rules[0]["id"] == rule_id
    assert rules[0]["source_note_ids"] == [n_user1]


def test_archive_rule_soft_deletes(db):
    rule_id = db.add_rule(1, "rule body")
    assert db.archive_rule(1, rule_id) is True
    assert db.get_rules(1) == []


def test_get_rules_by_category(db):
    db.add_rule(1, "style rule", category="style")
    db.add_rule(1, "arch rule", category="architecture")
    style_rules = db.get_rules(1, category="style")
    assert len(style_rules) == 1
    assert style_rules[0]["text"] == "style rule"


# ── Tiered Profiling (migration v11) ───────────────────────────────────────────


def test_migration_v11_columns_exist(tmp_path):
    import sqlite3

    from jfyi.database import Database

    Database(tmp_path / "v11.db")
    conn = sqlite3.connect(tmp_path / "v11.db")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(profile_rules)").fetchall()}
    conn.close()
    assert "scope" in cols
    assert "project_id" in cols
    assert "confidence" in cols


def test_add_rule_defaults_to_global_scope(db):
    db.add_rule(1, "some rule")
    rules = db.get_rules(1)
    assert rules[0]["scope"] == "global"
    assert rules[0]["project_id"] is None
    assert rules[0]["confidence"] == pytest.approx(0.5)


def test_add_rule_with_project_scope(db):
    db.add_rule(1, "project-specific rule", scope="project", project_id="jfyi", confidence=0.8)
    rules = db.get_rules(1)
    assert rules[0]["scope"] == "project"
    assert rules[0]["project_id"] == "jfyi"
    assert rules[0]["confidence"] == pytest.approx(0.8)


def test_get_rules_without_project_context_returns_all(db):
    db.add_rule(1, "global rule", scope="global")
    db.add_rule(1, "project rule", scope="project", project_id="jfyi")
    rules = db.get_rules(1)
    assert len(rules) == 2


def test_get_rules_with_project_context_includes_global_and_matching_project(db):
    db.add_rule(1, "global rule", scope="global")
    db.add_rule(1, "jfyi rule", scope="project", project_id="jfyi")
    db.add_rule(1, "other project rule", scope="project", project_id="other-repo")
    rules = db.get_rules(1, project_context="jfyi")
    texts = [r["text"] for r in rules]
    assert "global rule" in texts
    assert "jfyi rule" in texts
    assert "other project rule" not in texts


def test_get_rules_with_project_context_project_rules_sort_first(db):
    db.add_rule(1, "global rule", scope="global")
    db.add_rule(1, "project rule", scope="project", project_id="jfyi")
    rules = db.get_rules(1, project_context="jfyi")
    assert rules[0]["scope"] == "project"
    assert rules[1]["scope"] == "global"


def test_update_rule_can_change_scope(db):
    rule_id = db.add_rule(1, "rule text", scope="global")
    ok = db.update_rule(
        1, rule_id, "rule text", "general", scope="project", project_id="jfyi", confidence=0.9
    )
    assert ok
    rules = db.get_rules(1)
    assert rules[0]["scope"] == "project"
    assert rules[0]["project_id"] == "jfyi"
    assert rules[0]["confidence"] == pytest.approx(0.9)


# ── Positive Reinforcement (migration v12) ────────────────────────────────────


def test_migration_v12_vibe_matches_table_exists(tmp_path):
    import sqlite3

    from jfyi.database import Database

    Database(tmp_path / "v12.db")
    conn = sqlite3.connect(tmp_path / "v12.db")
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    tables = {r[0] for r in rows}
    conn.close()
    assert "vibe_matches" in tables


def test_add_and_get_vibe_match(db):
    agent_id = db.get_or_create_agent(1, "claude")
    interaction_id = db.record_interaction(
        1, agent_id=agent_id, session_id="s1", was_corrected=False, friction_score=0.0
    )
    match_id = db.add_vibe_match(1, agent_id, interaction_id, response_length=600)
    assert match_id > 0
    matches = db.get_vibe_matches(1)
    assert len(matches) == 1
    assert matches[0]["response_length"] == 600
    assert matches[0]["agent_name"] == "claude"


def test_get_vibe_matches_filtered_by_agent(db):
    a1 = db.get_or_create_agent(1, "claude")
    a2 = db.get_or_create_agent(1, "gpt-4o")
    i1 = db.record_interaction(
        1, agent_id=a1, session_id="s1", was_corrected=False, friction_score=0.0
    )
    i2 = db.record_interaction(
        1, agent_id=a2, session_id="s2", was_corrected=False, friction_score=0.0
    )
    db.add_vibe_match(1, a1, i1, 600)
    db.add_vibe_match(1, a2, i2, 700)
    matches = db.get_vibe_matches(1, agent_id=a1)
    assert len(matches) == 1
    assert matches[0]["agent_name"] == "claude"


def test_boost_rule_confidence(db):
    db.add_rule(1, "rule one", confidence=0.5)
    db.add_rule(1, "rule two", confidence=0.7)
    updated = db.boost_rule_confidence(1, delta=0.1)
    assert updated == 2
    rules = {r["text"]: r["confidence"] for r in db.get_rules(1)}
    assert rules["rule one"] == pytest.approx(0.6)
    assert rules["rule two"] == pytest.approx(0.8)


def test_boost_rule_confidence_capped_at_1(db):
    db.add_rule(1, "high confidence rule", confidence=0.98)
    db.boost_rule_confidence(1, delta=0.05)
    rules = db.get_rules(1)
    assert rules[0]["confidence"] == pytest.approx(1.0)


# ── Agents and interactions (unrelated to notes/rules split) ───────────────────


def test_get_or_create_agent(db):
    agent_id = db.get_or_create_agent(1, "claude-3-7", model="claude-3-7-sonnet")
    assert agent_id > 0
    # Idempotent
    assert db.get_or_create_agent(1, "claude-3-7", model="claude-3-7-sonnet") == agent_id


def test_record_interaction(db):
    agent_id = db.get_or_create_agent(1, "test-agent")
    interaction_id = db.record_interaction(
        1,
        agent_id=agent_id,
        session_id="sess-1",
        was_corrected=True,
        correction_latency_s=30.0,
        friction_score=0.5,
    )
    assert interaction_id > 0


def test_get_agent_stats(db):
    agent_id = db.get_or_create_agent(1, "agent-a")
    db.record_interaction(
        1, agent_id=agent_id, session_id="s1", was_corrected=True, friction_score=0.6
    )
    db.record_interaction(
        1, agent_id=agent_id, session_id="s2", was_corrected=False, friction_score=0.1
    )
    stats = db.get_agent_stats(1)
    assert len(stats) == 1
    assert stats[0]["name"] == "agent-a"
    assert stats[0]["total_interactions"] == 2
    assert stats[0]["corrections"] == 1
    assert stats[0]["correction_rate_pct"] == pytest.approx(50.0)


def test_add_and_get_friction_events(db):
    agent_id = db.get_or_create_agent(1, "agent-b")
    event_id = db.add_friction_event(
        1,
        agent_id=agent_id,
        event_type="correction",
        description="Output was corrected",
    )
    assert event_id > 0
    events = db.get_friction_events(1)
    assert len(events) == 1
    assert events[0]["event_type"] == "correction"


# ── Vibe Telemetry (migration v13 / get_session_telemetry) ────────────────────


def test_get_session_telemetry_empty_session_returns_defaults(db):
    telemetry = db.get_session_telemetry(1, "no-such-session")
    assert telemetry["alignment_score"] == pytest.approx(100.0)
    assert telemetry["window_interactions"] == 0
    assert telemetry["friction_trend"] == "stable"
    assert telemetry["corrective_hints"] == []


def test_get_session_telemetry_alignment_score(db):
    agent_id = db.get_or_create_agent(1, "claude")
    for i in range(4):
        db.record_interaction(
            1,
            agent_id=agent_id,
            session_id="s1",
            was_corrected=(i < 2),
            friction_score=0.6 if i < 2 else 0.0,
        )
    t = db.get_session_telemetry(1, "s1")
    assert t["recent_corrections"] == 2
    assert t["window_interactions"] == 4
    assert t["alignment_score"] == pytest.approx(50.0)


def test_get_session_telemetry_friction_trend_worsening(db):
    agent_id = db.get_or_create_agent(1, "claude")
    # Add older interactions first (low friction), then recent (high friction).
    # get_session_telemetry fetches DESC, so most recent = first in list.
    for score in [0.0, 0.0, 0.8, 0.8]:  # older→newer order in DB
        db.record_interaction(
            1,
            agent_id=agent_id,
            session_id="s1",
            was_corrected=False,
            friction_score=score,
        )
    t = db.get_session_telemetry(1, "s1")
    assert t["friction_trend"] == "worsening"


def test_get_session_telemetry_friction_trend_improving(db):
    agent_id = db.get_or_create_agent(1, "claude")
    for score in [0.8, 0.8, 0.0, 0.0]:  # older→newer order in DB
        db.record_interaction(
            1,
            agent_id=agent_id,
            session_id="s1",
            was_corrected=False,
            friction_score=score,
        )
    t = db.get_session_telemetry(1, "s1")
    assert t["friction_trend"] == "improving"


def test_get_session_telemetry_corrective_hints(db):
    agent_id = db.get_or_create_agent(1, "claude")
    interaction_id = db.record_interaction(
        1,
        agent_id=agent_id,
        session_id="s1",
        was_corrected=True,
        friction_score=0.8,
    )
    db.add_friction_event(
        1,
        agent_id=agent_id,
        event_type="correction",
        description="Output was too verbose",
        interaction_id=interaction_id,
    )
    t = db.get_session_telemetry(1, "s1")
    assert "Output was too verbose" in t["corrective_hints"]


def test_get_latest_session_id_returns_most_recent(db):
    agent_id = db.get_or_create_agent(1, "claude")
    db.record_interaction(
        1, agent_id=agent_id, session_id="s1", was_corrected=False, friction_score=0.0
    )
    db.record_interaction(
        1, agent_id=agent_id, session_id="s2", was_corrected=False, friction_score=0.0
    )
    assert db.get_latest_session_id(1) == "s2"


def test_get_latest_session_id_returns_none_for_no_interactions(db):
    assert db.get_latest_session_id(1) is None


# ── validate_rule_candidate ───────────────────────────────────────────────────


def test_validate_rule_no_existing_rules_returns_empty(db):
    warnings = db.validate_rule_candidate(1, "Prefer early returns")
    assert warnings == []


def test_validate_rule_no_near_duplicate_returns_empty(db):
    db.add_rule(1, "Use descriptive variable names", category="style")
    warnings = db.validate_rule_candidate(1, "Always write tests before code")
    assert warnings == []


def test_validate_rule_detects_near_duplicate(db):
    db.add_rule(1, "Prefer early returns in functions", category="style")
    warnings = db.validate_rule_candidate(1, "Prefer early returns in functions")
    assert len(warnings) == 1
    assert warnings[0]["type"] == "duplicate"
    assert warnings[0]["similarity"] >= 0.99


def test_validate_rule_detects_paraphrase_above_threshold(db):
    db.add_rule(1, "Prefer early returns in functions", category="style")
    # One word changed — ratio stays well above 0.75
    warnings = db.validate_rule_candidate(1, "Prefer early returns in all functions")
    assert any(w["type"] == "duplicate" for w in warnings)


def test_validate_rule_returns_highest_similarity_first(db):
    db.add_rule(1, "Prefer early returns", category="style")
    db.add_rule(1, "Prefer early return statements in all functions", category="style")
    warnings = db.validate_rule_candidate(1, "Prefer early returns")
    sims = [w["similarity"] for w in warnings]
    assert sims == sorted(sims, reverse=True)


def test_validate_rule_custom_threshold(db):
    db.add_rule(1, "Prefer early returns", category="style")
    # High threshold — should not flag even similar text
    warnings = db.validate_rule_candidate(
        1, "Prefer early returns in long functions", duplicate_threshold=0.99
    )
    assert warnings == []


# ── Rule injections / decay / effectiveness ──────────────────────────────────


def test_record_rule_injections_stores_entries(db):
    db.add_rule(1, "Rule A", category="style")
    db.add_rule(1, "Rule B", category="style")
    rule_ids = [r["id"] for r in db.get_rules(1)]
    db.record_rule_injections(1, "ses-1", rule_ids)
    with db._conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM rule_injections WHERE user_id = 1").fetchone()[0]
    assert count == 2


def test_record_rule_injections_deduplicates(db):
    db.add_rule(1, "Rule A")
    rule_id = db.get_rules(1)[0]["id"]
    db.record_rule_injections(1, "ses-1", [rule_id])
    db.record_rule_injections(1, "ses-1", [rule_id])  # duplicate — should not insert
    with db._conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM rule_injections WHERE user_id = 1").fetchone()[0]
    assert count == 1


def test_run_rule_decay_skips_insufficient_data(db):
    db.add_rule(1, "Rule A")
    rule_id = db.get_rules(1)[0]["id"]
    db.record_rule_injections(1, "ses-1", [rule_id])
    # Only 1 session — below default window of 20; no decay should run
    decayed = db.run_rule_decay(1, delta=0.1, window=20, min_confidence=0.1)
    assert decayed == []


def test_run_rule_decay_decrements_stale_rule(db):
    db.add_rule(1, "Active rule", confidence=0.9)
    db.add_rule(1, "Stale rule", confidence=0.9)
    active_id = db.get_rules(1)[0]["id"]
    stale_id = db.get_rules(1)[1]["id"]

    # Create 5 sessions; only inject active rule in them
    for i in range(5):
        db.record_rule_injections(1, f"ses-{i}", [active_id])

    decayed = db.run_rule_decay(1, delta=0.1, window=5, min_confidence=0.1)
    assert stale_id in decayed

    rules = {r["id"]: r for r in db.get_rules(1)}
    assert rules[stale_id]["confidence"] < 0.9
    assert rules[active_id]["confidence"] == pytest.approx(0.9)


def test_run_rule_decay_respects_min_confidence_floor(db):
    db.add_rule(1, "Stale rule", confidence=0.15)
    for i in range(5):
        db.record_rule_injections(1, f"ses-{i}", [])  # no rule injected
    db.run_rule_decay(1, delta=0.1, window=5, min_confidence=0.1)
    rules = db.get_rules(1)
    assert rules[0]["confidence"] >= 0.1


def test_get_retirement_queue_returns_low_confidence_rules(db):
    db.add_rule(1, "Healthy rule", confidence=0.8)
    db.add_rule(1, "Weak rule", confidence=0.2)
    queue = db.get_retirement_queue(1, threshold=0.25)
    assert len(queue) == 1
    assert queue[0]["text"] == "Weak rule"


def test_get_rule_effectiveness_defaults_to_one_for_unserved(db):
    db.add_rule(1, "Rule A")
    effectiveness = db.get_rule_effectiveness(1)
    assert len(effectiveness) == 1
    assert effectiveness[0]["effectiveness_factor"] == pytest.approx(1.0)
    assert effectiveness[0]["served_sessions"] == 0


# ── Account merge ──────────────────────────────────────────────────────────────


def _two_users(tmp_path) -> Database:
    d = Database(tmp_path / "merge.db")
    d.create_user("admin@example.com")  # id 1 — first user is admin
    d.create_user("second@example.com")  # id 2 — regular user
    return d


def test_merge_accounts_moves_data_and_removes_source(tmp_path):
    d = _two_users(tmp_path)
    d.link_identity(2, "github", "gh-2")
    note_id = d.add_note(2, "prefers small diffs", "style", 0.8, "manual")
    rule_id = d.add_rule(2, "Keep diffs small", category="style")
    # Same agent name on both sides: interactions must fold into one agent.
    a1 = d.get_or_create_agent(1, "claude")
    a2 = d.get_or_create_agent(2, "claude")
    d.record_interaction(1, a1, "s1", "p", "r")
    d.record_interaction(2, a2, "s2", "p", "r")

    d.merge_accounts(2, 1)

    assert d.get_user_by_id(2) is None
    assert d.get_user_by_identity("github", "gh-2")["id"] == 1
    assert [n["id"] for n in d.get_notes(1)] == [note_id]
    assert [r["id"] for r in d.get_rules(1)] == [rule_id]
    stats = d.get_agent_stats(1)
    assert [(s["name"], s["total_interactions"]) for s in stats] == [("claude", 2)]


class _RecordingVectorStore:
    """Minimal VectorStore stand-in that remembers each entry's metadata."""

    def __init__(self):
        self.meta: dict[tuple[str, str], dict] = {}
        self.added: list[tuple[str, str]] = []

    def add(self, collection, doc_id, text, metadata=None):
        self.added.append((collection, doc_id))
        self.meta[(collection, doc_id)] = dict(metadata or {})

    def metadata_by_id(self, collection):
        return {i: dict(m) for (c, i), m in self.meta.items() if c == collection}

    def delete(self, collection, ids=None, where=None):
        for i in [ids] if isinstance(ids, str) else (ids or []):
            self.meta.pop((collection, i), None)
        if where:
            for key in [k for k, m in self.meta.items() if k[0] == collection]:
                if all(self.meta[key].get(f) == v for f, v in where.items()):
                    del self.meta[key]


def test_merge_accounts_reassigns_every_vector_collection(tmp_path):
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "merge.db", vector_store=vs)
    d.create_user("admin@example.com")
    d.create_user("second@example.com")
    note_id = d.add_note(2, "prefers small diffs", "style", 0.8, "manual")
    rule_id = d.add_rule(2, "Keep diffs small", category="style")
    episodic_id = d.episodic_add("s1", 2, "summary", "worked on the merge flow")
    assert {m["user_id"] for m in vs.meta.values()} == {2}

    d.merge_accounts(2, 1)

    assert vs.meta[("notes", str(note_id))]["user_id"] == 1
    assert vs.meta[("rules", str(rule_id))]["user_id"] == 1
    assert vs.meta[("episodic", episodic_id)]["user_id"] == 1


def test_merge_accounts_drops_vector_entries_left_under_the_removed_account(tmp_path):
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "merge.db", vector_store=vs)
    d.create_user("admin@example.com")
    d.create_user("second@example.com")
    kept_id = d.add_note(1, "likes tests", "style", 0.8, "manual")
    moved_id = d.add_note(2, "prefers small diffs", "style", 0.8, "manual")
    # Entries of the removed account with no surviving row behind them.
    for collection in ("notes", "rules", "episodic", "journal"):
        vs.add(collection, "gone", "text", {"user_id": 2})

    d.merge_accounts(2, 1)

    assert not [k for k, m in vs.meta.items() if m.get("user_id") == 2]
    assert vs.meta[("notes", str(kept_id))]["user_id"] == 1
    assert vs.meta[("notes", str(moved_id))]["user_id"] == 1


def test_failed_merge_reindex_is_repaired_on_next_start(tmp_path, monkeypatch):
    """If the post-merge reindex fails, the startup reconcile must fix every collection."""
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "merge.db", vector_store=vs)
    d.create_user("admin@example.com")
    d.create_user("second@example.com")
    note_id = d.add_note(2, "prefers small diffs", "style", 0.8, "manual")
    rule_id = d.add_rule(2, "Keep diffs small", category="style")
    episodic_id = d.episodic_add("s1", 2, "summary", "worked on the merge flow")

    def failing_reindex(user_id):
        raise RuntimeError("vector store unavailable")

    monkeypatch.setattr(d, "_reindex_user_vectors", failing_reindex)
    d.merge_accounts(2, 1)
    assert vs.meta[("episodic", episodic_id)]["user_id"] == 2  # still stale

    Database(tmp_path / "merge.db", vector_store=vs)  # next start reconciles

    assert vs.meta[("notes", str(note_id))]["user_id"] == 1
    assert vs.meta[("rules", str(rule_id))]["user_id"] == 1
    assert vs.meta[("episodic", episodic_id)]["user_id"] == 1
    assert vs.meta[("episodic", episodic_id)]["session_id"] == "s1"


def test_startup_removes_vector_entries_without_a_backing_row(tmp_path):
    """The start-up reconcile drops index entries whose row no longer exists."""
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "prune.db", vector_store=vs)
    d.create_user("a@example.com")
    note_id = d.add_note(1, "prefers small diffs", "style", 0.8, "manual")
    rule_id = d.add_rule(1, "Keep diffs small", category="style")
    episodic_id = d.episodic_add("s1", 1, "summary", "worked on the merge flow")
    for collection in ("notes", "rules", "episodic", "journal"):
        vs.add(collection, "999999", "left over", {"user_id": 2})

    Database(tmp_path / "prune.db", vector_store=vs)

    for collection in ("notes", "rules", "episodic", "journal"):
        assert (collection, "999999") not in vs.meta
    assert ("notes", str(note_id)) in vs.meta
    assert ("rules", str(rule_id)) in vs.meta
    assert ("episodic", episodic_id) in vs.meta


def test_startup_does_not_reindex_unchanged_episodic_entries(tmp_path):
    """An unchanged episodic history must not be re-embedded on every start."""
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "e.db", vector_store=vs)
    d.create_user("a@example.com")
    for i in range(3):
        d.episodic_add("s1", 1, "summary", f"entry {i}")

    vs.added.clear()
    Database(tmp_path / "e.db", vector_store=vs)

    assert [a for a in vs.added if a[0] == "episodic"] == []


def test_startup_indexes_only_missing_or_misowned_episodic_entries(tmp_path):
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "e.db", vector_store=vs)
    d.create_user("a@example.com")
    d.create_user("b@example.com")
    ok = d.episodic_add("s1", 1, "summary", "already indexed")
    missing = d.episodic_add("s1", 1, "summary", "lost from the index")
    misowned = d.episodic_add("s2", 2, "summary", "indexed under the wrong owner")
    del vs.meta[("episodic", missing)]
    vs.meta[("episodic", misowned)]["user_id"] = 1

    vs.added.clear()
    Database(tmp_path / "e.db", vector_store=vs)

    episodic_added = {i for c, i in vs.added if c == "episodic"}
    assert episodic_added == {missing, misowned}
    assert ok not in episodic_added
    assert vs.meta[("episodic", missing)] == {"session_id": "s1", "user_id": 1}
    assert vs.meta[("episodic", misowned)] == {"session_id": "s2", "user_id": 2}


def test_startup_reindexes_all_episodic_entries_when_index_is_unreadable(tmp_path, monkeypatch):
    vs = _RecordingVectorStore()
    d = Database(tmp_path / "e.db", vector_store=vs)
    d.create_user("a@example.com")
    entry = d.episodic_add("s1", 1, "summary", "entry")

    def unreadable(collection):
        raise RuntimeError("vector store unavailable")

    monkeypatch.setattr(vs, "metadata_by_id", unreadable)
    vs.added.clear()
    Database(tmp_path / "e.db", vector_store=vs)

    assert ("episodic", entry) in vs.added


def test_merge_accounts_keeps_admin_role(tmp_path):
    """Merging the only admin into a regular account must not leave zero admins."""
    d = _two_users(tmp_path)
    assert not d.get_user_by_id(2)["is_admin"]

    d.merge_accounts(1, 2)

    assert d.get_user_by_id(1) is None
    assert d.get_user_by_id(2)["is_admin"]


def test_merge_accounts_does_not_grant_admin_from_regular_source(tmp_path):
    d = _two_users(tmp_path)
    d.create_user("third@example.com")  # id 3
    d.merge_accounts(3, 2)
    assert not d.get_user_by_id(2)["is_admin"]
