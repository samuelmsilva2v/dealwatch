"""Configuration: config.yaml (behaviour) + environment variables (secrets)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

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


class LocalLLM(BaseModel):
    base_url: str = "http://localhost:11434"
    triage_model: str = "qwen3-vl:8b"
    judge_model: str = "qwen3-vl:8b"
    triage_think: bool | None = False  # None = model default
    judge_think: bool | None = True
    num_ctx: int = 8192
    keep_alive: str = "30m"
    timeout_s: float = 300
    searxng_url: str = "http://localhost:8888"


class AppConfig(BaseModel):
    provider: Literal["local", "anthropic"] = "local"
    local: LocalLLM = LocalLLM()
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
    anthropic_api_key: SecretStr | None = None  # only for provider: anthropic


def load_config(path: str | Path) -> AppConfig:
    with open(path, encoding="utf-8") as f:
        cfg = AppConfig.model_validate(yaml.safe_load(f) or {})
    # docker-compose points these at the host/containers; config.yaml keeps the local-run values
    if url := os.environ.get("OLLAMA_BASE_URL"):
        cfg.local.base_url = url
    if url := os.environ.get("SEARXNG_URL"):
        cfg.local.searxng_url = url
    return cfg


def load_secrets(env: dict[str, str] | None = None) -> Secrets:
    env = os.environ if env is None else env
    fields = Secrets.model_fields
    return Secrets.model_validate(
        {k.lower(): v for k, v in env.items() if k.lower() in fields and v != ""}
    )
