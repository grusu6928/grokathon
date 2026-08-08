"""Feeder service configuration."""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    port: int = 8787
    feeder_role: str = "api"
    feeder_api_key: Optional[str] = None
    feeder_default_user: str = "local"
    log_level: str = "info"

    supabase_url: Optional[str] = None
    supabase_service_role_key: Optional[str] = None
    # Direct Postgres (from shared .env DB_CONNECTION_STRING)
    db_connection_string: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "DB_CONNECTION_STRING",
            "DATABASE_URL",
            "POSTGRES_URL",
        ),
    )

    # xAI — accept SPCXAI_API_KEY alias from shared hackathon .env
    xai_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("XAI_API_KEY", "SPCXAI_API_KEY"),
    )
    xai_base_url: str = "https://api.x.ai/v1"

    # Voyage embeddings (replaces Cohere)
    voyage_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("VOYAGE_API_KEY"),
    )
    voyage_embed_model: str = Field(
        default="voyage-3",
        validation_alias=AliasChoices("VOYAGE_EMBED_MODEL", "VOYAGE_MODEL"),
    )
    embedding_dim: int = 1024

    # Optional X API (future direct timeline; x_search uses xAI today)
    x_bearer_token: Optional[str] = None
    x_consumer_key: Optional[str] = None
    x_consumer_key_secret: Optional[str] = None

    feeder_enable_x_search: bool = True
    feeder_enable_synth: bool = True
    feeder_enable_imagine: bool = True
    feeder_enable_voice: bool = True
    feeder_fixture_mode: bool = False

    @property
    def fixture_mode(self) -> bool:
        if self.feeder_fixture_mode:
            return True
        # Auto fixture if no external keys for a laptop-only demo
        if not self.xai_api_key and not self.has_supabase and not self.db_connection_string:
            return True
        return False

    @property
    def has_supabase(self) -> bool:
        return bool(self.supabase_url and self.supabase_service_role_key)

    @property
    def has_voyage(self) -> bool:
        return bool(self.voyage_api_key)

    # Back-compat name used in older call sites
    @property
    def has_cohere(self) -> bool:
        return self.has_voyage


@lru_cache
def get_settings() -> Settings:
    return Settings()
