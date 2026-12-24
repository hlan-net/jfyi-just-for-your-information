"""Which curated rules an agent receives: ranking, token budget and delivery bookkeeping.

Shared by the ``get_developer_profile`` tool, the ``/api/export/agents-md`` route
the Claude Code plugin reads, and the dashboard, so they cannot disagree.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .prompt import trim_rules_to_budget

if TYPE_CHECKING:
    from .database import Database

_SCOPE_RANK = {"project": 0, "agent": 1}


def select_rules(
    db: Database,
    user_id: int,
    category: str | None = None,
    project_context: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (delivered, omitted) rules for a session, best first.

    Rules rank by scope, then by confidence × effectiveness, so the budget goes
    to rules that demonstrably reduce work, not just recently reinforced ones.
    """
    from .config import settings

    rules = db.get_rules(user_id=user_id, category=category, project_context=project_context)
    effectiveness = {
        e["rule_id"]: e["effectiveness_factor"] for e in db.get_rule_effectiveness(user_id)
    }

    def _score(r: dict[str, Any]) -> tuple[int, float]:
        rank = _SCOPE_RANK.get(r.get("scope", "global"), 2)
        return (-rank, r.get("confidence", 0.5) * effectiveness.get(r["id"], 1.0))

    ranked = sorted(rules, key=_score, reverse=True)
    delivered, _ = trim_rules_to_budget(ranked, settings.constitution_token_budget)
    return delivered, ranked[len(delivered) :]


def record_delivery(
    db: Database,
    user_id: int,
    rules: list[dict[str, Any]],
    token_count: int,
    session_id: str | None,
) -> None:
    """Record what a session received; feeds budget telemetry, effectiveness and decay."""
    db.record_constitution_snapshot(user_id, len(rules), token_count)
    if session_id:
        db.record_rule_injections(user_id, session_id, [r["id"] for r in rules])


def omitted_rule_ids(db: Database, user_id: int) -> list[int]:
    """Ids of rules left out by the token budget.

    Global rules are judged for a session outside any project. Each project's
    rules are judged for a session in that project, where they rank first.
    """
    _, omitted = select_rules(db, user_id, project_context="")
    ids = {r["id"] for r in omitted}
    projects = {r["project_id"] for r in db.get_rules(user_id) if r["scope"] == "project"}
    for project_id in projects - {None, ""}:
        _, omitted = select_rules(db, user_id, project_context=project_id)
        ids |= {r["id"] for r in omitted if r["scope"] == "project"}
    return sorted(ids)
