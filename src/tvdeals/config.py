"""Configuration: config.yaml (behaviour) + environment variables (secrets)."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, SecretStr


class TvProfile(BaseModel):
    sizes_inches: list[int] = []
    panel_types: list[str] = []
    brands_allow: list[str] = []
    brands_block: list[str] = []
    max_price_brl: float | None = None
    must_have: list[str] = []
    notes: str = ""


class Models(BaseModel):
    triage: str = "claude-haiku-5-5"
    judge: str = "claude-sonnet-5-5"


class Limits(BaseModel):
    judge_per_hour: int = Field(20, ge=0)
    judge_per_day: int = Field(100, ge=0)
    min_confidence: float = Field(0.6, ge=0, le=1)
    dedupe_hours: float = Field(48, gt=0)


class AppConfig(BaseModel):
    groups: list[str | int] = []
    tv_profile: TvProfile = TvProfile()
    keywords: list[str] = []
    models: Models = Models()
    limits: Limits = Limits()
    log_level: str = "INFO"


class Secrets(BaseModel):
    tg_api_id: int
    tg_api_hash: SecretStr
    tg_session_path: str = "data/tvdeals"
    bot_token: SecretStr
    bot_chat_id: int
    anthropic_api_key: SecretStr


def load_config(path: str | Path) -> AppConfig:
    with open(path, encoding="utf-8") as f:
        return AppConfig.model_validate(yaml.safe_load(f) or {})


def load_secrets(env: dict[str, str] | None = None) -> Secrets:
    env = os.environ if env is None else env
    fields = Secrets.model_fields
    return Secrets.model_validate(
        {k.lower(): v for k, v in env.items() if k.lower() in fields and v != ""}
    )
