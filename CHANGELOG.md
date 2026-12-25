# Changelog

All notable changes and shipped roadmap phases for JFYI (Just For Your Information) are documented in this file.
For planned future work and architectural phases, see [`ROADMAP.md`](ROADMAP.md).

---

## [v2.20.0] — From observations to rules: curation flow, correction content, rule delivery and rule impact

**Upgrade notes:** this release contains schema migration v18 (`profile_notes.dismissed_at`), which runs at start-up. Claude Code plugin users should update the plugin to 0.1.5.

### Curation flow

- **Notes Inbox empties as you work**: every note has a status, *new*, *used* (cited by at least one active rule) or *dismissed*. The inbox opens on new notes, and the nav badge and Overview count only those. Notes can be dismissed and restored, one at a time or in bulk, without deleting the evidence. *Used* is derived from `rule_note_links`, so notes already behind a rule are marked at once, and deleting a note's last rule returns it to the inbox. New endpoint `POST /api/profile/notes/dismiss`; `GET /api/profile/notes` returns `status` and `rule_count`.
- **Schema migration v18**: `profile_notes.dismissed_at`.
- **Synthesized rules are reviewed one by one**: each proposal can be accepted, reworded, recategorised or left out before saving. The model now sees the existing rules and is told not to repeat them; proposals that still resemble one are flagged and start unticked. An empty result is reported as "nothing new" instead of an error.
- **Synthesized rules keep the confidence shown in the preview**: it was discarded on save and every rule started at 50%.
- **Compose into rule** starts from the note's own text when a single note is selected, and *Promote* is available on every note, not only inferred ones.

### Correction content

- **Corrections record what was corrected**: `record_interaction` takes `correction_summary`, one or two sentences on what the developer changed and why. It becomes the friction event's description, so the activity feed, clustering, session summaries and inferred notes work from content instead of "Output corrected after 3.0s". It implies `was_corrected` when that is left out. A summary that contains a credential is rejected, as in `add_profile_note`.
- **`record_interaction` no longer needs the prompt and the response**: both are optional, since only a hash was ever stored. The description now asks agents to call it when the developer's reply shows the outcome, not right after generating. An accepted output without a `response` counts as a vibe match.
- **Inference engine skips corrections without a summary**: they are marked processed without calling the model, which could only guess. This includes events recorded before the upgrade. One-off and project-specific corrections produce no note.
- **DLP redacts a private key that is cut off before its END line**, not only complete ones.
- **Claude Code plugin 0.1.4**: the skill tells the agent when and how to record accepted and corrected outputs.

### Rule delivery

- **Project rules reach the plugin when they are scoped by git remote URL**: the plugin identifies a project by directory name, and only an exact match counted. A URL, `owner/repo` and a bare name now match when one is the end of the other; two different owners do not. The plugin also sends the `origin` URL without credentials. If only a bare name is known and it fits several repositories, their rules are withheld.
- **Rules delivered by the Claude Code plugin are recorded** (plugin 0.1.5): the SessionStart hook sends the session id, so rule effectiveness, decay and the constitution-size trend also work for plugin-only users. The hook tells the agent the id to pass to the JFYI tools. Downloading `AGENTS.md` records nothing.
- **The Constitution page shows which rules do not reach agents** because of `JFYI_CONSTITUTION_TOKEN_BUDGET`, and in which projects. New endpoint `GET /api/profile/rules/delivery`.
- **Only global rules decay**: a project- or agent-scoped rule lost confidence for sessions in which it could not be delivered.
- Rule selection lives in one place (`constitution.py`), shared by the MCP tool, the plugin export and the dashboard.

### Rule impact

- **Corrections before and after each rule** (`Insights → Trends`): the share of recorded outputs the developer corrected before and after a global rule was added, over equally long periods of at most 30 days. The change is shown once both sides have at least 20 outputs, and coloured only when it is larger than chance would explain. New endpoint `GET /api/developer/rule-impact`.

