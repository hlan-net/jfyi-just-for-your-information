"""Database layer for JFYI - SQLite-backed persistent storage."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import uuid
from bisect import bisect_left
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import accumulate
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .prompt import sanitize_rule

if TYPE_CHECKING:
    from .vector import VectorStore

logger = logging.getLogger(__name__)


def _project_path(project: str) -> list[str]:
    """Split a git remote URL, ``owner/repo`` or directory name into comparable segments."""
    path = project.strip().lower().rstrip("/").removesuffix(".git")
    path, had_scheme = re.subn(r"^[a-z][a-z0-9+.-]*://", "", path)
    path = path.rsplit("@", 1)[-1]
    if had_scheme:
        path = re.sub(r"^([^/:]+):\d+(?=/)", r"\1", path)  # host:port
    path = path.removeprefix("www.").replace(":", "/")
    return [segment for segment in path.split("/") if segment]


def same_project(a: str, b: str) -> bool:
    """True when two project identifiers can name the same project.

    The shorter one must match the end of the longer one, so ``jfyi`` matches
    ``https://github.com/acme/jfyi.git`` but two different owners do not match.
    """
    pa, pb = _project_path(a), _project_path(b)
    if not pa or not pb:
        return False
    # zip stops at the shorter path, so this compares the segments both have.
    return all(x == y for x, y in zip(reversed(pa), reversed(pb), strict=False))


def _matching_projects(
    project_ids: set[str], project_context: str, project_remote: str | None
) -> set[str]:
    """The stored project ids that name the session's project.

    With a git remote, the directory name only matches ids that are bare names too.
    Without one, a bare name that fits several different repositories is ambiguous,
    and their rules are withheld: one client's rules must not reach another's project.
    """
    named = {p for p in project_ids if same_project(p, project_context)}
    bare = {p for p in named if len(_project_path(p)) == 1}
    if project_remote:
        return bare | {p for p in project_ids if same_project(p, project_remote)}
    qualified = named - bare
    if any(not same_project(a, b) for a in qualified for b in qualified):
        return bare
    return named


class Database:
    """SQLite database manager for JFYI persistent state."""

    # PRAGMA user_version after all migrations have run.
    SCHEMA_VERSION = 18

    def __init__(self, db_path: Path, vector_store: VectorStore | None = None) -> None:
        self.db_path = db_path
        self._vs = vector_store
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._run_migrations()
        self._reconcile_vector_indexes()

    def _reconcile_vector_indexes(self) -> None:
        """Idempotent post-migration vector reindex.

        Re-indexes every existing note into the `notes` collection and removes
        stale `rules` entries whose IDs match notes (those came from the
        pre-v2.9 single `profile_rules` table). Curated rules and journal
        entries are re-indexed from their tables too, so entries whose owner
        changed (account merge) regain the right ``user_id`` metadata even if
        the post-merge reindex failed. Episodic memory, the append-heavy
        collection, is compared with the index first: only entries that are
        missing or whose ``user_id`` / ``session_id`` metadata differs are
        re-indexed, so an unchanged history is not re-embedded on every start.

        Safe to run on every startup: ChromaDB upsert is idempotent, and
        entries whose ID has no backing row are removed from each collection.
        """
        if not self._vs:
            return
        try:
            with self._conn() as conn:
                note_rows = conn.execute(
                    "SELECT id, user_id, text, category, agent_name FROM profile_notes"
                ).fetchall()
                rule_rows = conn.execute(
                    "SELECT id, user_id, text, category, scope, project_id FROM profile_rules"
                ).fetchall()
                journal_rows = conn.execute(
                    "SELECT id, user_id, title, content_md, entry_type, project_id, "
                    "entry_date, source FROM journal_entries"
                ).fetchall()
                episodic_rows = conn.execute(
                    "SELECT id, session_id, user_id, summary FROM episodic_memory"
                ).fetchall()
        except sqlite3.OperationalError:
            # Tables not present (pre-migration call path); nothing to reconcile.
            return
        for r in note_rows:
            self._vs.add(
                "notes",
                str(r["id"]),
                r["text"] or "",
                {
                    "user_id": r["user_id"],
                    "category": r["category"] or "general",
                    "agent_name": r["agent_name"] or "",
                },
            )
            # Drop any stale entry in the old "rules" collection that came from
            # the pre-v2.9 schema (note IDs and old rule IDs share the same key
            # space because the table was renamed in place).
            self._vs.delete("rules", ids=str(r["id"]))
        for r in rule_rows:
            self._vs.add(
                "rules",
                str(r["id"]),
                r["text"] or "",
                {
                    "user_id": r["user_id"],
                    "category": r["category"] or "general",
                    "scope": r["scope"] or "global",
                    "project_id": r["project_id"] or "",
                },
            )
        for r in journal_rows:
            self._vs.add(
                "journal",
                str(r["id"]),
                self._journal_text(r["title"], r["content_md"]),
                self._journal_vector_meta(dict(r)),
            )
        self._reconcile_episodic_vectors([dict(r) for r in episodic_rows])
        # Entries without a backing row (left behind when an earlier index
        # update did not complete) are removed from every collection.
        self._prune_vectors_without_rows("notes", {str(r["id"]) for r in note_rows})
        self._prune_vectors_without_rows("rules", {str(r["id"]) for r in rule_rows})
        self._prune_vectors_without_rows("journal", {str(r["id"]) for r in journal_rows})
        self._prune_vectors_without_rows("episodic", {str(r["id"]) for r in episodic_rows})

    def _prune_vectors_without_rows(self, collection: str, live_ids: set[str]) -> None:
        """Delete the entries of ``collection`` whose ID has no row in the database."""
        try:
            stale_ids = [i for i in self._vs.metadata_by_id(collection) if i not in live_ids]
            if stale_ids:
                self._vs.delete(collection, ids=stale_ids)
        except Exception:
            logger.warning("Could not prune stale %s vector entries", collection, exc_info=True)

    def _reconcile_episodic_vectors(self, episodic_rows: list[dict[str, Any]]) -> None:
        """Re-index the episodic rows whose vector entry is missing or has the wrong owner."""
        try:
            indexed = self._vs.metadata_by_id("episodic")
        except Exception:
            logger.warning(
                "Could not read the episodic vector index; re-indexing every entry", exc_info=True
            )
            indexed = None
        for r in episodic_rows:
            meta = {"session_id": r["session_id"], "user_id": r["user_id"]}
            current = indexed.get(r["id"]) if indexed is not None else None
            if current is not None and all(current.get(k) == v for k, v in meta.items()):
                continue
            self._vs.add("episodic", r["id"], r["summary"] or "", meta)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Initialize database schema."""
        with self._conn() as conn:
            # We are dropping the old legacy schema because we need multi-tenant scoping.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS identity_providers (
                    provider TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    client_secret TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT,
                    email TEXT UNIQUE NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL,
                    sub TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(provider, sub)
                );

                CREATE TABLE IF NOT EXISTS profile_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    rule TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    source TEXT NOT NULL DEFAULT 'auto',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    model TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(user_id, name)
                );

                CREATE TABLE IF NOT EXISTS interactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    agent_id INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
                    session_id TEXT NOT NULL,
                    prompt_hash TEXT,
                    response_hash TEXT,
                    was_corrected INTEGER NOT NULL DEFAULT 0,
                    correction_latency_s REAL,
                    friction_score REAL NOT NULL DEFAULT 0.0,
                    metadata TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS friction_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    agent_id INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
                    interaction_id INTEGER REFERENCES interactions(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    description TEXT,
                    context TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_user_identities_sub 
                    ON user_identities(provider, sub);
                CREATE INDEX IF NOT EXISTS idx_interactions_agent ON interactions(agent_id);
                CREATE INDEX IF NOT EXISTS idx_interactions_session ON interactions(session_id);
                CREATE INDEX IF NOT EXISTS idx_friction_agent ON friction_events(agent_id);

                CREATE TABLE IF NOT EXISTS system_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS friction_clusters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    event_ids TEXT NOT NULL,
                    event_count_at_compute INTEGER NOT NULL DEFAULT 0,
                    computed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_friction_clusters_user
                    ON friction_clusters(user_id);
            """)

    def _migrate_1_to_8(self, conn: sqlite3.Connection, version: int) -> None:
        if version < 1:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS short_term_memory (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(session_id, user_id, key)
                );

                CREATE TABLE IF NOT EXISTS episodic_memory (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    context_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_stm_expires
                    ON short_term_memory(expires_at);
                CREATE INDEX IF NOT EXISTS idx_episodic_session
                    ON episodic_memory(session_id, user_id);

                PRAGMA user_version = 1;
            """)
        if version < 2:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    type TEXT NOT NULL,
                    path TEXT NOT NULL,
                    size_bytes INTEGER,
                    compiled_view TEXT,
                    compiled_view_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_artifacts_user
                    ON artifacts(user_id, session_id);

                PRAGMA user_version = 2;
            """)
        if version < 3:
            conn.executescript("""
                CREATE TABLE identity_providers_v3 (
                    id TEXT NOT NULL PRIMARY KEY,
                    name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    client_secret TEXT NOT NULL,
                    discovery_url TEXT,
                    created_at TEXT NOT NULL
                );

                INSERT INTO identity_providers_v3
                SELECT
                    provider,
                    CASE provider
                        WHEN 'github' THEN 'GitHub'
                        WHEN 'google' THEN 'Google'
                        WHEN 'entra' THEN 'Microsoft Entra ID'
                        ELSE provider
                    END,
                    provider,
                    client_id,
                    client_secret,
                    NULL,
                    created_at
                FROM identity_providers;

                DROP TABLE identity_providers;
                ALTER TABLE identity_providers_v3 RENAME TO identity_providers;

                PRAGMA user_version = 3;
            """)
        if version < 4:
            conn.executescript("""
                CREATE TABLE identity_providers_v4 (
                    id INTEGER NOT NULL PRIMARY KEY,
                    name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    client_secret TEXT NOT NULL,
                    discovery_url TEXT,
                    created_at TEXT NOT NULL
                );

                INSERT INTO identity_providers_v4
                SELECT
                    CASE provider
                        WHEN 'github' THEN 1
                        WHEN 'google' THEN 2
                        WHEN 'entra'  THEN 3
                    END,
                    name, provider, client_id, client_secret, discovery_url, created_at
                FROM identity_providers
                WHERE provider IN ('github', 'google', 'entra');

                INSERT INTO identity_providers_v4
                SELECT
                    100 + ROW_NUMBER() OVER (ORDER BY created_at),
                    name, provider, client_id, client_secret, discovery_url, created_at
                FROM identity_providers
                WHERE provider NOT IN ('github', 'google', 'entra');

                DROP TABLE identity_providers;
                ALTER TABLE identity_providers_v4 RENAME TO identity_providers;

                PRAGMA user_version = 4;
            """)
        if version < 5:
            conn.executescript("""
                ALTER TABLE profile_rules ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;

                CREATE TABLE IF NOT EXISTS synthesis_config (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    api_key TEXT NOT NULL,
                    base_url TEXT
                );

                PRAGMA user_version = 5;
            """)
        if version < 6:
            conn.executescript("""
                ALTER TABLE profile_rules ADD COLUMN agent_name TEXT;

                PRAGMA user_version = 6;
            """)
        if version < 7:
            conn.executescript("""
                ALTER TABLE identity_providers ADD COLUMN client_secret_id TEXT;

                PRAGMA user_version = 7;
            """)
        if version < 8:
            # Notes vs Rules split: the existing profile_rules table becomes
            # profile_notes (raw, agent-captured); a new, leaner profile_rules
            # table holds curated rules composed from one or more notes.
            conn.executescript("""
                ALTER TABLE profile_rules RENAME TO profile_notes;
                ALTER TABLE profile_notes RENAME COLUMN rule TO text;
                ALTER TABLE profile_notes ADD COLUMN promoted_to_rule_id INTEGER;

                CREATE TABLE profile_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    text TEXT NOT NULL,
                    category TEXT DEFAULT 'general',
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE rule_note_links (
                    rule_id INTEGER NOT NULL REFERENCES profile_rules(id) ON DELETE CASCADE,
                    note_id INTEGER NOT NULL REFERENCES profile_notes(id) ON DELETE CASCADE,
                    PRIMARY KEY (rule_id, note_id)
                );

                CREATE INDEX IF NOT EXISTS idx_rule_note_links_note
                    ON rule_note_links(note_id);

                PRAGMA user_version = 8;
            """)

    def _migrate_9_to_16(self, conn: sqlite3.Connection, version: int) -> None:
        if version < 9:
            # Notes are sources, rules are conclusions, and a note can be
            # cited by many rules. The denormalized promoted_to_rule_id
            # field on profile_notes contradicts that model and is no
            # longer used. rule_note_links is the sole source of truth.
            conn.executescript("""
                ALTER TABLE profile_notes DROP COLUMN promoted_to_rule_id;

                PRAGMA user_version = 9;
            """)
        if version < 10:
            # The `archived` column on profile_notes was carried over from
            # the pre-split schema as forward-compat for a bulk-archive
            # flow that never materialised — no REST route, no UI,
            # no production write path. Prune it. profile_rules.archived
            # is unaffected (still used for soft-delete on curated rules).
            conn.executescript("""
                ALTER TABLE profile_notes DROP COLUMN archived;

                PRAGMA user_version = 10;
            """)
        if version < 11:
            # Tiered Profiling: rules now carry a scope ('global', 'project',
            # 'agent'), an optional project_id (git remote or directory name),
            # and a per-rule confidence score. Existing rows default to
            # scope='global', project_id=NULL, confidence=0.5.
            conn.executescript("""
                ALTER TABLE profile_rules ADD COLUMN scope TEXT NOT NULL DEFAULT 'global';
                ALTER TABLE profile_rules ADD COLUMN project_id TEXT;
                ALTER TABLE profile_rules ADD COLUMN confidence REAL NOT NULL DEFAULT 0.5;

                CREATE INDEX idx_profile_rules_scope
                    ON profile_rules(user_id, scope, project_id);

                PRAGMA user_version = 11;
            """)
        if version < 12:
            # Positive Reinforcement: track zero-friction, substantive
            # contributions as "vibe matches." Each match row records the
            # interaction that triggered it so it can be surfaced in the
            # dashboard's "Best Matches" view.
            conn.executescript("""
                CREATE TABLE vibe_matches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    agent_id INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
                    interaction_id INTEGER NOT NULL
                        REFERENCES interactions(id) ON DELETE CASCADE,
                    response_length INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX idx_vibe_matches_user
                    ON vibe_matches(user_id, agent_id);

                PRAGMA user_version = 12;
            """)

        if version < 13:
            # Semantic Rule Inference: track which friction events have
            # already been processed by the inference engine so that
            # re-runs remain idempotent.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS inference_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    friction_event_id INTEGER NOT NULL
                        REFERENCES friction_events(id) ON DELETE CASCADE,
                    note_id INTEGER NOT NULL
                        REFERENCES profile_notes(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    UNIQUE(friction_event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_inference_log_user
                    ON inference_log(user_id);

                PRAGMA user_version = 13;
            """)
        if version < 14:
            # Constitution Budget Telemetry: record rule count and
            # estimated token count each time get_developer_profile is
            # called, enabling trend tracking in /developer and the Vibe
            # Telemetry resource.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS constitution_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    rule_count INTEGER NOT NULL,
                    token_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_constitution_snapshots_user
                    ON constitution_snapshots(user_id, created_at);

                PRAGMA user_version = 14;
            """)
        if version < 15:
            # Rule Injections: record which rules were served per
            # get_developer_profile call, enabling confidence decay gated
            # on served sessions and per-rule effectiveness scoring.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS rule_injections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    rule_id INTEGER NOT NULL REFERENCES profile_rules(id) ON DELETE CASCADE,
                    session_id TEXT NOT NULL,
                    served_at TEXT NOT NULL,
                    UNIQUE(user_id, rule_id, session_id)
                );

                CREATE INDEX IF NOT EXISTS idx_rule_injections_user_rule
                    ON rule_injections(user_id, rule_id);

                CREATE INDEX IF NOT EXISTS idx_rule_injections_user_session
                    ON rule_injections(user_id, session_id);

                PRAGMA user_version = 15;
            """)
        if version < 16:
            # Developer & Work Journal (v2.17.0): temporal timeline of
            # daily digests, architectural decisions, reflections and
            # raw agent-filed notes. Strictly scoped per user; optional
            # project scope.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS journal_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    entry_date TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_md TEXT NOT NULL,
                    entry_type TEXT NOT NULL
                        CHECK(entry_type IN ('daily_digest', 'decision', 'reflection', 'note')),
                    source TEXT NOT NULL DEFAULT 'manual',
                    project_id TEXT,
                    tags TEXT,
                    friction_summary TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_journal_user_date
                    ON journal_entries(user_id, entry_date DESC);

                CREATE INDEX IF NOT EXISTS idx_journal_user_project
                    ON journal_entries(user_id, project_id);

                PRAGMA user_version = 16;
            """)

    # v16 -> v17 rebuild of inference_log, executed in order inside a single
    # transaction by _migrate_17_onwards.
    _V17_REBUILD: tuple[str, ...] = (
        """
        CREATE TABLE inference_log_v17 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            friction_event_id INTEGER NOT NULL
                REFERENCES friction_events(id) ON DELETE CASCADE,
            note_id INTEGER
                REFERENCES profile_notes(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            UNIQUE(friction_event_id)
        )
        """,
        """
        INSERT INTO inference_log_v17
            (id, user_id, friction_event_id, note_id, created_at)
            SELECT id, user_id, friction_event_id, note_id, created_at
            FROM inference_log
        """,
        "DROP TABLE inference_log",
        "ALTER TABLE inference_log_v17 RENAME TO inference_log",
        "CREATE INDEX IF NOT EXISTS idx_inference_log_user ON inference_log(user_id)",
    )

    def _migrate_17_onwards(self, conn: sqlite3.Connection, version: int) -> None:
        if version < 17:
            # inference_log.note_id was NOT NULL … ON DELETE CASCADE, so deleting
            # an inferred note also deleted the record that its friction event
            # had been processed — and the engine inferred the same note again
            # on the next tick. It also left no way to record "processed, but
            # produced no note". Rebuild with a nullable, SET NULL reference.
            #
            # The rebuild runs as one explicit transaction, statement by
            # statement (executescript() would commit and run each statement
            # on its own), so an interruption at any step rolls back to the
            # intact v16 table and the next start-up simply retries.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in self._V17_REBUILD:
                    conn.execute(statement)
                conn.execute("PRAGMA user_version = 17")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

        if version < 18:
            # Inbox status: a note the developer has reviewed and set aside.
            # "Used" is not stored — rule_note_links already says so. Column and
            # version bump commit together, so an interrupted start-up retries.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                columns = {r[1] for r in conn.execute("PRAGMA table_info(profile_notes)")}
                if "dismissed_at" not in columns:
                    conn.execute("ALTER TABLE profile_notes ADD COLUMN dismissed_at TEXT")
                conn.execute("PRAGMA user_version = 18")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def _run_migrations(self) -> None:
        """Apply forward-only, idempotent schema migrations tracked by PRAGMA user_version."""
        with self._conn() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self._migrate_1_to_8(conn, version)
            self._migrate_9_to_16(conn, version)
            self._migrate_17_onwards(conn, version)

    # ── Rule Injections (Decay + Effectiveness) ───────────────────────────

    def record_rule_injections(self, user_id: int, session_id: str, rule_ids: list[int]) -> None:
        """Record which rule IDs were injected in a given get_developer_profile call."""
        if not rule_ids:
            return
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO rule_injections"
                " (user_id, rule_id, session_id, served_at) VALUES (?, ?, ?, ?)",
                [(user_id, rid, session_id, now) for rid in rule_ids],
            )

    def run_rule_decay(
        self,
        user_id: int,
        delta: float = 0.05,
        window: int = 20,
        min_confidence: float = 0.1,
    ) -> list[int]:
        """Decrement confidence on stale rules; return IDs of rules that were decayed.

        A rule is stale if it has not appeared in rule_injections across the last
        `window` distinct sessions where get_developer_profile was called. Rules
        with insufficient history (< window sessions total) are not touched.
        Only global rules decay: a project- or agent-scoped rule cannot be served in
        most sessions, and the sessions do not record which project they were in.
        """
        with self._conn() as conn:
            # Total distinct sessions in rule_injections for this user
            total_sessions = conn.execute(
                "SELECT COUNT(DISTINCT session_id) FROM rule_injections WHERE user_id = ?",
                (user_id,),
            ).fetchone()[0]
            if total_sessions < window:
                return []

            # Most recent `window` sessions
            recent_sids = {
                r["session_id"]
                for r in conn.execute(
                    "SELECT DISTINCT session_id FROM rule_injections"
                    " WHERE user_id = ? GROUP BY session_id"
                    " ORDER BY MAX(served_at) DESC LIMIT ?",
                    (user_id, window),
                ).fetchall()
            }

            # Rules served at least once in recent window
            if recent_sids:
                placeholders = ",".join("?" * len(recent_sids))
                served_ids = {
                    r["rule_id"]
                    for r in conn.execute(
                        f"SELECT DISTINCT rule_id FROM rule_injections"
                        f" WHERE user_id = ? AND session_id IN ({placeholders})",
                        [user_id, *recent_sids],
                    ).fetchall()
                }
            else:
                served_ids = set()

            # Active rules not served in window — only decay rules that existed
            # before the window started (new rules get a grace period of `window`
            # sessions before they're eligible for decay).
            all_rules = conn.execute(
                "SELECT id, confidence, created_at FROM profile_rules"
                " WHERE user_id = ? AND archived = 0 AND scope = 'global'",
                (user_id,),
            ).fetchall()
            stale = []
            for r in all_rules:
                if r["id"] in served_ids:
                    continue
                sessions_since_creation = conn.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM rule_injections"
                    " WHERE user_id = ? AND served_at >= ?",
                    (user_id, r["created_at"]),
                ).fetchone()[0]
                if sessions_since_creation >= window:
                    stale.append(r)
            now = datetime.now(UTC).isoformat()
            decayed: list[int] = []
            for rule in stale:
                new_conf = max(min_confidence, round(rule["confidence"] - delta, 4))
                if new_conf != rule["confidence"]:
                    conn.execute(
                        "UPDATE profile_rules SET confidence = ?, updated_at = ?"
                        " WHERE id = ? AND user_id = ?",
                        (new_conf, now, rule["id"], user_id),
                    )
                    decayed.append(rule["id"])
        return decayed

    def get_retirement_queue(self, user_id: int, threshold: float = 0.25) -> list[dict[str, Any]]:
        """Return active rules with confidence below `threshold`, oldest first."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, text, category, scope, project_id, confidence, updated_at"
                " FROM profile_rules"
                " WHERE user_id = ? AND archived = 0 AND confidence < ?"
                " ORDER BY confidence ASC, updated_at ASC",
                (user_id, threshold),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_rule_effectiveness(self, user_id: int) -> list[dict[str, Any]]:
        """Return per-rule effectiveness: avg friction in sessions where the rule was served.

        effectiveness_factor = 1.0 - avg_friction_when_served (lower friction = more effective).
        Rules with no injection history default to effectiveness_factor 1.0.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    r.id AS rule_id,
                    r.text AS rule_text,
                    r.confidence,
                    COUNT(DISTINCT ri.session_id) AS served_sessions,
                    ROUND(
                        COALESCE(AVG(i.friction_score), 0.0),
                        3
                    ) AS avg_friction_served
                FROM profile_rules r
                LEFT JOIN rule_injections ri
                    ON ri.rule_id = r.id AND ri.user_id = r.user_id
                LEFT JOIN interactions i
                    ON i.session_id = ri.session_id AND i.user_id = r.user_id
                WHERE r.user_id = ? AND r.archived = 0
                GROUP BY r.id
                ORDER BY avg_friction_served ASC
                """,
                (user_id,),
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["effectiveness_factor"] = round(
                1.0 - d["avg_friction_served"] if d["served_sessions"] > 0 else 1.0, 3
            )
            result.append(d)
        return result

    def get_rule_impact(
        self, user_id: int, days: int = 30, min_interactions: int = 20
    ) -> list[dict[str, Any]]:
        """Compare the correction rate before and after each global rule was created.

        Both sides cover the same ``window_days``: ``days``, or less when the rule is
        newer than that or recording began less than that before it. ``change`` is
        after − before (negative = fewer corrections) and stays None until both sides
        hold at least ``min_interactions`` interactions. ``significant`` tells whether
        it exceeds what chance alone would explain (two-proportion z-test, 95%).
        ``served_sessions`` counts recorded deliveries of the rule.

        Rules created close together share most of their window, so the numbers show a
        trend, not the effect of one rule. Project rules are left out: interactions do
        not record a project.
        """
        with self._conn() as conn:
            rules = conn.execute(
                "SELECT r.id, r.text, r.created_at, (SELECT COUNT(*) FROM rule_injections i"
                " WHERE i.user_id = r.user_id AND i.rule_id = r.id) AS served_sessions"
                " FROM profile_rules r"
                " WHERE r.user_id = ? AND r.archived = 0 AND r.scope = 'global'"
                " ORDER BY r.created_at DESC, r.id DESC",
                (user_id,),
            ).fetchall()
            # One pass over the interactions, however many rules there are.
            rows = conn.execute(
                "SELECT created_at, was_corrected FROM interactions"
                " WHERE user_id = ? ORDER BY created_at",
                (user_id,),
            ).fetchall()
        times = [r["created_at"] for r in rows]
        corrected = list(accumulate((r["was_corrected"] for r in rows), initial=0))

        def _side(start: datetime, end: datetime) -> dict[str, Any]:
            lo = bisect_left(times, start.isoformat())
            hi = bisect_left(times, end.isoformat())
            total = hi - lo
            rate = (corrected[hi] - corrected[lo]) / total if total else None
            return {"interactions": total, "correction_rate": rate}

        now = datetime.now(UTC)
        result = []
        for rule in rules:
            created = datetime.fromisoformat(rule["created_at"])
            first = datetime.fromisoformat(times[0]) if times else created
            window = max(timedelta(), min(timedelta(days=days), now - created, created - first))
            before = _side(created - window, created)
            after = _side(created, created + window)
            n1, n2 = before["interactions"], after["interactions"]
            change, significant = None, False
            if min(n1, n2) >= max(min_interactions, 1):
                p1, p2 = before["correction_rate"], after["correction_rate"]
                pooled = (p1 * n1 + p2 * n2) / (n1 + n2)
                error = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
                change = round(p2 - p1, 3)
                significant = abs(p2 - p1) > 1.96 * error
            for side in (before, after):
                if side["correction_rate"] is not None:
                    side["correction_rate"] = round(side["correction_rate"], 3)
            result.append(
                {
                    "rule_id": rule["id"],
                    "rule_text": rule["text"],
                    "created_at": rule["created_at"],
                    "window_days": round(window / timedelta(days=1), 1),
                    "served_sessions": rule["served_sessions"],
                    "before": before,
                    "after": after,
                    "change": change,
                    "significant": significant,
                }
            )
        return result

    # ── Constitution Budget Telemetry ─────────────────────────────────────

    def record_constitution_snapshot(self, user_id: int, rule_count: int, token_count: int) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO constitution_snapshots"
                " (user_id, rule_count, token_count, created_at)"
                " VALUES (?, ?, ?, ?)",
                (user_id, rule_count, token_count, now),
            )

    def get_constitution_budget(self, user_id: int, lookback: int = 20) -> dict[str, Any]:
        """Return the latest constitution size and a recent history for trend display."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT rule_count, token_count, created_at"
                " FROM constitution_snapshots"
                " WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, lookback),
            ).fetchall()
        snapshots = [dict(r) for r in reversed(rows)]  # oldest-first for charting
        if not snapshots:
            return {"rule_count": 0, "token_count": 0, "trend": []}
        latest = snapshots[-1]
        return {
            "rule_count": latest["rule_count"],
            "token_count": latest["token_count"],
            "trend": snapshots,
        }

    # ── Users & Identities ─────────────────────────────────────────────────

    # Fixed IDs for built-in OAuth providers; custom OIDC providers start at 101.
    BUILTIN_PROVIDER_IDS: dict[str, int] = {"github": 1, "google": 2, "entra": 3}

    def add_identity_provider(
        self,
        name: str,
        provider: str,
        client_id: str,
        client_secret: str,
        discovery_url: str | None = None,
        client_secret_id: str | None = None,
    ) -> int:
        """Persist an IdP and return its system-assigned integer id."""
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cols = (
                "(id, name, provider, client_id, client_secret,"
                " discovery_url, client_secret_id, created_at)"
            )
            vals = (name, provider, client_id, client_secret, discovery_url, client_secret_id, now)
            if provider in self.BUILTIN_PROVIDER_IDS:
                idp_id = self.BUILTIN_PROVIDER_IDS[provider]
                conn.execute(
                    f"INSERT OR REPLACE INTO identity_providers {cols}"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (idp_id, *vals),
                )
            else:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 100) FROM identity_providers WHERE id >= 101"
                ).fetchone()
                idp_id = row[0] + 1
                conn.execute(
                    f"INSERT INTO identity_providers {cols} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (idp_id, *vals),
                )
        return idp_id

    def get_identity_providers(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM identity_providers ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def delete_identity_provider(self, idp_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM identity_providers WHERE id=?", (idp_id,))
            return cur.rowcount > 0

    def is_initialized(self) -> dict[str, bool]:
        with self._conn() as conn:
            idp_count = conn.execute("SELECT COUNT(*) FROM identity_providers").fetchone()[0]
            admin_count = conn.execute("SELECT COUNT(*) FROM users WHERE is_admin=1").fetchone()[0]
            return {
                "has_idp": idp_count > 0,
                "has_admin": admin_count > 0,
                "is_ready": idp_count > 0 and admin_count > 0,
            }

    def get_setting(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO system_settings (key, value) VALUES (?, ?)",
                (key, value),
            )

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            return dict(row) if row else None

    def get_user_by_identity(self, provider: str, sub: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT u.* FROM users u JOIN user_identities i ON u.id = i.user_id "
                "WHERE i.provider=? AND i.sub=?",
                (provider, sub),
            ).fetchone()
            return dict(row) if row else None

    def create_user(self, email: str, name: str | None = None, is_admin: bool = False) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            # If this is the very first user, make them admin automatically
            count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if count == 0:
                is_admin = True

            cur = conn.execute(
                "INSERT INTO users (name, email, is_admin, created_at) VALUES (?, ?, ?, ?)",
                (name, email, int(is_admin), now),
            )
            return cur.lastrowid

    def link_identity(self, user_id: int, provider: str, sub: str) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO user_identities (user_id, provider, sub, created_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, provider, sub, now),
            )
            return cur.lastrowid

    def list_users(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
            return [dict(r) for r in rows]

    def delete_user(self, user_id: int) -> bool:
        if self._vs:
            for col in ("notes", "rules", "journal", "episodic"):
                self._vs.delete(col, where={"user_id": user_id})
        with self._conn() as conn:
            # Artifact rows go with the user (ON DELETE CASCADE); their content
            # lives on disk and would otherwise be orphaned there for good.
            artifact_paths = [
                r["path"]
                for r in conn.execute(
                    "SELECT path FROM artifacts WHERE user_id=?", (user_id,)
                ).fetchall()
            ]
            cur = conn.execute("DELETE FROM users WHERE id=?", (user_id,))
            deleted = cur.rowcount > 0
        if deleted:
            for path in artifact_paths:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove artifact file %s", path, exc_info=True)
        return deleted

    def update_user_admin(self, user_id: int, is_admin: bool) -> bool:
        with self._conn() as conn:
            cur = conn.execute("UPDATE users SET is_admin=? WHERE id=?", (int(is_admin), user_id))
            return cur.rowcount > 0

    def list_user_identities(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM user_identities WHERE user_id=?", (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def merge_accounts(self, source_user_id: int, target_user_id: int) -> None:
        """Transfer all data from source_user_id to target_user_id and delete source.

        Performs an atomic transaction to update all user-linked tables.
        """
        if source_user_id == target_user_id:
            return

        with self._conn() as conn:
            # Transfer all data rows
            tables = [
                "user_identities",
                "profile_rules",
                "profile_notes",
                "agents",
                "interactions",
                "friction_events",
                "friction_clusters",
                "inference_log",
                "constitution_snapshots",
                "rule_injections",
                "short_term_memory",
                "episodic_memory",
                "artifacts",
                "vibe_matches",
                "journal_entries",
                "synthesis_config",
            ]

            for table in tables:
                # Handle unique constraint collisions for agents (user_id, name)
                if table == "agents":
                    # Get source agents
                    src_agents = conn.execute(
                        "SELECT id, name, model FROM agents WHERE user_id = ?", (source_user_id,)
                    ).fetchall()
                    for agent in src_agents:
                        # Check if target already has an agent with this name
                        existing = conn.execute(
                            "SELECT id FROM agents WHERE user_id = ? AND name = ?",
                            (target_user_id, agent["name"]),
                        ).fetchone()
                        if existing:
                            # Transfer interactions/events to existing target agent
                            conn.execute(
                                "UPDATE interactions SET agent_id = ? WHERE agent_id = ?",
                                (existing["id"], agent["id"]),
                            )
                            conn.execute(
                                "UPDATE friction_events SET agent_id = ? WHERE agent_id = ?",
                                (existing["id"], agent["id"]),
                            )
                            conn.execute(
                                "UPDATE vibe_matches SET agent_id = ? WHERE agent_id = ?",
                                (existing["id"], agent["id"]),
                            )
                            # Delete the source agent record
                            conn.execute("DELETE FROM agents WHERE id = ?", (agent["id"],))
                        else:
                            # Just reassign the agent to target user
                            conn.execute(
                                "UPDATE agents SET user_id = ? WHERE id = ?",
                                (target_user_id, agent["id"]),
                            )
                # Handle user_identities (provider, sub) collisions
                elif table == "user_identities":
                    # Since (provider, sub) is globally unique across all users,
                    # we can simply reassign all identities of the source user
                    # to the target user. Any collision here would imply the
                    # database is already in an inconsistent state.
                    conn.execute(
                        "UPDATE user_identities SET user_id = ? WHERE user_id = ?",
                        (target_user_id, source_user_id),
                    )
                # Synthesis config is 1:1 user
                elif table == "synthesis_config":
                    existing = conn.execute(
                        "SELECT id FROM synthesis_config WHERE user_id = ?", (target_user_id,)
                    ).fetchone()
                    if existing:
                        conn.execute(
                            "DELETE FROM synthesis_config WHERE user_id = ?", (source_user_id,)
                        )
                    else:
                        conn.execute(
                            "UPDATE synthesis_config SET user_id = ? WHERE user_id = ?",
                            (target_user_id, source_user_id),
                        )
                # Bulk update for simple user_id linked tables
                else:
                    # Use OR IGNORE to handle tables with unique constraints
                    # (e.g. short_term_memory). Any skipped source rows will
                    # be cleaned up by ON DELETE CASCADE.
                    conn.execute(
                        f"UPDATE OR IGNORE {table} SET user_id = ? WHERE user_id = ?",
                        (target_user_id, source_user_id),
                    )

            # The merged account keeps the stronger role. Otherwise merging the
            # only admin into a regular account leaves the instance with no
            # admin at all — and no way to grant one from the dashboard.
            source = conn.execute(
                "SELECT is_admin FROM users WHERE id = ?", (source_user_id,)
            ).fetchone()
            if source and source["is_admin"]:
                conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (target_user_id,))

            # Finally delete the source user
            conn.execute("DELETE FROM users WHERE id = ?", (source_user_id,))

        if self._vs:
            try:
                self._reindex_user_vectors(target_user_id)
                # Every surviving row now carries the target's user_id; whatever
                # is still filed under the removed account has no row behind it.
                for collection in ("notes", "rules", "episodic", "journal"):
                    self._vs.delete(collection, where={"user_id": source_user_id})
            except Exception:
                # The merge itself is committed; a stale index is repaired by
                # the reconcile pass on the next start (_reconcile_vector_indexes
                # re-upserts notes, rules and journal entries, and episodic entries
                # whose indexed owner is wrong, and removes entries without a row).
                logger.exception("Vector reindex after account merge failed")

    def _reindex_user_vectors(self, user_id: int) -> None:
        """Re-upsert every vector entry owned by ``user_id``.

        Vector metadata carries the owner's ``user_id`` and every query filters
        on it, so rows that changed owner (account merge) are invisible to
        semantic search until their metadata is rewritten.
        """
        with self._conn() as conn:
            note_rows = conn.execute(
                "SELECT id, text, category, agent_name FROM profile_notes WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            rule_rows = conn.execute(
                "SELECT id, text, category, scope, project_id FROM profile_rules WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            episodic_rows = conn.execute(
                "SELECT id, session_id, summary FROM episodic_memory WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            j_rows = conn.execute(
                "SELECT id, title, content_md, entry_type, project_id, entry_date, source "
                "FROM journal_entries WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        for r in note_rows:
            self._vs.add(
                "notes",
                str(r["id"]),
                r["text"] or "",
                {
                    "user_id": user_id,
                    "category": r["category"] or "general",
                    "agent_name": r["agent_name"] or "",
                },
            )
        for r in rule_rows:
            self._vs.add(
                "rules",
                str(r["id"]),
                r["text"] or "",
                {
                    "user_id": user_id,
                    "category": r["category"] or "general",
                    "scope": r["scope"] or "global",
                    "project_id": r["project_id"] or "",
                },
            )
        for r in episodic_rows:
            self._vs.add(
                "episodic",
                r["id"],
                r["summary"] or "",
                {"session_id": r["session_id"], "user_id": user_id},
            )
        for r in j_rows:
            row_dict = dict(r)
            row_dict["user_id"] = user_id
            self._vs.add(
                "journal",
                str(r["id"]),
                self._journal_text(r["title"], r["content_md"]),
                self._journal_vector_meta(row_dict),
            )

    def unlink_identity(self, user_id: int, provider: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM user_identities WHERE user_id=? AND provider=?", (user_id, provider)
            )
            return cur.rowcount > 0

    # ── Profile Notes (raw, agent-captured) ────────────────────────────────

    def add_note(
        self,
        user_id: int,
        text: str,
        category: str = "general",
        confidence: float = 1.0,
        source: str = "auto",
        agent_name: str | None = None,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        clean = sanitize_rule(text)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO profile_notes"
                " (user_id, text, category, confidence, source, agent_name, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, clean, category, confidence, source, agent_name, now, now),
            )
            note_id = cur.lastrowid
        if self._vs:
            self._vs.add(
                "notes",
                str(note_id),
                clean,
                {"user_id": user_id, "category": category, "agent_name": agent_name or ""},
            )
        return note_id

    def get_notes(self, user_id: int, category: str | None = None) -> list[dict[str, Any]]:
        """Return a user's notes with their inbox status.

        ``rule_count`` is the number of active rules citing the note. ``status``
        is "dismissed" when the developer set the note aside, else "used" when at
        least one active rule cites it, else "new". Deleting the last citing rule
        therefore puts the note back in the inbox.
        """
        params: list[Any] = [user_id]
        category_clause = ""
        if category:
            category_clause = " AND n.category = ?"
            params.append(category)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT n.*, (SELECT COUNT(*) FROM rule_note_links l"
                " JOIN profile_rules r ON r.id = l.rule_id AND r.archived = 0"
                " WHERE l.note_id = n.id) AS rule_count"
                " FROM profile_notes n WHERE n.user_id = ?"
                + category_clause
                + " ORDER BY n.confidence DESC",
                params,
            ).fetchall()
        notes = [dict(r) for r in rows]
        for note in notes:
            if note["dismissed_at"]:
                note["status"] = "dismissed"
            else:
                note["status"] = "used" if note["rule_count"] else "new"
        return notes

    def set_notes_dismissed(self, user_id: int, note_ids: list[int], dismissed: bool = True) -> int:
        """Set notes aside, or return them to the inbox. Returns the number of notes matched.

        Ids that do not belong to the user are ignored.
        """
        dismissed_at = datetime.now(UTC).isoformat() if dismissed else None
        with self._conn() as conn:
            cur = conn.executemany(
                "UPDATE profile_notes SET dismissed_at = ? WHERE id = ? AND user_id = ?",
                [(dismissed_at, note_id, user_id) for note_id in dict.fromkeys(note_ids)],
            )
            return max(cur.rowcount, 0)

    def get_synthesis_config(self, user_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM synthesis_config WHERE user_id=?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def save_synthesis_config(
        self,
        user_id: int,
        provider: str,
        model: str,
        api_key: str,
        base_url: str | None = None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO synthesis_config "
                "(user_id, provider, model, api_key, base_url) VALUES (?, ?, ?, ?, ?)",
                (user_id, provider, model, api_key, base_url),
            )

    def update_note(
        self,
        user_id: int,
        note_id: int,
        text: str,
        category: str,
        confidence: float,
        agent_name: str | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        clean = sanitize_rule(text)
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE profile_notes"
                " SET text=?, category=?, confidence=?, agent_name=?, updated_at=?"
                " WHERE id=? AND user_id=?",
                (clean, category, confidence, agent_name, now, note_id, user_id),
            )
            ok = cur.rowcount > 0
        if ok and self._vs:
            self._vs.add(
                "notes",
                str(note_id),
                clean,
                {"user_id": user_id, "category": category, "agent_name": agent_name or ""},
            )
        return ok

    def delete_note(self, user_id: int, note_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM profile_notes WHERE id=? AND user_id=?", (note_id, user_id)
            )
            deleted = cur.rowcount > 0
        if deleted and self._vs:
            self._vs.delete("notes", ids=str(note_id))
        return deleted

    def get_notes_semantic(self, user_id: int, query: str, k: int = 5) -> list[dict[str, Any]]:
        """Return notes ranked by semantic similarity. Falls back to recency order."""
        if not self._vs:
            return self.get_notes(user_id)
        ids = self._vs.query("notes", query, k=k, where={"user_id": user_id})
        if not ids:
            return self.get_notes(user_id)
        placeholders = ",".join("?" * len(ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM profile_notes WHERE id IN ({placeholders}) AND user_id=?",
                (*ids, user_id),
            ).fetchall()
        id_order = {id_: i for i, id_ in enumerate(ids)}
        return sorted([dict(r) for r in rows], key=lambda r: id_order.get(str(r["id"]), 999))

    # ── Profile Rules (curated, composed from notes) ───────────────────────

    def add_rule(
        self,
        user_id: int,
        text: str,
        category: str = "general",
        source_note_ids: list[int] | None = None,
        scope: str = "global",
        project_id: str | None = None,
        confidence: float = 0.5,
    ) -> int:
        """Insert a curated rule and link it to its source notes.

        Source note ids are validated to belong to the same user — foreign or
        unknown ids are silently dropped. A note may be cited by multiple
        rules; rule_note_links is the sole source of truth for citations.
        """
        now = datetime.now(UTC).isoformat()
        clean = sanitize_rule(text)
        requested = list(dict.fromkeys(source_note_ids or []))
        with self._conn() as conn:
            valid_note_ids: list[int] = []
            if requested:
                placeholders = ",".join("?" * len(requested))
                rows = conn.execute(
                    f"SELECT id FROM profile_notes WHERE user_id = ? AND id IN ({placeholders})",
                    (user_id, *requested),
                ).fetchall()
                valid_note_ids = [r["id"] for r in rows]
            cur = conn.execute(
                "INSERT INTO profile_rules"
                " (user_id, text, category, scope, project_id, confidence, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, clean, category, scope, project_id, confidence, now, now),
            )
            rule_id = cur.lastrowid
            for note_id in valid_note_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO rule_note_links (rule_id, note_id) VALUES (?, ?)",
                    (rule_id, note_id),
                )
                # Building a rule on a dismissed note takes it back into use.
                conn.execute(
                    "UPDATE profile_notes SET dismissed_at = NULL WHERE id = ?", (note_id,)
                )
        if self._vs:
            self._vs.add(
                "rules",
                str(rule_id),
                clean,
                {
                    "user_id": user_id,
                    "category": category,
                    "scope": scope,
                    "project_id": project_id or "",
                },
            )
        return rule_id

    @staticmethod
    def _scope_filter(
        conn: sqlite3.Connection,
        user_id: int,
        project_context: str | None,
        project_remote: str | None = None,
    ) -> Callable[[sqlite3.Row], bool]:
        """Return a test for whether a rule applies in the given project."""
        if project_context is None:
            return lambda rule: True
        ids = conn.execute(
            "SELECT DISTINCT project_id FROM profile_rules"
            " WHERE user_id = ? AND archived = 0 AND scope = 'project' AND project_id IS NOT NULL",
            (user_id,),
        ).fetchall()
        projects = _matching_projects(
            {r["project_id"] for r in ids}, project_context, project_remote
        )
        return lambda rule: (
            rule["scope"] == "global"
            or (rule["scope"] == "project" and rule["project_id"] in projects)
        )

    def get_rules(
        self,
        user_id: int,
        category: str | None = None,
        project_context: str | None = None,
        project_remote: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return curated rules for a user.

        Without project_context, returns all non-archived rules (backward
        compatible). With project_context, returns global rules plus rules
        whose project_id matches (a git remote URL and a bare repository or
        directory name count as the same project), ordered so project-scoped rules sort first
        (highest specificity). project-scoped rules for a different project
        are excluded.
        ``project_remote`` is the git remote URL when project_context is only the
        directory name; it tells apart repositories that share a name.
        """
        with self._conn() as conn:
            params: list[Any] = [user_id]
            category_clause = ""
            if category:
                category_clause = " AND category = ?"
                params.append(category)

            rows = conn.execute(
                "SELECT * FROM profile_rules WHERE user_id = ? AND archived = 0"
                + category_clause
                + " ORDER BY CASE scope WHEN 'project' THEN 0 WHEN 'agent' THEN 1 ELSE 2 END,"
                " confidence DESC, id DESC",
                params,
            ).fetchall()
            in_scope = self._scope_filter(conn, user_id, project_context, project_remote)
            results: list[dict[str, Any]] = []
            for row in rows:
                if not in_scope(row):
                    continue
                d = dict(row)
                links = conn.execute(
                    "SELECT note_id FROM rule_note_links WHERE rule_id = ? ORDER BY note_id",
                    (d["id"],),
                ).fetchall()
                d["source_note_ids"] = [r["note_id"] for r in links]
                results.append(d)
            return results

    def update_rule(
        self,
        user_id: int,
        rule_id: int,
        text: str,
        category: str,
        scope: str = "global",
        project_id: str | None = None,
        confidence: float | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        clean = sanitize_rule(text)
        with self._conn() as conn:
            if confidence is not None:
                cur = conn.execute(
                    "UPDATE profile_rules SET text=?, category=?, scope=?, project_id=?,"
                    " confidence=?, updated_at=? WHERE id=? AND user_id=?",
                    (clean, category, scope, project_id, confidence, now, rule_id, user_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE profile_rules SET text=?, category=?, scope=?, project_id=?,"
                    " updated_at=? WHERE id=? AND user_id=?",
                    (clean, category, scope, project_id, now, rule_id, user_id),
                )
            ok = cur.rowcount > 0
        if ok and self._vs:
            self._vs.add(
                "rules",
                str(rule_id),
                clean,
                {
                    "user_id": user_id,
                    "category": category,
                    "scope": scope,
                    "project_id": project_id or "",
                },
            )
        return ok

    def _rule_text(self, rule: dict[str, Any]) -> str:
        return rule.get("text", rule.get("rule", ""))

    def _apply_text_similarity(
        self,
        text: str,
        existing: list[dict[str, Any]],
        threshold: float,
        warnings: dict[int, dict[str, Any]],
    ) -> None:
        from difflib import SequenceMatcher

        for rule in existing:
            rule_text = self._rule_text(rule)
            ratio = round(SequenceMatcher(None, text.lower(), rule_text.lower()).ratio(), 2)
            if ratio >= threshold:
                warnings[rule["id"]] = {
                    "type": "duplicate",
                    "rule_id": rule["id"],
                    "rule_text": rule_text,
                    "similarity": ratio,
                }

    def _apply_vector_similarity(
        self,
        text: str,
        user_id: int,
        existing: list[dict[str, Any]],
        threshold: float,
        warnings: dict[int, dict[str, Any]],
    ) -> None:
        if not self._vs:
            return
        scored = self._vs.query_with_scores("rules", text, k=5, where={"user_id": user_id})
        id_to_rule = {rule["id"]: rule for rule in existing}
        for id_str, score in scored:
            try:
                rule_id = int(id_str)
            except ValueError:
                continue
            if score < threshold:
                continue
            existing_score = warnings.get(rule_id, {}).get("similarity", 0.0)
            if score > existing_score:
                rule = id_to_rule.get(rule_id)
                if rule:
                    warnings[rule_id] = {
                        "type": "duplicate",
                        "rule_id": rule_id,
                        "rule_text": self._rule_text(rule),
                        "similarity": score,
                    }

    def validate_rule_candidate(
        self,
        user_id: int,
        text: str,
        duplicate_threshold: float = 0.75,
    ) -> list[dict[str, Any]]:
        """Check a candidate rule text for near-duplicates in the existing corpus.

        Returns a list of warning dicts with keys: type, rule_id, rule_text,
        similarity. Two detection paths run and are merged by rule_id, keeping
        the higher similarity score:

        1. Text similarity (always): difflib SequenceMatcher ratio.
        2. Vector similarity (when ChromaDB is available): semantic similarity.

        Contradiction detection (high similarity + opposing polarity) requires
        LLM support to avoid false positives and is deferred to a future item.
        """
        existing = self.get_rules(user_id)
        if not existing:
            return []

        warnings: dict[int, dict[str, Any]] = {}
        self._apply_text_similarity(text, existing, duplicate_threshold, warnings)
        self._apply_vector_similarity(text, user_id, existing, duplicate_threshold, warnings)
        return sorted(warnings.values(), key=lambda w: w["similarity"], reverse=True)

    def delete_rule(self, user_id: int, rule_id: int) -> bool:
        """Hard-delete a curated rule.

        rule_note_links rows referencing this rule cascade away via FK; the
        underlying notes remain untouched (notes are evidence, rules are
        conclusions — deleting a conclusion does not invalidate the source).
        """
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM profile_rules WHERE id=? AND user_id=?", (rule_id, user_id)
            )
            deleted = cur.rowcount > 0
        if deleted and self._vs:
            self._vs.delete("rules", ids=str(rule_id))
        return deleted

    def archive_rule(self, user_id: int, rule_id: int) -> bool:
        """Soft-delete a curated rule."""
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE profile_rules SET archived=1, updated_at=? WHERE id=? AND user_id=?",
                (now, rule_id, user_id),
            )
            return cur.rowcount > 0

    def get_rules_semantic(
        self,
        user_id: int,
        query: str,
        k: int = 5,
        project_context: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return curated rules ranked by semantic similarity. Falls back to recency."""
        if not self._vs:
            return self.get_rules(user_id, project_context=project_context)
        ids = self._vs.query("rules", query, k=k, where={"user_id": user_id})
        if not ids:
            return self.get_rules(user_id, project_context=project_context)
        placeholders = ",".join("?" * len(ids))
        with self._conn() as conn:
            params: list[Any] = [*ids, user_id]
            rows = conn.execute(
                f"SELECT * FROM profile_rules WHERE id IN ({placeholders}) AND user_id=? "
                "AND archived = 0",
                params,
            ).fetchall()
            in_scope = self._scope_filter(conn, user_id, project_context)
            results: list[dict[str, Any]] = []
            for row in rows:
                if not in_scope(row):
                    continue
                d = dict(row)
                links = conn.execute(
                    "SELECT note_id FROM rule_note_links WHERE rule_id = ? ORDER BY note_id",
                    (d["id"],),
                ).fetchall()
                d["source_note_ids"] = [r["note_id"] for r in links]
                results.append(d)
        id_order = {id_: i for i, id_ in enumerate(ids)}
        return sorted(results, key=lambda r: id_order.get(str(r["id"]), 999))

    # ── Agents ─────────────────────────────────────────────────────────────

    def get_or_create_agent(self, user_id: int, name: str, model: str | None = None) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM agents WHERE user_id=? AND name=?", (user_id, name)
            ).fetchone()
            if row:
                return row["id"]
            cur = conn.execute(
                "INSERT INTO agents (user_id, name, model, created_at) VALUES (?, ?, ?, ?)",
                (user_id, name, model, now),
            )
            return cur.lastrowid

    def list_agents(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM agents WHERE user_id=?", (user_id,)).fetchall()
            ]

    # ── Interactions ───────────────────────────────────────────────────────

    def record_interaction(
        self,
        user_id: int,
        agent_id: int,
        session_id: str,
        prompt_hash: str | None = None,
        response_hash: str | None = None,
        was_corrected: bool = False,
        correction_latency_s: float | None = None,
        friction_score: float = 0.0,
        metadata: dict | None = None,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO interactions"
                " (user_id, agent_id, session_id, prompt_hash, response_hash, was_corrected,"
                "  correction_latency_s, friction_score, metadata, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    agent_id,
                    session_id,
                    prompt_hash,
                    response_hash,
                    int(was_corrected),
                    correction_latency_s,
                    friction_score,
                    json.dumps(metadata) if metadata else None,
                    now,
                ),
            )
            return cur.lastrowid

    def add_friction_event(
        self,
        user_id: int,
        agent_id: int,
        event_type: str,
        description: str | None = None,
        context: dict | None = None,
        interaction_id: int | None = None,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO friction_events"
                " (user_id, agent_id, interaction_id, event_type, description, context, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    agent_id,
                    interaction_id,
                    event_type,
                    description,
                    json.dumps(context) if context else None,
                    now,
                ),
            )
            return cur.lastrowid

    def get_friction_events(
        self, user_id: int, agent_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if agent_id:
                rows = conn.execute(
                    "SELECT fe.*, a.name as agent_name FROM friction_events fe"
                    " JOIN agents a ON a.id = fe.agent_id"
                    " WHERE fe.user_id=? AND fe.agent_id=? ORDER BY fe.created_at DESC LIMIT ?",
                    (user_id, agent_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT fe.*, a.name as agent_name FROM friction_events fe"
                    " JOIN agents a ON a.id = fe.agent_id"
                    " WHERE fe.user_id=? ORDER BY fe.created_at DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    # ── Friction Clustering ────────────────────────────────────────────────

    def get_friction_clusters(self, user_id: int) -> list[dict[str, Any]]:
        """Return cached friction clusters for this user, newest first."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM friction_clusters WHERE user_id = ?"
                " ORDER BY computed_at DESC, id ASC",
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def save_friction_clusters(self, user_id: int, clusters: list[dict[str, Any]]) -> None:
        """Atomically replace all cached clusters for this user."""
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("DELETE FROM friction_clusters WHERE user_id = ?", (user_id,))
            for c in clusters:
                conn.execute(
                    "INSERT INTO friction_clusters"
                    " (user_id, label, summary, size, event_ids,"
                    " event_count_at_compute, computed_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        user_id,
                        c["label"],
                        c["summary"],
                        c["size"],
                        json.dumps(c.get("event_ids", [])),
                        c.get("event_count_at_compute", 0),
                        now,
                    ),
                )

    # ── Inference (Semantic Rule Inference) ───────────────────────────────

    def get_all_user_ids(self) -> list[int]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id FROM users").fetchall()
        return [r[0] for r in rows]

    def get_uninferred_friction_events(self, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
        """Return correction friction events not yet processed by the inference engine."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT fe.*, a.name as agent_name FROM friction_events fe"
                " JOIN agents a ON a.id = fe.agent_id"
                " LEFT JOIN inference_log il ON il.friction_event_id = fe.id"
                " WHERE fe.user_id = ? AND fe.event_type = 'correction' AND il.id IS NULL"
                " ORDER BY fe.created_at ASC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_event_inferred(
        self, user_id: int, friction_event_id: int, note_id: int | None
    ) -> None:
        """Record that a friction event has been processed by the inference engine.

        ``note_id`` is the note it produced, or None when the model's output was
        unusable — the event is still consumed so it is not retried forever.
        """
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO inference_log"
                " (user_id, friction_event_id, note_id, created_at) VALUES (?, ?, ?, ?)",
                (user_id, friction_event_id, note_id, now),
            )

    # ── Export ────────────────────────────────────────────────────────────

    def export_interactions(self, user_id: int, since: str | None = None) -> list[dict[str, Any]]:
        """Return all interactions for a user (with agent name), newest first.

        Joins the agents table to surface a human-readable agent_name alongside
        the raw interaction record. Pass `since` (ISO-8601 timestamp) to only
        return interactions created at or after that time — useful for
        incremental exports.

        Prompt and response are stored only as hashes on the interactions table,
        so this export does not leak raw prompt/response text.
        """
        sql = (
            "SELECT i.id, a.name AS agent_name, i.session_id, i.was_corrected,"
            " i.correction_latency_s, i.friction_score, i.prompt_hash,"
            " i.response_hash, i.metadata, i.created_at"
            " FROM interactions i"
            " LEFT JOIN agents a ON a.id = i.agent_id"
            " WHERE i.user_id = ?"
        )
        params: list[Any] = [user_id]
        if since is not None:
            sql += " AND i.created_at >= ?"
            params.append(since)
        sql += " ORDER BY i.created_at DESC"
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ── Vibe Telemetry ────────────────────────────────────────────────────

    def get_best_sessions(self, user_id: int, limit: int = 5) -> list[dict[str, Any]]:
        """Return the top low-friction sessions for this user.

        Ranks sessions by ascending avg friction_score, breaking ties by
        descending interaction count so longer zero-friction sessions rank first.
        Only includes sessions where every interaction was uncorrected.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT session_id,
                       COUNT(*) AS interaction_count,
                       ROUND(AVG(friction_score), 4) AS avg_friction
                FROM interactions
                WHERE user_id = ?
                GROUP BY session_id
                HAVING SUM(was_corrected) = 0
                ORDER BY avg_friction ASC, interaction_count DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_session_id(self, user_id: int) -> str | None:
        """Return the session_id of the most recent interaction for this user, or None."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT session_id FROM interactions WHERE user_id = ?"
                " ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return row[0] if row else None

    def get_session_telemetry(
        self, user_id: int, session_id: str, window: int = 10
    ) -> dict[str, Any]:
        """Return rolling telemetry for a session: alignment score, trend, and corrective hints."""
        with self._conn() as conn:
            interactions = conn.execute(
                "SELECT was_corrected, friction_score FROM interactions"
                " WHERE user_id = ? AND session_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, session_id, window),
            ).fetchall()
            hints_rows = conn.execute(
                "SELECT fe.description FROM friction_events fe"
                " JOIN interactions i ON i.id = fe.interaction_id"
                " WHERE fe.user_id = ? AND i.session_id = ?"
                " ORDER BY fe.created_at DESC LIMIT 3",
                (user_id, session_id),
            ).fetchall()
            snapshot_row = conn.execute(
                "SELECT rule_count, token_count FROM constitution_snapshots"
                " WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            constitution_rule_count = snapshot_row["rule_count"] if snapshot_row else 0
            constitution_token_count = snapshot_row["token_count"] if snapshot_row else 0

        interactions = [dict(r) for r in interactions]
        if not interactions:
            return {
                "session_id": session_id,
                "alignment_score": 100.0,
                "friction_trend": "stable",
                "recent_corrections": 0,
                "window_interactions": 0,
                "corrective_hints": [],
                "constitution_rule_count": constitution_rule_count,
                "constitution_token_count": constitution_token_count,
            }

        total = len(interactions)
        corrected = sum(1 for i in interactions if i["was_corrected"])
        alignment_score = round((1.0 - corrected / total) * 100.0, 1)

        # Compare avg friction of recent half vs older half to derive trend.
        # List is newest-first, so [:mid] is recent, [mid:] is older.
        mid = total // 2
        if mid >= 1 and total >= 4:
            recent_avg = sum(i["friction_score"] for i in interactions[:mid]) / mid
            older_avg = sum(i["friction_score"] for i in interactions[mid:]) / (total - mid)
            if recent_avg < older_avg - 0.05:
                trend = "improving"
            elif recent_avg > older_avg + 0.05:
                trend = "worsening"
            else:
                trend = "stable"
        else:
            trend = "stable"

        corrective_hints = [r[0] for r in hints_rows if r[0]]
        return {
            "session_id": session_id,
            "alignment_score": alignment_score,
            "friction_trend": trend,
            "recent_corrections": corrected,
            "window_interactions": total,
            "corrective_hints": corrective_hints,
            "constitution_rule_count": constitution_rule_count,
            "constitution_token_count": constitution_token_count,
        }

    # ── Vibe Matches (Positive Reinforcement) ─────────────────────────────

    def add_vibe_match(
        self, user_id: int, agent_id: int, interaction_id: int, response_length: int
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO vibe_matches"
                " (user_id, agent_id, interaction_id, response_length, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (user_id, agent_id, interaction_id, response_length, now),
            )
            return cur.lastrowid

    def get_vibe_matches(
        self, user_id: int, agent_id: int | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if agent_id is not None:
                rows = conn.execute(
                    "SELECT vm.*, a.name as agent_name FROM vibe_matches vm"
                    " JOIN agents a ON a.id = vm.agent_id"
                    " WHERE vm.user_id=? AND vm.agent_id=?"
                    " ORDER BY vm.created_at DESC LIMIT ?",
                    (user_id, agent_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT vm.*, a.name as agent_name FROM vibe_matches vm"
                    " JOIN agents a ON a.id = vm.agent_id"
                    " WHERE vm.user_id=? ORDER BY vm.created_at DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    def boost_rule_confidence(self, user_id: int, delta: float = 0.05) -> int:
        """Increment confidence on all active rules for the user, capped at 1.0.

        Returns the number of rules updated.
        """
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE profile_rules"
                " SET confidence = MIN(1.0, confidence + ?), updated_at = ?"
                " WHERE user_id = ? AND archived = 0 AND confidence < 1.0",
                (delta, datetime.now(UTC).isoformat(), user_id),
            )
            return cur.rowcount

    # ── Summarizer queries ─────────────────────────────────────────────────

    def get_unsummarized_sessions(self, min_interactions: int = 3) -> list[tuple[int, str]]:
        """Return (user_id, session_id) pairs that have unsummarized interactions."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT i.user_id, i.session_id
                FROM interactions i
                LEFT JOIN (
                    SELECT user_id, session_id, MAX(created_at) AS last_at
                    FROM episodic_memory
                    WHERE event_type = 'interaction_summary'
                    GROUP BY user_id, session_id
                ) e ON e.user_id = i.user_id AND e.session_id = i.session_id
                WHERE e.last_at IS NULL OR i.created_at > e.last_at
                GROUP BY i.user_id, i.session_id
                HAVING COUNT(*) >= ?
                """,
                (min_interactions,),
            ).fetchall()
            return [(r["user_id"], r["session_id"]) for r in rows]

    def get_session_data_for_summary(self, user_id: int, session_id: str) -> dict[str, Any]:
        """Return interactions and friction events not yet covered by a summary."""
        with self._conn() as conn:
            last_summary_at = conn.execute(
                "SELECT COALESCE(MAX(created_at), '1970-01-01') FROM episodic_memory"
                " WHERE user_id=? AND session_id=? AND event_type='interaction_summary'",
                (user_id, session_id),
            ).fetchone()[0]

            interactions = conn.execute(
                """
                SELECT i.id, i.was_corrected, i.correction_latency_s,
                       i.friction_score, i.metadata, i.created_at,
                       a.name AS agent_name, a.model
                FROM interactions i
                JOIN agents a ON a.id = i.agent_id
                WHERE i.user_id=? AND i.session_id=? AND i.created_at > ?
                ORDER BY i.created_at ASC
                """,
                (user_id, session_id, last_summary_at),
            ).fetchall()

            interaction_ids = [r["id"] for r in interactions]
            friction_events: list = []
            if interaction_ids:
                placeholders = ",".join("?" * len(interaction_ids))
                friction_events = conn.execute(
                    f"SELECT event_type, description, created_at"
                    f" FROM friction_events WHERE interaction_id IN ({placeholders})"
                    f" ORDER BY created_at ASC",
                    interaction_ids,
                ).fetchall()

            return {
                "session_id": session_id,
                "interactions": [dict(r) for r in interactions],
                "friction_events": [dict(r) for r in friction_events],
            }

    # ── Analytics queries ──────────────────────────────────────────────────

    def get_agent_stats(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    a.id,
                    a.name,
                    a.model,
                    COUNT(i.id) AS total_interactions,
                    SUM(i.was_corrected) AS corrections,
                    CASE WHEN COUNT(i.id) > 0
                         THEN ROUND(100.0 * SUM(i.was_corrected) / COUNT(i.id), 1)
                         ELSE 0 END AS correction_rate_pct,
                    ROUND(AVG(CASE WHEN i.correction_latency_s IS NOT NULL
                                   THEN i.correction_latency_s END), 2) AS avg_correction_latency_s,
                    ROUND(AVG(i.friction_score), 3) AS avg_friction_score,
                    COUNT(DISTINCT i.session_id) AS sessions
                FROM agents a
                LEFT JOIN interactions i ON i.agent_id = a.id AND i.user_id = a.user_id
                WHERE a.user_id = ?
                GROUP BY a.id
                ORDER BY correction_rate_pct ASC
            """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Developer analytics ────────────────────────────────────────────────

    def developer_summary(self, user_id: int) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) as total_interactions,
                    ROUND(CAST(SUM(was_corrected) AS REAL)
                          / NULLIF(COUNT(*), 0), 3) as correction_rate,
                    ROUND(AVG(friction_score), 3) as avg_friction
                FROM interactions WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            total_rules = conn.execute(
                "SELECT COUNT(*) FROM profile_notes WHERE user_id=?", (user_id,)
            ).fetchone()[0]
        d = dict(row)
        d["total_rules"] = total_rules
        return d

    def developer_trend(self, user_id: int, days: int = 30) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    date(created_at) as day,
                    COUNT(*) as total,
                    SUM(was_corrected) as corrected,
                    ROUND(CAST(SUM(was_corrected) AS REAL) / COUNT(*), 3) as rate
                FROM interactions
                WHERE user_id = ? AND created_at >= datetime('now', ? || ' days')
                GROUP BY date(created_at)
                ORDER BY day ASC
                """,
                (user_id, f"-{days}"),
            ).fetchall()
            return [dict(r) for r in rows]

    def developer_friction_by_agent(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    a.name as agent,
                    COUNT(i.id) as total,
                    ROUND(AVG(i.friction_score), 3) as avg_friction,
                    ROUND(CAST(SUM(i.was_corrected) AS REAL) / COUNT(*), 3) as correction_rate
                FROM interactions i
                JOIN agents a ON i.agent_id = a.id
                WHERE i.user_id = ?
                GROUP BY a.id, a.name
                ORDER BY avg_friction DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def developer_rule_accumulation(self, user_id: int, weeks: int = 12) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    strftime('%Y-W%W', created_at) as week,
                    category,
                    COUNT(*) as count
                FROM profile_notes
                WHERE user_id = ? AND created_at >= datetime('now', ? || ' days')
                GROUP BY week, category
                ORDER BY week ASC, category ASC
                """,
                (user_id, f"-{weeks * 7}"),
            ).fetchall()
            return [dict(r) for r in rows]

    _LATENCY_BUCKETS = ["0-10s", "10-30s", "30-60s", "60-120s", "120s+"]

    def developer_latency_distribution(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    CASE
                        WHEN correction_latency_s < 10  THEN '0-10s'
                        WHEN correction_latency_s < 30  THEN '10-30s'
                        WHEN correction_latency_s < 60  THEN '30-60s'
                        WHEN correction_latency_s < 120 THEN '60-120s'
                        ELSE '120s+'
                    END as bucket,
                    COUNT(*) as count
                FROM interactions
                WHERE user_id = ? AND was_corrected = 1 AND correction_latency_s IS NOT NULL
                GROUP BY bucket
                """,
                (user_id,),
            ).fetchall()
        data = {r["bucket"]: r["count"] for r in rows}
        return [{"bucket": b, "count": data.get(b, 0)} for b in self._LATENCY_BUCKETS]

    def developer_rule_confidence(self, user_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    category,
                    COUNT(*) as rules,
                    ROUND(AVG(confidence), 2) as avg_confidence,
                    SUM(CASE WHEN confidence < 0.4 THEN 1 ELSE 0 END) as low,
                    SUM(CASE WHEN confidence >= 0.4 AND confidence < 0.75
                             THEN 1 ELSE 0 END) as medium,
                    SUM(CASE WHEN confidence >= 0.75 THEN 1 ELSE 0 END) as high
                FROM profile_notes
                WHERE user_id = ?
                GROUP BY category
                ORDER BY rules DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Short-term memory ──────────────────────────────────────────────────

    def stm_set(
        self, session_id: str, user_id: int, key: str, value: str, ttl_seconds: int = 3600
    ) -> str:
        now = datetime.now(UTC)
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
        entry_id = str(uuid.uuid4())
        with self._conn() as conn:
            # Expired rows are otherwise only removed when their exact key is
            # read again, so abandoned sessions would accumulate forever.
            conn.execute("DELETE FROM short_term_memory WHERE expires_at <= ?", (now.isoformat(),))
            conn.execute(
                "INSERT OR REPLACE INTO short_term_memory"
                " (id, session_id, user_id, key, value, expires_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry_id, session_id, user_id, key, value, expires_at, now.isoformat()),
            )
        return entry_id

    def stm_get(self, session_id: str, user_id: int, key: str) -> str | None:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value, expires_at FROM short_term_memory"
                " WHERE session_id=? AND user_id=? AND key=?",
                (session_id, user_id, key),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] <= now:
                conn.execute(
                    "DELETE FROM short_term_memory WHERE session_id=? AND user_id=? AND key=?",
                    (session_id, user_id, key),
                )
                return None
            return row["value"]

    def stm_delete(self, session_id: str, user_id: int, key: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM short_term_memory WHERE session_id=? AND user_id=? AND key=?",
                (session_id, user_id, key),
            )
            return cur.rowcount > 0

    def stm_purge_expired(self) -> int:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM short_term_memory WHERE expires_at <= ?", (now,))
            return cur.rowcount

    # ── Episodic memory ────────────────────────────────────────────────────

    def episodic_add(
        self,
        session_id: str,
        user_id: int,
        event_type: str,
        summary: str,
        context: dict | None = None,
    ) -> str:
        now = datetime.now(UTC).isoformat()
        entry_id = str(uuid.uuid4())
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO episodic_memory"
                " (id, session_id, user_id, event_type, summary, context_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    session_id,
                    user_id,
                    event_type,
                    summary,
                    json.dumps(context) if context else None,
                    now,
                ),
            )
        if self._vs:
            self._vs.add(
                "episodic",
                entry_id,
                summary,
                {"session_id": session_id, "user_id": user_id},
            )
        return entry_id

    def episodic_get_semantic(
        self, session_id: str, user_id: int, query: str, k: int = 20
    ) -> list[dict[str, Any]]:
        """Return episodic entries ranked by semantic similarity. Falls back to recency order."""
        if not self._vs:
            return self.episodic_get(session_id, user_id, limit=k)
        ids = self._vs.query(
            "episodic",
            query,
            k=k,
            where={"$and": [{"session_id": session_id}, {"user_id": user_id}]},
        )
        if not ids:
            return self.episodic_get(session_id, user_id, limit=k)
        placeholders = ",".join("?" * len(ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM episodic_memory"
                f" WHERE id IN ({placeholders}) AND session_id=? AND user_id=?",
                (*ids, session_id, user_id),
            ).fetchall()
        id_order = {id_: i for i, id_ in enumerate(ids)}
        return sorted([dict(r) for r in rows], key=lambda r: id_order.get(r["id"], 999))

    def episodic_get(self, session_id: str, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM episodic_memory"
                " WHERE session_id=? AND user_id=? ORDER BY created_at DESC LIMIT ?",
                (session_id, user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def episodic_delete_session(self, session_id: str, user_id: int) -> int:
        if self._vs:
            self._vs.delete(
                "episodic", where={"$and": [{"session_id": session_id}, {"user_id": user_id}]}
            )
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM episodic_memory WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            )
            return cur.rowcount

    def episodic_sessions_above_threshold(
        self, threshold: int, user_id: int | None = None
    ) -> list[tuple[int, str]]:
        """Return (user_id, session_id) pairs whose episodic entry count exceeds threshold."""
        with self._conn() as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT user_id, session_id FROM episodic_memory"
                    " WHERE user_id=?"
                    " GROUP BY user_id, session_id HAVING COUNT(*) > ?",
                    (user_id, threshold),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT user_id, session_id FROM episodic_memory"
                    " GROUP BY user_id, session_id HAVING COUNT(*) > ?",
                    (threshold,),
                ).fetchall()
            return [(r["user_id"], r["session_id"]) for r in rows]

    def episodic_get_oldest(
        self, session_id: str, user_id: int, limit: int
    ) -> list[dict[str, Any]]:
        """Return the oldest `limit` episodic entries for a session (ascending by created_at)."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM episodic_memory"
                " WHERE session_id=? AND user_id=?"
                " ORDER BY created_at ASC LIMIT ?",
                (session_id, user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def episodic_delete_batch(self, entry_ids: list[str]) -> int:
        """Delete episodic entries by ID. Returns count deleted."""
        if not entry_ids:
            return 0
        if self._vs:
            self._vs.delete("episodic", ids=entry_ids)
        placeholders = ",".join("?" * len(entry_ids))
        with self._conn() as conn:
            cur = conn.execute(
                f"DELETE FROM episodic_memory WHERE id IN ({placeholders})", entry_ids
            )
            return cur.rowcount

    def episodic_count(self, session_id: str, user_id: int) -> int:
        """Return the total number of episodic entries for a session."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM episodic_memory WHERE session_id=? AND user_id=?",
                (session_id, user_id),
            ).fetchone()[0]

    def episodic_compact(
        self,
        session_id: str,
        user_id: int,
        summary: str,
        context: dict | None,
        entry_ids_to_delete: list[str],
    ) -> str:
        """Atomically insert a compacted_summary entry and delete the source entries."""
        now = datetime.now(UTC).isoformat()
        entry_id = str(uuid.uuid4())
        placeholders = ",".join("?" * len(entry_ids_to_delete))
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO episodic_memory"
                " (id, session_id, user_id, event_type, summary, context_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    session_id,
                    user_id,
                    "compacted_summary",
                    summary,
                    json.dumps(context) if context else None,
                    now,
                ),
            )
            conn.execute(
                f"DELETE FROM episodic_memory WHERE id IN ({placeholders})",
                entry_ids_to_delete,
            )
        if self._vs:
            self._vs.add(
                "episodic",
                entry_id,
                summary,
                {"session_id": session_id, "user_id": user_id},
            )
            self._vs.delete("episodic", ids=entry_ids_to_delete)
        return entry_id

    # ── Artifacts ──────────────────────────────────────────────────────────

    def artifact_store(
        self,
        user_id: int,
        content: str,
        artifact_type: str,
        session_id: str | None = None,
        compiled_view: str | None = None,
    ) -> dict[str, Any]:
        """Write artifact content to disk and register it in the DB. Returns artifact row."""
        artifact_id = str(uuid.uuid4())
        artifacts_dir = self.db_path.parent / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        path = artifacts_dir / artifact_id
        path.write_text(content, encoding="utf-8")
        size_bytes = path.stat().st_size
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO artifacts"
                " (id, session_id, user_id, type, path, size_bytes,"
                "  compiled_view, compiled_view_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    artifact_id,
                    session_id,
                    user_id,
                    artifact_type,
                    str(path),
                    size_bytes,
                    compiled_view,
                    now if compiled_view else None,
                    now,
                ),
            )
        return {
            "id": artifact_id,
            "session_id": session_id,
            "user_id": user_id,
            "type": artifact_type,
            "path": str(path),
            "size_bytes": size_bytes,
            "compiled_view": compiled_view,
            "created_at": now,
        }

    def artifact_get(self, user_id: int, artifact_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id=? AND user_id=?", (artifact_id, user_id)
            ).fetchone()
            return dict(row) if row else None

    def artifact_list(self, user_id: int, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM artifacts WHERE user_id=? AND session_id=?"
                    " ORDER BY created_at DESC",
                    (user_id, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM artifacts WHERE user_id=? ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def artifact_set_compiled_view(self, artifact_id: str, view_text: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE artifacts SET compiled_view=?, compiled_view_at=? WHERE id=?",
                (view_text, now, artifact_id),
            )

    def artifact_delete(self, user_id: int, artifact_id: str) -> bool:
        artifact = self.artifact_get(user_id, artifact_id)
        if not artifact:
            return False
        path = Path(artifact["path"])
        path.unlink(missing_ok=True)
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM artifacts WHERE id=? AND user_id=?", (artifact_id, user_id)
            )
            return cur.rowcount > 0

    # ── Developer & Work Journal ──────────────────────────────────────────

    JOURNAL_ENTRY_TYPES = ("daily_digest", "decision", "reflection", "note")
    JOURNAL_SOURCES = ("manual", "agent", "synthesizer")

    @staticmethod
    def _journal_text(title: str, content_md: str) -> str:
        return f"{title}\n\n{content_md}".strip()

    @staticmethod
    def _journal_vector_meta(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "user_id": row["user_id"],
            "entry_type": row["entry_type"],
            "source": row.get("source") or "manual",
            "project_id": row.get("project_id") or "",
            "entry_date": row.get("entry_date") or "",
        }

    @staticmethod
    def _normalize_tags(tags: list[str] | str | None) -> str | None:
        if tags is None:
            return None
        if isinstance(tags, str):
            parts = [t.strip() for t in tags.split(",")]
        else:
            parts = [str(t).strip() for t in tags]
        cleaned = [t for t in parts if t]
        return json.dumps(cleaned) if cleaned else None

    @staticmethod
    def _journal_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        raw = d.get("tags")
        tags: list[str] = []
        if raw:
            try:
                parsed = json.loads(raw)
                tags = [str(t) for t in parsed] if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                tags = [t.strip() for t in raw.split(",") if t.strip()]
        d["tags"] = tags
        return d

    def journal_add(
        self,
        user_id: int,
        title: str,
        content_md: str,
        entry_type: str = "note",
        source: str = "manual",
        entry_date: str | None = None,
        project_id: str | None = None,
        tags: list[str] | str | None = None,
        friction_summary: str | None = None,
    ) -> int:
        if entry_type not in self.JOURNAL_ENTRY_TYPES:
            raise ValueError(f"Invalid journal entry_type: {entry_type!r}")
        if source not in self.JOURNAL_SOURCES:
            raise ValueError(f"Invalid journal source: {source!r}")
        now = datetime.now(UTC)
        day = entry_date or now.date().isoformat()
        clean_title = sanitize_rule(title)
        clean_content = sanitize_rule(content_md)
        clean_project = sanitize_rule(project_id) if project_id else None
        if not clean_title:
            raise ValueError("Journal title must not be empty")
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO journal_entries"
                " (user_id, entry_date, title, content_md, entry_type, source, project_id,"
                "  tags, friction_summary, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    day,
                    clean_title,
                    clean_content,
                    entry_type,
                    source,
                    clean_project or None,
                    self._normalize_tags(tags),
                    friction_summary,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            entry_id = cur.lastrowid
        if self._vs:
            self._vs.add(
                "journal",
                str(entry_id),
                self._journal_text(clean_title, clean_content),
                self._journal_vector_meta(
                    {
                        "user_id": user_id,
                        "entry_type": entry_type,
                        "source": source,
                        "project_id": clean_project,
                        "entry_date": day,
                    }
                ),
            )
        return entry_id

    def journal_get(self, user_id: int, entry_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM journal_entries WHERE id=? AND user_id=?", (entry_id, user_id)
            ).fetchone()
            return self._journal_row(row) if row else None

    def journal_list(
        self,
        user_id: int,
        from_date: str | None = None,
        to_date: str | None = None,
        project_id: str | None = None,
        entry_type: str | None = None,
        source: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List journal entries newest first. All filters are optional."""
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if from_date:
            clauses.append("entry_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("entry_date <= ?")
            params.append(to_date)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if entry_type and entry_type != "all":
            clauses.append("entry_type = ?")
            params.append(entry_type)
        if source:
            clauses.append("source = ?")
            params.append(source)
        params.append(max(1, min(int(limit), 500)))
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM journal_entries WHERE "
                + " AND ".join(clauses)
                + " ORDER BY entry_date DESC, created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._journal_row(r) for r in rows]

    def _build_journal_update_fields(
        self,
        title: str | None,
        content_md: str | None,
        entry_type: str | None,
        entry_date: str | None,
        project_id: str | None,
        tags: list[str] | str | None,
        friction_summary: str | None,
        clear_project: bool,
        clear_friction: bool,
        source: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        sets: list[str] = []
        params: list[Any] = []
        if title is not None:
            clean_title = sanitize_rule(title)
            if not clean_title:
                raise ValueError("Journal title must not be empty")
            sets.append("title=?")
            params.append(clean_title)
        if content_md is not None:
            sets.append("content_md=?")
            params.append(sanitize_rule(content_md))
        if entry_type is not None:
            sets.append("entry_type=?")
            params.append(entry_type)
        if entry_date is not None:
            sets.append("entry_date=?")
            params.append(entry_date)
        if clear_project:
            sets.append("project_id=NULL")
        elif project_id is not None:
            sets.append("project_id=?")
            clean_proj = sanitize_rule(project_id) if project_id else None
            params.append(clean_proj or None)
        if tags is not None:
            sets.append("tags=?")
            params.append(self._normalize_tags(tags))
        if clear_friction:
            sets.append("friction_summary=NULL")
        elif friction_summary is not None:
            sets.append("friction_summary=?")
            params.append(friction_summary)
        if source is not None:
            if source not in self.JOURNAL_SOURCES:
                raise ValueError(f"Invalid journal source: {source!r}")
            sets.append("source=?")
            params.append(source)
        return sets, params

    def journal_update(
        self,
        user_id: int,
        entry_id: int,
        title: str | None = None,
        content_md: str | None = None,
        entry_type: str | None = None,
        entry_date: str | None = None,
        project_id: str | None = None,
        tags: list[str] | str | None = None,
        friction_summary: str | None = None,
        clear_project: bool = False,
        clear_friction: bool = False,
        source: str | None = None,
    ) -> bool:
        """Partial update. Only supplied fields change; returns False when not found."""
        if entry_type is not None and entry_type not in self.JOURNAL_ENTRY_TYPES:
            raise ValueError(f"Invalid journal entry_type: {entry_type!r}")
        sets, params = self._build_journal_update_fields(
            title,
            content_md,
            entry_type,
            entry_date,
            project_id,
            tags,
            friction_summary,
            clear_project,
            clear_friction,
            source=source,
        )
        sets.append("updated_at=?")
        params.append(datetime.now(UTC).isoformat())
        params.extend([entry_id, user_id])
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE journal_entries SET " + ", ".join(sets) + " WHERE id=? AND user_id=?",
                params,
            )
            ok = cur.rowcount > 0
        if ok and self._vs:
            entry = self.journal_get(user_id, entry_id)
            if entry:
                self._vs.add(
                    "journal",
                    str(entry_id),
                    self._journal_text(entry["title"], entry["content_md"]),
                    self._journal_vector_meta(entry),
                )
        return ok

    def journal_delete(self, user_id: int, entry_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM journal_entries WHERE id=? AND user_id=?", (entry_id, user_id)
            )
            deleted = cur.rowcount > 0
        if deleted and self._vs:
            self._vs.delete("journal", ids=str(entry_id))
        return deleted

    def _journal_recall_vector(
        self,
        user_id: int,
        query: str,
        from_date: str,
        project_id: str | None,
        type_filter: str | None,
        k: int,
    ) -> list[dict[str, Any]]:
        with self._conn() as conn:
            query_sql = (
                "SELECT id FROM journal_entries"
                " WHERE user_id=? AND entry_date >= ? AND source != 'agent'"
            )
            params: list[Any] = [user_id, from_date]
            if project_id:
                query_sql += " AND project_id=?"
                params.append(project_id)
            if type_filter:
                query_sql += " AND entry_type=?"
                params.append(type_filter)
            eligible_rows = conn.execute(query_sql, params).fetchall()

        if not eligible_rows:
            return []

        eligible_ids = [str(r[0]) for r in eligible_rows]
        ids = self._vs.query("journal", query, k=k, ids=eligible_ids)
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM journal_entries WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        id_order = {id_: i for i, id_ in enumerate(ids)}
        ranked = sorted(
            (self._journal_row(r) for r in rows),
            key=lambda r: id_order.get(str(r["id"]), 999),
        )
        return ranked[:k]

    def _journal_recall_lexical(
        self,
        user_id: int,
        query: str,
        from_date: str,
        project_id: str | None,
        type_filter: str | None,
        k: int,
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?", "entry_date >= ?", "source != 'agent'"]
        params: list[Any] = [user_id, from_date]
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if type_filter:
            clauses.append("entry_type = ?")
            params.append(type_filter)
        terms = [t.lower() for t in query.split() if len(t) >= 3][:8]
        if terms:
            term_clauses = []
            for t in terms:
                term_clauses.append(
                    "(lower(title) LIKE ? OR lower(content_md) LIKE ?"
                    " OR lower(COALESCE(tags, '')) LIKE ?)"
                )
                params.extend([f"%{t}%"] * 3)
            clauses.append("(" + " OR ".join(term_clauses) + ")")
        params.append(k)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM journal_entries WHERE "
                + " AND ".join(clauses)
                + " ORDER BY entry_date DESC, created_at DESC LIMIT ?",
                params,
            ).fetchall()
            results = [self._journal_row(r) for r in rows]
        if results or not terms:
            return results
        return self._journal_recall_lexical(
            user_id,
            "",
            from_date=from_date,
            project_id=project_id,
            type_filter=type_filter,
            k=k,
        )

    def journal_recall(
        self,
        user_id: int,
        query: str = "",
        days_back: int = 7,
        project_id: str | None = None,
        entry_type: str | None = None,
        k: int = 3,
    ) -> list[dict[str, Any]]:
        """Agent read path: return up to k relevant entries within the date window.

        Uses ChromaDB when a vector store is attached; otherwise falls back to
        lexical term matching over title/content/tags, ordered newest first.
        An empty query returns the most recent entries in the window.
        """
        days_back = max(1, int(days_back))
        from_date = (datetime.now(UTC).date() - timedelta(days=days_back)).isoformat()
        type_filter = None if entry_type in (None, "", "all") else entry_type
        if self._vs and query.strip():
            ranked = self._journal_recall_vector(
                user_id, query, from_date, project_id, type_filter, k
            )
            if ranked:
                return ranked
        return self._journal_recall_lexical(user_id, query, from_date, project_id, type_filter, k)
