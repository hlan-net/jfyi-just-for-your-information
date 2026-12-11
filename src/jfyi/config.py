"""Configuration management for JFYI."""

import secrets
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_prefix="JFYI_", env_file=".env", extra="ignore")

    # Unset, empty or whitespace-only → a random per-process secret (see
    # _blank_jwt_secret_is_unset).
    jwt_secret: SecretStr = SecretStr(secrets.token_hex(32))

    # Storage
    data_dir: Path = Path("/data")
    db_path: Path = Path("/data/jfyi.db")

    # Server
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8080
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 3000
    transport: str = "sse"  # "stdio" or "sse"

    # Session lifetime for the dashboard cookie (seconds). Default = 24h.
    session_ttl_seconds: int = 86400

    # ChromaDB (sibling pod; embeddings computed server-side via default ONNX EF)
    chromadb_host: str = "localhost"
    chromadb_port: int = 8000

    # Analytics
    correction_window_minutes: int = 5
    friction_threshold: float = 0.7

    # Feature flags
    enable_vector_db: bool = False  # Enable semantic search via ChromaDB sibling pod
    single_user_mode: bool = False  # Optional; bypass OAuth and use a predefined local admin
    base_url: str | None = (
        None  # Optional; forces the base URL for OAuth redirects (e.g. https://jfyi.k3s.hlan.net)
    )

    # Background summarizer
    summarizer_enabled: bool = False
    summarizer_interval_s: int = 300
    summarizer_daily_token_cap: int = 100_000
    summarizer_model: str = "claude-haiku-4-5-20251001"
    summarizer_min_interactions: int = 3

    # Inference endpoint — shared by every server-side LLM feature (see llm.py and
    # docs/aisa-integration.md). Resolution order:
    #   1. JFYI_ANTHROPIC_API_KEY                       → Anthropic Messages API
    #   2. OPENAI_BASE_URL + OPENAI_API_KEY             → any OpenAI-compatible endpoint
    #      (the standard names, unprefixed, so an AISA-managed Secret works as-is;
    #      JFYI_OPENAI_BASE_URL / JFYI_OPENAI_API_KEY are accepted too)
    #   3. llm_local_fallback_url                       → local Ollama, opt-in per caller
    anthropic_api_key: str | None = None
    openai_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JFYI_OPENAI_BASE_URL", "OPENAI_BASE_URL"),
    )
    openai_api_key: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JFYI_OPENAI_API_KEY", "OPENAI_API_KEY"),
    )
    # Model requested from an OpenAI-compatible endpoint. Empty → first id from GET /v1/models.
    # OPENAI_MODEL is accepted so a default model AISA may reconcile into its Secret applies.
    llm_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("JFYI_LLM_MODEL", "LLM_MODEL", "OPENAI_MODEL"),
    )
    # Tier 3 of the resolution order. Empty string disables the local fallback.
    llm_local_fallback_url: str = "http://localhost:11434/v1"

    # Context compaction (runs inside the summarizer loop when summarizer_enabled=true)
    compaction_trigger_count: int = 10  # compact when session has > N episodic entries
    compaction_batch_size: int = 5  # how many oldest entries to merge per round

    # Friction clustering (on-demand K-Means over friction event descriptions)
    enable_clustering: bool = False

    # Inference engine (background LLM inference of profile notes from friction events)
    inference_enabled: bool = False
    inference_interval_s: int = 600
    inference_daily_token_cap: int = 50_000
    inference_model: str = "claude-haiku-4-5-20251001"

    # run_local_script executes agent-supplied Python as the server's own OS user.
    # Unset (None) follows the mode: on in single-user mode, off otherwise. An
    # explicit true / false wins in either mode. Read local_scripts_enabled, not
    # this field.
    enable_local_scripts: bool | None = None

    # DLP / PII redaction
    dlp_enabled: bool = True  # Set to false in local dev to bypass redaction

    # Rule confidence decay
    rule_decay_delta: float = 0.05  # confidence decremented per unserved window
    rule_decay_window: int = 20  # min served sessions before decay kicks in
    rule_decay_min_confidence: float = 0.1  # floor — rules never decay below this
    rule_retirement_threshold: float = 0.25  # surface in retirement queue below this

    # Constitution token budget — max tokens injected by get_developer_profile.
    # Rules are selected by confidence (highest first) until the budget is reached.
    # Set to 0 to disable the cap (inject all rules, old behaviour).
    constitution_token_budget: int = 500

    # Instruction-Tool Retrieval (requires enable_vector_db=true)
    itr_enabled: bool = False  # semantic tool selection on discover_tools(query=...)
    itr_token_budget: int = 2000  # max combined token cost for retrieved tools
    itr_k_tools: int = 3  # candidate tools to fetch from vector index
    itr_k_rules: int = 5  # candidate rules to fetch from vector index (reserved for Phase 4)

    @model_validator(mode="after")
    def _blank_jwt_secret_is_unset(self) -> "Settings":
        """Treat an empty or whitespace-only JFYI_JWT_SECRET exactly like an unset one.

        The value falls back to the generated per-process default and the field
        is dropped from ``model_fields_set``, so start-up still reports that no
        secret is configured.
        """
        if "jwt_secret" in self.model_fields_set and not self.jwt_secret.get_secret_value().strip():
            self.jwt_secret = type(self).model_fields["jwt_secret"].default
            self.model_fields_set.discard("jwt_secret")
        return self

    @property
    def local_scripts_enabled(self) -> bool:
        """Effective run_local_script switch: explicit setting, else the mode default."""
        if self.enable_local_scripts is not None:
            return self.enable_local_scripts
        return self.single_user_mode


settings = Settings()