---

## [v2.19.0] — Security and correctness fixes, Streamable HTTP as the advertised default, secret rejection

**Upgrade notes** are marked in the entries below. This release contains schema migration v17, which runs at start-up.

- **Connect guidance points at `POST /mcp`** ([#76](https://github.com/hlan-net/jfyi-just-for-your-information/issues/76)): the dashboard Connect panel (server URL, config example and the **Copy Config** payload), the README remote example and the Helm install notes now advertise the stateless Streamable HTTP endpoint with `"type": "http"` instead of legacy SSE. A client set up from any of them used to inherit the bug fixed for the plugin in v2.17.2: after a server restart its SSE session was stranded and every tool call failed. `/mcp/sse` is unchanged on the server and documented as the fallback for SSE-only clients.
- **Claude Code plugin 0.1.3 — a `jfyi_url` ending in `/mcp` no longer fails silently** ([#75](https://github.com/hlan-net/jfyi-just-for-your-information/issues/75)): the SessionStart hook strips a trailing `/mcp`, `/mcp/` or `/mcp/sse` before requesting the constitution, and warns on stderr that the MCP tools still need the value corrected (`.mcp.json` cannot run logic); the text injected for the agent then says that the MCP tools are not connected. Failures are now told apart: *could not connect* (host unreachable), *HTTP 404* (a server answered, the path is wrong — names the likely cause) and *HTTP 401/403* (token rejected). The hook still exits 0 in every case. `plugin.json`, `docs/claude-code-plugin.md` and the dashboard plugin card state that the value is the instance root without a path. New `tests/test_plugin_hook.py` runs the script against a stand-in server.
- **Secrets are rejected, not redacted, by the agent write tools** ([#79](https://github.com/hlan-net/jfyi-just-for-your-information/issues/79)): `add_profile_note` and `add_journal_note` refuse input containing a credential (JWT, `Bearer` value of 20+ characters, AWS / GitHub / Anthropic / OpenAI / Slack key prefixes, PEM private keys, also when cut off before the `END` line) with an error naming the matched rules, and store nothing. Previously the note was stored with a `[REDACTED:…]` hole. Notes that merely mention tokens or bearer auth are accepted: rejection uses stricter forms of the `Bearer`, Slack and OpenAI rules than redaction does; e-mail addresses are still redacted with a notice; the dashboard REST API keeps redacting; `JFYI_DLP_ENABLED=false` bypasses both. New `dlp.find_secrets()`. The check also covers the `category` and `agent_name` metadata of `add_profile_note`, which are stored as given.
- **MCP OAuth server**: `POST /mcp/oauth/token` now verifies the PKCE `code_verifier` (S256 / plain) whenever `/authorize` received a `code_challenge` — it was stored but never checked. Authorization codes expire after 10 minutes and stale ones are purged; `expires_in` reports the real token lifetime (365 days, was "10 years"); the discovery document advertises `code_challenge_methods_supported`. The token request's `redirect_uri` must now be identical to the one sent to `/authorize` (RFC 6749 §4.1.3), otherwise `invalid_grant`; it may be omitted only when the code was issued with a PKCE challenge and the verifier checks out. **Upgrade note:** a client that redeems a code without PKCE and without `redirect_uri` is now refused; the MCP SDK clients (Python and TypeScript) always send it.
- **MCP auth**: a token whose account has been deleted is rejected (401) on the MCP transports; previously only the dashboard checked. On the legacy SSE transport every message posted to `/mcp/messages/` is now authenticated as well (token, or the local user in single-user mode), so an open stream stops accepting messages once its account is deleted, and a session only accepts messages carrying the token of the user who opened it (other users get 404). Clients that open the stream with a token but post messages without one now get 401; the MCP SDK's SSE client sends the same headers on both. Token extraction is shared between `cli.py` and `web/app.py` (`auth.mcp_user_id_from_headers`).
- **Login callback**: the unsigned `oauth_next` cookie can only resume `/mcp/oauth/authorize` (same-origin relative redirect) instead of being followed verbatim, and is set `Secure` like the session cookie; a malformed `jfyi_merge_intent` cookie no longer causes a 500.
- **Inference engine — schema migration v17**: `inference_log.note_id` becomes nullable with `ON DELETE SET NULL` (table rebuilt, rows preserved). Deleting an inferred note no longer re-queues its friction event (the note used to come back on the next tick), and replies the engine cannot parse are recorded as processed instead of being retried every tick against the daily token cap.
- **`discover_tools` proxy**: arguments of proxied tools are validated against the tool's `inputSchema` (a missing field used to surface as a bare `KeyError` string); the capability listing no longer prints a literal `{{...}}`; `warm_agent` logs LLM failures before falling back.
- **DLP**: redacts OpenAI project / service-account / admin keys (`sk-proj-…`), GitHub OAuth / app / refresh tokens and fine-grained PATs, and AWS STS keys (`ASIA…`). Rule names unchanged.
- **Analytics**: friction score is clamped to `[0, 1]` for negative latency / edit counts.
- **Storage**: deleting a user removes their artifact files from disk; expired short-term memory rows are swept on write.
- **Accounts**: merging an admin account into a regular one keeps the admin role (merging the only admin used to leave the instance without one).
- **Dashboard sessions expire server-side**: the session cookie is now timestamped and refused once older than `JFYI_SESSION_TTL_SECONDS`; previously the TTL only set the browser's `max-age`, so a copied cookie stayed valid indefinitely. **Upgrade note:** existing dashboard sessions are invalidated once; MCP tokens are unaffected.
- **Start-up warning for an unset `JFYI_JWT_SECRET`**: outside single-user mode, `serve` / `dashboard` warn that the generated per-process secret invalidates every token and session on restart. An empty or whitespace-only `JFYI_JWT_SECRET` counts as unset: the generated secret is used and the warning is shown.
- **`run_local_script`**: new `JFYI_ENABLE_LOCAL_SCRIPTS` switch. When unset, the tool's default follows the mode: on with `JFYI_SINGLE_USER_MODE=true`, off otherwise; an explicit `true` or `false` wins in either mode. When off, calls are refused and the tool is left out of `discover_tools` listings and schema lookups. **Upgrade note:** a multi-user deployment (the default, including the Helm chart and docker-compose file) that relies on `run_local_script` must now set `JFYI_ENABLE_LOCAL_SCRIPTS=true`. The interpreter runs in isolated mode (`-I`, so `/tmp` is not on `sys.path`), in its own process group (the timeout kills child processes too), and non-UTF-8 output no longer raises. It is still not a sandbox.
- **REST validation**: `confidence` outside `[0, 1]` and unknown rule `scope` values are rejected (422); a non-numeric `priorities` key in `/api/profile/notes/synthesize` is a 422 instead of a 500; negative `limit` / `days` / `weeks` no longer lift the caps (SQLite reads `LIMIT -1` as unlimited).
- **CSV export**: text cells beginning with `=`, `+`, `-`, `@`, tab or CR are prefixed with `'` (CSV / formula injection). JSON exports are unchanged.
- **DLP**: the `bearer_token` rule no longer redacts prose such as "the bearer of bad news"; the token must contain a digit, an inner `.` `_` `~` `+`, or be 16+ characters.
- **Account merge and the vector index**: notes, rules and episodic entries are re-indexed for the surviving account (only journal entries were), so merged data is visible to semantic search without a restart; if that re-index fails, the start-up reconcile now also repairs episodic entries (it covered only notes, rules and journal), so the next restart fixes it. The episodic pass compares the vector index with SQLite and re-indexes only entries that are missing or carry the wrong owner, so an unchanged history is not re-embedded at start-up. After the re-index, the merge also removes any vector entries still filed under the removed account. A failure to prune stale journal vectors at start-up is logged instead of swallowed.
- **Event loop**: eight REST read handlers and the remaining synchronous `dispatch_tool` branches (`record_interaction`, `get_developer_profile`, `get_agent_analytics`, `add_profile_note`, `remember_short_term`, `recall_episodic`, `run_local_script`) now run their SQLite work through `asyncio.to_thread`.
- **Dependencies**: removed unused `sqlalchemy` and `aiosqlite`; `python-multipart` (needed by the OAuth token endpoint) is now declared explicitly.
- **Vector search**: `tokenizers` is capped below 1.0 in the `vector` and `dev` extras. Version 1.0 removed `Tokenizer.enable_truncation`, which ChromaDB 1.5.x still calls, so an image built after its release could not compute embeddings.
- **Ops / CI / docs**: docker-compose healthcheck probes the unauthenticated `/api/system/status` (it probed an authenticated route and never went healthy); CI runs `ruff format --check` and caches the ONNX model the tests actually download; `CLAUDE.md` / `GEMINI.md` / `AGENTS.md` no longer describe SQLAlchemy persistence or unread `JFYI_DB_PATH` / `JFYI_DATA_DIR` settings.

## [v2.18.0] — Inference endpoints (AISA), Streamable HTTP fix and MCP SDK 2.x

- **MCP SDK 2.x** (`mcp>=2.3.0,<3`, protocol revision 2026-07-28): `build_mcp_server` now registers its handlers through the `Server(on_list_tools=…, on_call_tool=…, on_list_resources=…, on_read_resource=…)` constructor and returns typed results (`ListToolsResult`, `CallToolResult`, …); a crashing tool still comes back as an `isError` result rather than a JSON-RPC error, as the 1.x decorator did. Tool arguments are validated against the catalogue's `inputSchema` before dispatch (`jsonschema`, now an explicit dependency) and rejected as `Input validation error: …` / `isError`, exactly as the 1.x decorator did — the 2.x low-level `Server` leaves that to the handler. The Streamable HTTP handler drops its hand-rolled transport + `Server.run(stateless=True)` for the SDK's `StreamableHTTPSessionManager(stateless=True)` per request, which owns the transport lifecycle. Legacy SSE and stdio keep using `Server.run`. The transport tests added in the previous entry pass unchanged on 2.x. Closes the Dependabot `mcp` major bump; `run_stdio` now reports the real version instead of a hard-coded `2.1.0`.
- **Streamable HTTP: per-request server task no longer leaks** (`cli.py`): `handle_streamable` now terminates its per-request `StreamableHTTPServerTransport` after the response (shielded `finally`, the same pattern as the SDK's own session manager). Previously the MCP server task kept waiting on a read stream nobody would ever close, so the ASGI handler never returned and every `POST /mcp` left a task behind. Found by the new transport tests.
- **Tests for the Streamable HTTP transport** (`tests/test_mcp_http.py`): real JSON-RPC requests through the ASGI app — 401 with `WWW-Authenticate` `resource_metadata`, alternate token headers, stateless `initialize` / `tools/list` / `tools/call` / `resources/read` without a session, user binding from the token, `/mcp` and `/mcp/sse` routing. Route mounting moved from `serve()` into `_mount_mcp_routes()` so the table is testable. This is the prerequisite the ROADMAP sets for the MCP SDK 2.x migration.
- **Inference endpoints & AISA integration** (`docs/aisa-integration.md`): every server-side LLM feature — background summarizer, inference engine, friction-cluster summaries, Vibe Profile narrative, `warm_agent` — now resolves one endpoint through the new `jfyi.llm` module, in order: `JFYI_ANTHROPIC_API_KEY` → `OPENAI_BASE_URL` + `OPENAI_API_KEY` (the standard, unprefixed names, so an AISA-managed Secret routes JFYI through the in-cluster proxy with no code change; `JFYI_OPENAI_*` accepted too) → local Ollama fallback (`JFYI_LLM_LOCAL_FALLBACK_URL`, explicitly enabled engines only). Model for OpenAI-compatible endpoints via `JFYI_LLM_MODEL` / `LLM_MODEL`, else discovered once from `GET /v1/models`. Direct Anthropic keys keep working unchanged and always take precedence.
- **No vendor SDK**: both providers are driven over `httpx`; the `anthropic` package is no longer imported anywhere and the `[harness]` extra is now empty (kept so existing install commands succeed). Prompt caching on Anthropic is preserved.
- **Helm**: `inference.aisa.enabled` binds AISA's Secret (`<fullname>-aisa-key`, `optional: true` so the pod starts before AISA mints the key; release notes print the consumer declaration); `inference.direct.*` renders a chart-managed Secret or references `existingSecret`; `inference.model` sets `JFYI_LLM_MODEL`.
- **Dashboard rule synthesis**: new **Server-managed (in-cluster / AISA)** provider next to Anthropic and OpenAI-compatible — uses the instance endpoint, stores no key for the user, model picker filled from the new `GET /api/llm/models` (proxies `/v1/models`, never exposes the key). Pre-selected on instances where an endpoint is configured; disabled with a hint otherwise. `RuleSynthesizer` gains `from_user_config` / `from_server_config` and shares the same client.

## [v2.17.2] — Plugin transport fix, Journal refocus and MCP SDK security floor

- **Security: `mcp` requirement raised to `>=1.28.1,<2`**: 1.27.1 and earlier carry high-severity advisories in the SDK's HTTP transports (GHSA-jpw9-pfvf-9f58, session requests served without verifying the authenticated principal; GHSA-hvrp-rf83-w775, experimental task handlers) and 1.28.1 fixes the WebSocket Host/Origin one (GHSA-vj7q-gjh5-988w). The `<2` ceiling stays: `mcp` 2.x removes the low-level `Server` decorators and `Server.run(stateless=)`, and is scheduled for v2.18.0.
- **Claude Code plugin 0.1.2 — Streamable HTTP transport** ([#71](https://github.com/hlan-net/jfyi-just-for-your-information/issues/71)): `plugins/jfyi/.mcp.json` now connects `POST /mcp` (stateless, a fresh MCP server per request) instead of the legacy SSE endpoint. Previously a JFYI restart or redeploy dropped the SSE stream, and every tool call for the rest of that Claude Code session failed with `-32602 "Invalid request parameters"` while the SessionStart hook kept injecting the constitution over REST, so the session looked healthy. Server-side change: none — `/mcp` already existed and `/mcp/sse` stays for legacy clients. `docs/claude-code-plugin.md` gains a troubleshooting section.
- **Journal scope**: the Journal now tracks how the developer works with AI agents (which agents/workflows suit which work, where corrections concentrate, tooling facts about agent use) rather than per-project task and decision tracking. `project_id` stays as an optional substance identifier. Spec, dashboard copy and the `jfyi:jfyi` plugin skill updated.
- **Explicit write boundaries**: `add_journal_note` and `add_profile_note` descriptions now state what to record, where other things belong (issues / PRs / `CLAUDE.md`) and that secrets are never recorded.
- **DLP**: new `jwt` rule catches bare JWTs (not only `Bearer …`). `add_profile_note` / `add_journal_note` responses now say which rules redacted the input.

---

## [v2.17.1] — Overview layout fix

- **Overview no longer overflows narrow-but-not-mobile windows**: `.overview-grid` used bare `3fr 2fr` columns, which cannot shrink below their min-content width. Combined with `white-space: nowrap` on the Notes Inbox, Journal and Recent Activity feed text, the right-hand column pushed past the viewport and was clipped at the window edge — visible in any browser window narrower than ~1100px, such as a squared-off window on a wide display.
  - Grid columns are now `minmax(0, 3fr) minmax(0, 2fr)` so they may shrink.
  - Feed body text wraps (`.feed-item .grow`) instead of truncating to an ellipsis whose full content was reachable only via a `title` tooltip — never on touch. It drops to its own line once the fixed-width siblings leave it under 8rem.
  - The two-column overview collapses at 1000px rather than 820px: the 2fr column stops carrying its content well before the window is narrow enough for the KPI row to reflow (which still happens at 820px).

---

## [v2.17.0] — Journal Backend & Dashboard Restructure (Phase 7, Part 1)

First half of Phase 7 ([docs/journal.md](docs/journal.md), [docs/dashboard-ux-redesign.md](docs/dashboard-ux-redesign.md)).

### Developer & Work Journal — Schema, API & MCP tools
- **`journal_entries` schema** (migration v16): per-user, optionally project-scoped entries typed `daily_digest` / `decision` / `reflection` / `note` with `source` provenance (`manual` / `agent` / `synthesizer`). Cascades on user delete and travels with account merges.
- **REST CRUD** (`GET|POST /api/journal`, `GET|PUT|DELETE /api/journal/{id}`): date / project / type / source filters, DLP redaction on write, strict `CurrentUser` scoping.
- **`recall_journal` MCP tool** (agent read path): at most 3 entries within a 1,000-token cap; ChromaDB ranking when `JFYI_ENABLE_VECTOR_DB=true`, lexical date-ordered fallback otherwise.
- **`add_journal_note` MCP tool** (agent write path): lands as `entry_type='note'`, `source='agent'` for human review in the dashboard.

### Dashboard UX Redesign — Phase 1
- **Navigation restructure**: 7 history-driven tabs → 4 areas: `🏠 Overview` · `👤 Profile` · `💡 Insights ▾` (Journal / Agents / Trends / Memory) · `⚙️ Settings`. Old routes (`/connect`, `/notes`, `/analytics`, `/developer`, `/memory`, `/admin`) remain as redirects.
- **Overview page** (new default landing): KPI cards, 7-day correction sparkline, top agents, recent activity feed, notes-inbox preview and journal preview — all from existing endpoints. Zero-state onboarding card for new users with a deep link into the profile interview.
- **Profile merge**: Constitution and Notes Inbox as sub-tabs of one Profile page, with an unreviewed-notes badge in the nav.
- **Settings merge**: Connect and (admin-only, collapsible) Administration on one page.
- **Claude Code plugin** (`plugins/jfyi/`, [docs/claude-code-plugin.md](docs/claude-code-plugin.md), guide also under `Settings → Claude Code plugin`): installable from this repository's marketplace. SessionStart hook injects the constitution, `.mcp.json` connects the tools, and a skill guides their use. Instance URL and token are configured at install time (or via environment-backed `.mcp.json` in headless cloud sessions); nothing personal is committed anywhere.
- **Journal timeline (minimal)**: `/insights/journal` lists entries grouped by day with type filter, quick-entry composer and delete. Daily digest cards, standup export and Memory Explorer follow in `v2.18.0`.

---

## [v2.16.0] — Auth & Identity Linking

- **Antigravity CLI Support & Case-insensitive Bearer tokens** ([#60](https://github.com/hlan-net/jfyi-just-for-your-information/pull/60)): Added support for Bearer token auth headers in any case format.
- **Account Merging & Identity Linking** ([#59](https://github.com/hlan-net/jfyi-just-for-your-information/pull/59)): Secure identity linking across multiple OAuth / IdP providers.
- **Notes→Rules Wizard Security** ([#64](https://github.com/hlan-net/jfyi-just-for-your-information/pull/64)): Blocked silent API key reuse when switching LLM providers.

---

## [v2.15.0] — Constitution Token Budget & Profile Reach

Each item bounds the developer constitution or extends profile reach without bloating prompt tokens ([docs/constitution-token-budget.md](docs/constitution-token-budget.md)).

### Core Features
- **Constitution Budget Telemetry** ([#52](https://github.com/hlan-net/jfyi-just-for-your-information/pull/52)): Metrics and telemetry measuring token overhead of injected profiles.
- **Read-Path Budget Cap** ([#53](https://github.com/hlan-net/jfyi-just-for-your-information/pull/53)): Strict token cap enforcement on `get_developer_profile`.
- **Rule Lifecycle & Confidence Decay** ([#55](https://github.com/hlan-net/jfyi-just-for-your-information/pull/55)): Human-triggered confidence decay (`POST /api/developer/run-decay`) based on served sessions.
- **Rule Conflict & Duplicate Detection** ([#54](https://github.com/hlan-net/jfyi-just-for-your-information/pull/54)): Detection of duplicate and overlapping rules via difflib and ChromaDB.
- **Rule Effectiveness Scoring** ([#55](https://github.com/hlan-net/jfyi-just-for-your-information/pull/55)): Prioritizes rules with lower associated interaction friction.
- **Static Profile Snapshot (`AGENTS.md` export)** ([#56](https://github.com/hlan-net/jfyi-just-for-your-information/pull/56)): Budget-aware markdown export of the developer profile.
- **Cold-Start Profile Interview** ([#57](https://github.com/hlan-net/jfyi-just-for-your-information/pull/57)): Interactive questionnaire seeding raw notes across 5 coding domains.

---

## [v2.14.0] — Reporting & Structured Export

- **Vibe Coder Profile Report** ([#48](https://github.com/hlan-net/jfyi-just-for-your-information/pull/48), [docs/vibe-profile-report.md](docs/vibe-profile-report.md)): Generates a human-readable portrait of the developer's coding DNA (`GET /reports/vibe-profile`).
- **Structured Data Export** ([#49](https://github.com/hlan-net/jfyi-just-for-your-information/pull/49), [docs/data-export.md](docs/data-export.md)): Auth-gated `GET /api/export/*` endpoints for JSON/CSV export of profile, interactions, and analytics.

---

## [v2.13.0] — Dashboard Hardening

- **Agent Analytics Page** ([docs/agent-analytics.md](docs/agent-analytics.md)): Full-fledged UI dashboard displaying agent alignment, correction rate, latency, and friction comparisons.

---

## [v2.12.0] — Phase 6: Vibe Coder Optimization

Alignment features designed to maximize developer flow:

- **Tiered Profiling** ([#40](https://github.com/hlan-net/jfyi-just-for-your-information/pull/40), [docs/tiered-profiling.md](docs/tiered-profiling.md)): Separation of global preferences and project-scoped rules.
- **Positive Reinforcement** ([#41](https://github.com/hlan-net/jfyi-just-for-your-information/pull/41), [docs/positive-reinforcement.md](docs/positive-reinforcement.md)): Tracks zero-friction contributions ("Vibe Matches") and boosts rule confidence.
- **Semantic Rule Inference** ([#42](https://github.com/hlan-net/jfyi-just-for-your-information/pull/42), [docs/semantic-rule-inference.md](docs/semantic-rule-inference.md)): LLM-powered inference writing candidate notes from friction events.
- **Vibe Telemetry** ([#43](https://github.com/hlan-net/jfyi-just-for-your-information/pull/43), [docs/vibe-telemetry.md](docs/vibe-telemetry.md)): Live MCP resource (`jfyi://sessions/{id}/telemetry`) with rolling alignment scores.
- **Friction Clustering** ([#44](https://github.com/hlan-net/jfyi-just-for-your-information/pull/44), [docs/friction-clustering.md](docs/friction-clustering.md)): TF-IDF + K-Means clustering of friction patterns with optional gap summaries.
- **Agent Warming** ([#45](https://github.com/hlan-net/jfyi-just-for-your-information/pull/45), [docs/agent-warming.md](docs/agent-warming.md)): `warm_agent(agent_name)` MCP tool providing style briefs for zero cold-start latency.

---

## [v2.11.0] — Evidence Traceability & Documentation

- **Per-rule provenance in synthesis** ([#34](https://github.com/hlan-net/jfyi-just-for-your-information/issues/34)): Trace synthesized rules directly back to source notes.
- **Synthesize Preview**: UI display of source notes per rule in the SPA.
- **Architecture Documentation**: Added formal mission and write-raw/curate/read-curated architecture document ([docs/architecture.md](docs/architecture.md)).

---

## [v2.9.0] — Profile Architecture & Operational Hardening

- **Notes vs Rules Two-Tier Profile** ([docs/notes-vs-rules.md](docs/notes-vs-rules.md)): Split storage into cheap raw `profile_notes` (agent written via `add_profile_note`) and curated `profile_rules` (human curated, returned in `get_developer_profile`).
- **Operational Improvements**: JWT secret persistence on Helm uninstall, JWT rotation script (`scripts/rotate-jwt.sh`), configurable session TTL, admin About page.

---

## [v2.8.0] — ChromaDB Extraction & Image Optimization

- **ChromaDB Pod Extraction** ([docs/chromadb-extraction.md](docs/chromadb-extraction.md)): Separated vector database from the main server image to keep container lightweight.
- **ONNX Cache on PVC**: Ensured runtime ONNX caching under `readOnlyRootFilesystem` (`v2.8.6`).

---

## [v2.6.0] — Phase 4: Security & Hardening

- **Inline DLP / PII Redaction** ([docs/dlp-redaction.md](docs/dlp-redaction.md)): Automatic scrubbing of secrets and PII from prompts and notes.
- **Developer Behavior Analytics** ([docs/developer-analytics.md](docs/developer-analytics.md)): Metrics on developer-agent interaction patterns.
- **Rule Synthesis** ([docs/rule-synthesis.md](docs/rule-synthesis.md)): Automatic consolidation and health maintenance of the rule corpus.
- **Agent Provenance Tracking**: Tracks which agent produced specific observations and interactions.

---

## [v2.5.0] — Phase 3: Advanced Retrieval

- **Vector Embeddings Core** ([docs/vector-embeddings.md](docs/vector-embeddings.md)): Dense retrieval via ChromaDB.
- **Instruction-Tool Retrieval (ITR)** ([docs/itr.md](docs/itr.md)): Semantic retrieval and greedy knapsack selection for rules and tools.

---

## [v2.4.0] — Phase 2: Memory Architecture

- **Compiled View Memory** ([docs/compiled-view-memory.md](docs/compiled-view-memory.md)): Efficient handle-based references for large context payloads.
- **Context Compaction** ([docs/context-compaction.md](docs/context-compaction.md)): Rolling summarization to combat context rot.
- **Three-Tiered Memory** ([docs/three-tiered-memory.md](docs/three-tiered-memory.md)): Working, session, and long-term memory separation.
- **Background Summarization** ([docs/background-summarization.md](docs/background-summarization.md)): Asynchronous summarization turning telemetry into durable profile notes.

---

## [v2.3.0] — Phase 1: Foundation

- **Progressive Disclosure** ([docs/progressive-disclosure.md](docs/progressive-disclosure.md)): On-demand tool expansion to minimize prompt overhead.
- **Payload Minification** ([docs/payload-minification.md](docs/payload-minification.md)): Compact token serialization for MCP payloads.
- **Read-Only Injection Zone** ([docs/read-only-injection.md](docs/read-only-injection.md)): Hardened boundaries against prompt injection.
- **OAuth 2.1 + RBAC** ([docs/oauth-rbac.md](docs/oauth-rbac.md)): Enterprise-grade authentication and role-based access control.
