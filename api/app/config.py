"""Settings, read from environment variables. Every setting is listed in .env.example."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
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
    llm_provider: Literal["stub"] = "stub"  # card M3-02 adds the real provider
    # "local" runs all-MiniLM-L6-v2 on the CPU; "fake" is a deterministic stand-in (card M2-03).
    embedder: Literal["local", "fake"] = "local"
    # Per request to the provider. One question makes two calls, each retried once (card M3-01).
    # At most 14: the worst case is 4 x timeout + 1 s, which must stay under the UI's 60 s.
    llm_timeout_seconds: float = Field(default=8.0, gt=0, le=14, allow_inf_nan=False)
    # Discord connector (card M4-09). The token is a password: only ever from the environment,
    # never stored in a source's config. Sources that replay a saved copy don't need it.
    discord_bot_token: str = Field(default="", repr=False)
    discord_api_base: str = "https://discord.com/api/v10"
    # The mock ticketing system's database (card M4-07), as a login that can only read it. Holds
    # a password, so only ever from the environment, never stored in a source's config.
    tickets_database_url: str = Field(default="", repr=False)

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
