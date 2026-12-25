"""Inline DLP — redacts secrets and PII from text before storage or injection.

Set JFYI_DLP_ENABLED=false to bypass redaction in local dev environments
where the risk profile is understood.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # AKIA = long-lived access key, ASIA = temporary (STS) access key.
    ("aws_access_key", re.compile(r"A[KS]IA[0-9A-Z]{16}")),
    # Classic tokens (ghp_ personal, gho_ OAuth, ghu_/ghs_ app, ghr_ refresh)
    # and fine-grained personal access tokens (github_pat_…).
    (
        "github_pat",
        re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}"),
    ),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9\-_]{20,}")),
    # Legacy keys are sk-<alnum>; project / service-account / admin keys carry a
    # prefix and may contain '-' and '_'. The word boundary keeps the wider
    # character class from matching hyphenated prose ("task-management-…").
    (
        "openai_key",
        re.compile(r"sk-[A-Za-z0-9]{20,}|\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}"),
    ),
    # "Bearer <word>" is also ordinary prose ("the bearer of bad news"), so the
    # token must look like a credential: it contains a digit, or an inner
    # '.', '_', '~' or '+', or is at least 16 characters long.
    (
        "bearer_token",
        re.compile(
            r"Bearer\s+"
            r"(?:(?=[A-Za-z\-._~+/]*[0-9])"
            r"|(?=[A-Za-z0-9\-/]*[._~+][A-Za-z0-9])"
            r"|(?=[A-Za-z0-9\-._~+/]{16}))"
            r"[A-Za-z0-9\-._~+/]+=*",
            re.IGNORECASE,
        ),
    ),
    (
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    ),
    (
        "private_key_pem",
        # A key cut off before its END line is still a leak: redact to the end of the text.
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
        ),
    ),
    ("slack_token", re.compile(r"xox[baprs]-[0-9A-Za-z\-]+")),
    (
        "email",
        re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"),
    ),
]


def redact(text: str) -> tuple[str, list[str]]:
    """Return (redacted_text, list_of_matched_rule_names).

    Matched values are never returned — only the rule names that fired.
    """
    fired: list[str] = []
    for rule_name, pattern in _PATTERNS:
        new_text, count = pattern.subn(f"[REDACTED:{rule_name}]", text)
        if count:
            fired.append(rule_name)
            text = new_text
    return text, fired


# Rules whose match means "this is a credential", as opposed to PII (email) that
# is redacted and stored.
_SECRET_RULES = frozenset(
    {
        "aws_access_key",
        "github_pat",
        "anthropic_key",
        "openai_key",
        "bearer_token",
        "jwt",
        "private_key_pem",
        "slack_token",
    }
)

# Rejection refuses the whole note, so a false positive costs more than it does in
# redaction. These patterns replace the ones above when deciding on a rejection;
# text that only the looser pattern matches is still redacted.
_REJECTION_OVERRIDES: dict[str, re.Pattern[str]] = {
    # 20+ characters with a digit: "bearer authentication/authorization" is prose.
    "bearer_token": re.compile(
        r"Bearer\s+(?=[A-Za-z\-._~+/]*[0-9])[A-Za-z0-9\-._~+/]{20,}=*", re.IGNORECASE
    ),
    # Not inside a word: "task-managementsystemredesign" is prose.
    "openai_key": re.compile(
        r"\bsk-(?:[A-Za-z0-9]{20,}|(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,})"
    ),
    # The header is enough: a key cut off before its END line is still a leak.
    "private_key_pem": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # 10+ characters with a digit: "xoxb-based tokens" is prose.
    "slack_token": re.compile(r"xox[baprs]-(?=[A-Za-z\-]*[0-9])[0-9A-Za-z\-]{10,}"),
}

_REJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (name, _REJECTION_OVERRIDES.get(name, pattern))
    for name, pattern in _PATTERNS
    if name in _SECRET_RULES
]


def find_secrets(*texts: str | None) -> list[str]:
    """Return the sorted names of credential rules matching any of ``texts``.

    Used by the agent write tools to refuse secret-shaped input outright instead
    of storing a redacted copy. Matched values are never returned.
    """
    return sorted(
        name
        for name, pattern in _REJECTION_PATTERNS
        if any(text and pattern.search(text) for text in texts)
    )
