"""Settings, read from environment variables. Every setting is listed in .env.example."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    environment: Literal["development", "test", "production"] = "development"
    auth_mode: Literal["dev", "oidc"] = "oidc"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""  # where the API fetches Keycloak's signing keys
    database_url: str = ""  # the API's limited login
    migration_database_url: str = ""  # the owner, for Alembic only (required there)
    # Where people open the app; notifications link to its pages (card M4-06).
    ui_base_url: str = "http://localhost:8501"
    # "stub" answers from the inputs, for tests and local work; "claude_code" is Claude through
    # headless Claude Code (card M3-02, docs/llm-provider.md).
    llm_provider: Literal["stub", "claude_code"] = "stub"
    llm_model: str = "claude-opus-5-5"  # the model claude_code asks for
    # Optional, per step: planning is a small routing task, answering has to cite well, so a
    # cheaper or faster model can do one of them. Empty means llm_model. The effort (how much
    # the model thinks) is the CLI's own default when empty.
    llm_plan_model: str = ""
    llm_answer_model: str = ""
    llm_plan_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = ""
    llm_answer_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = ""
    claude_code_command: str = "claude"  # the Claude Code CLI, a name on PATH or a full path
    # Optional: without either, claude_code uses the machine's own Claude Code login. Set one
    # where there is no login (Docker, CI). The token (from `claude setup-token`) uses a Claude
    # plan's limits; the key is an Anthropic API key, billed per token. Never commit either.
    claude_code_oauth_token: SecretStr | None = None
    llm_api_key: SecretStr | None = None
    # "local" runs all-MiniLM-L6-v2 on the CPU; "fake" is a deterministic stand-in (card M2-03).
    embedder: Literal["local", "fake"] = "local"
    # Per request to the provider. One question makes two calls, each retried once (card M3-01).
    # At most 14: the worst case is 4 x timeout + 1 s, which must stay under the UI's 60 s.
    llm_timeout_seconds: float = Field(default=8.0, gt=0, le=14, allow_inf_nan=False)
    # Questions each user may ask per minute (card M5-03, chat/rate_limit.py); 0 turns it off.
    chat_rate_limit_per_minute: int = Field(default=10, ge=0)
    # Discord connector (card M4-09). The token is a password: only ever from the environment,
    # never stored in a source's config. Sources that replay a saved copy don't need it.
    discord_bot_token: str = Field(default="", repr=False)
    discord_api_base: str = "https://discord.com/api/v10"
    # The mock ticketing system's database (card M4-07), as a login that can only read it. Holds
    # a password, so only ever from the environment, never stored in a source's config.
    tickets_database_url: str = Field(default="", repr=False)
    # How often the scheduler service runs `ingest --all` (card M4-10), from the start of one run
    # to the start of the next. At least 10 s: each run re-reads every source.
    sync_interval_seconds: int = Field(default=300, ge=10)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _no_dev_auth_in_production(self) -> "Settings":
        if self.environment == "production" and self.auth_mode == "dev":
            raise ValueError("AUTH_MODE=dev is not allowed when ENVIRONMENT=production")
        if self.environment == "production" and self.embedder == "fake":
            raise ValueError("EMBEDDER=fake is not allowed when ENVIRONMENT=production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
