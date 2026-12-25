# Rule Synthesis

**Status:** Shipped (v2.6.0)

## Problem

As a developer interacts with different agents across multiple projects, the profile rule corpus (`profile_rules`) grows indefinitely. Many rules become redundant, over-specific, or outdated. This "Rule Bloat" consumes unnecessary context tokens and can lead to conflicting instructions if multiple rules cover similar ground with different phrasing.

## Proposed Solution

**Rule Synthesis** provides a housekeeping mechanism to keep the developer's constitution healthy. It allows the developer to periodically audit and compact their rule corpus.

The developer selects a set of rules and sends them to an LLM (the "Synthesizer"). The model identifies overlaps, merges similar rules into more general principles, and discards obsolete instructions.

## Implementation

1.  **Selection Interface:** The dashboard provides a "Constitution Audit" view where rules can be multi-selected.
2.  **LLM Integration:** JFYI sends the selected rules to a configurable LLM endpoint — the user's own Anthropic or OpenAI-compatible credentials (OpenAI, Groq, local Ollama…), or the **server-managed** endpoint the operator configured for the instance (in-cluster AISA, direct key; see [Inference Endpoints & AISA Integration](aisa-integration.md)), which stores no key for the user and lists its models from `GET /v1/models`.
3.  **Merge Logic:** The model returns a proposed "Compact Ruleset."
4.  **Preview & Apply:** The developer reviews the proposals one by one: accept, reword, recategorise or leave out. Only accepted proposals become rules. The model is given the existing rules and told not to repeat them; proposals that still resemble one are flagged and start unticked. Source notes stay in place as evidence and show as *used* in the Notes Inbox.
5.  **Provenance Preservation:** New rules maintain metadata indicating they were synthesized from a specific set of original rules.

## Benefits

- **Token Efficiency:** Reduces the number of tokens required to inject the developer profile.
- **Clarity:** Replaces fragmented observations with coherent architectural principles.
- **Consistency:** Resolves minor contradictions between rules added at different times.
