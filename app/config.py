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

    # Direct Postgres / Supabase pooler (no service-role client).
    # Prefer Session pooler URI (IPv4): aws-0-REGION.pooler.supabase.com:5432
    # Direct db.PROJECT.supabase.co is IPv6-only on many plans.
    db_connection_string: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "DB_CONNECTION_STRING",
            "DATABASE_URL",
            "POSTGRES_URL",
        ),
    )
    supabase_region: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_REGION"),
    )
    supabase_project_ref: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_PROJECT_REF"),
    )

    # xAI — accept SPCXAI_API_KEY alias from shared hackathon .env
    xai_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("XAI_API_KEY", "SPCXAI_API_KEY"),
    )
    xai_base_url: str = "https://api.x.ai/v1"

    # Voyage embeddings
    voyage_api_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("VOYAGE_API_KEY"),
    )
    voyage_embed_model: str = Field(
        default="voyage-3",
        validation_alias=AliasChoices("VOYAGE_EMBED_MODEL", "VOYAGE_MODEL"),
    )
    embedding_dim: int = 1024

    x_bearer_token: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("X_BEARER_TOKEN"),
    )
    x_consumer_key: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("X_CONSUMER_KEY"),
    )
    x_consumer_key_secret: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("X_CONSUMER_KEY_SECRET"),
    )

    feeder_enable_x_search: bool = True
    feeder_enable_synth: bool = True
    feeder_enable_imagine: bool = True
    feeder_enable_voice: bool = True
    feeder_fixture_mode: bool = False

    # Jam multiplayer
    public_base_url: str = Field(
        default="http://127.0.0.1:8787",
        validation_alias=AliasChoices("PUBLIC_BASE_URL", "JAM_PUBLIC_URL"),
    )
    jam_idle_seconds: int = 30

    @property
    def fixture_mode(self) -> bool:
        """Forced only via FEEDER_FIXTURE_MODE=1. Live if X bearer or xAI present."""
        if self.feeder_fixture_mode:
            return True
        if self.x_bearer_token or self.xai_api_key:
            return False
        return True

    @property
    def has_postgres(self) -> bool:
        return bool(self.db_connection_string and self.db_connection_string.strip())

    @property
    def has_voyage(self) -> bool:
        return bool(self.voyage_api_key)

    @property
    def has_cohere(self) -> bool:
        """Deprecated alias — embeddings are Voyage."""
        return self.has_voyage


@lru_cache
def get_settings() -> Settings:
    return Settings()
