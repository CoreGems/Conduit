from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CONDUIT_",
        env_file=".env",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8765

    default_model: str = "claude-sonnet-4-6"
    default_system_prompt: str | None = None
    default_effort: EffortLevel | None = None  # None → SDK default
    allowed_tools: list[str] = Field(default_factory=list)
    # Give every session the claude.ai connectors of the logged-in account.
    # The model can call them without approval, so this is off by default.
    allow_account_connectors: bool = False
    # While connectors are off, tell the model so it can explain that to a
    # user who asks for one. Appended to the session's system prompt.
    connector_notice: bool = True

    session_idle_timeout_s: int = 30 * 60
    max_sessions: int = 100


@lru_cache
def settings() -> Settings:
    return Settings()
