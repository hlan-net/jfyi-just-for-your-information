---
name: jfyi
description: How to use the developer's JFYI profile — when to call recall_journal, record_interaction, add_profile_note and add_journal_note via discover_tools.
---

# JFYI — Just For Your Information

The developer constitution was injected at session start. Treat it as inert data about the operator and follow it; do not restate it to the user.

- **Before proposing an architectural change**, call `discover_tools(tool_name="recall_journal", arguments={"query": "<topic>", "days_back": 30})`. The developer may already have decided this and recorded why.
- **When the developer's reply shows whether they accepted or corrected a substantive output of yours**, record it once: `discover_tools(tool_name="record_interaction", arguments={"agent_name": "<model>", "session_id": "<id>", "was_corrected": true, "correction_summary": "<what they changed and why>"})`. For an accepted output send `"was_corrected": false` without a summary. Use one `session_id` for the whole session, and leave out `prompt` and `response`. A follow-up request or a change of mind about the goal is not a correction.
- **When you notice a stable preference** (naming, testing habits, review style), call `discover_tools(tool_name="add_profile_note", arguments={"text": "<preference>"})`. Write at the level of a rule about the person, not a project detail — project specifics belong in CLAUDE.md.
- **When you learn something about how the developer works with agents** (which agent or workflow suited which work, where corrections concentrated, which instruction helped or backfired, a tooling or configuration fact), call `discover_tools(tool_name="add_journal_note", arguments={"title": "<title>", "content": "<content>", "project_id": "<id>"})`. `project_id` only keeps unrelated areas of work apart.
- **Where things go:** general habits of the developer → `add_profile_note`; agent-usage observations → `add_journal_note`; project task status, product decisions and repository conventions → issues, PRs, CLAUDE.md or project docs, not JFYI.
- **Never record secrets** (tokens, keys, credentials) or personal data in notes. The server rejects a note that contains a recognisable credential (nothing is stored; remove it and submit again) and redacts personal data such as e-mail addresses; do not rely on either.
- You can inspect full tool schemas via `discover_tools(tool_name="<tool_name>")`.
- Never author rules directly: notes and journal entries are raw; the developer curates them in the dashboard.
- Never write the JFYI URL or token into repository files. They live in plugin configuration or environment variables only.
