"""Configuration: config.yaml (behaviour) + environment variables (secrets)."""

from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, model_validator


class Watch(BaseModel):
    """One thing the buyer is looking for. The model sees all of it; code checks price/brand."""

    name: str = Field(min_length=1)
    enabled: bool = True  # off = kept in the file, ignored by the prefilter
    description: str = ""  # natural language: what counts as a match
    keywords: list[str] = Field(min_length=1)  # free local prefilter
    requirements: list[str] = []  # e.g. "55 a 65 polegadas", "HDMI 2.1"; checked by the models
    brands_allow: list[str] = []
    brands_block: list[str] = []
    min_price_brl: float | None = None  # filters accessories/parts posted with the same words
    max_price_brl: float | None = None
    notes: str = ""
    # lowest verdict that notifies; "ok" also reports fair (market) prices, labelled as not a deal
    min_verdict: Literal["great", "good", "ok"] = "good"


class Models(BaseModel):
    triage: str = "claude-haiku-5-5"
    judge: str = "claude-sonnet-5-5"


class Limits(BaseModel):
    judge_limit: bool = True  # off = the two judge_per_* below are ignored (local only)
    judge_per_hour: int = Field(20, ge=0)
    judge_per_day: int = Field(100, ge=0)
    min_confidence: float = Field(0.6, ge=0, le=1)
    dedupe_hours: float = Field(48, gt=0)


class LocalLLM(BaseModel):
    base_url: str = "http://localhost:11434"
    triage_model: str = "qwen3:8b"
    judge_model: str = "qwen3:8b"
    triage_think: bool | None = False  # None = model default
    triage_max_tokens: int = 2048
    recheck_max_tokens: int = 6144  # re-check of a rejection, with thinking (fits num_ctx 8192)
    judge_max_tokens: int = 6144
    vision: bool = True  # set at startup from the model's capabilities (see check_ollama)
    judge_think: bool | None = True
    num_ctx: int = 8192
    keep_alive: str = "-1m"  # negative = keep loaded while the service runs
    timeout_s: float = 300
    searxng_url: str = "http://localhost:8888"


class AppConfig(BaseModel):
    provider: Literal["local", "anthropic"] = "local"
    local: LocalLLM = LocalLLM()
    groups: list[str | int] = []
    watches: list[Watch] = Field(min_length=1)
    models: Models = Models()
    limits: Limits = Limits()
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _unique_watch_names(self):
        names = [w.name for w in self.watches]
        if len(names) != len(set(names)):
            raise ValueError("watches: nomes precisam ser únicos")
        return self

    @model_validator(mode="after")
    def _paid_api_is_always_limited(self):
        if self.provider == "anthropic":
            self.limits.judge_limit = True
        return self

    def watch(self, name: str | None) -> Watch | None:
        return next((w for w in self.watches if w.name == name), None)


class Secrets(BaseModel):
    tg_api_id: int
    tg_api_hash: SecretStr
    tg_session_path: str = "data/dealwatch"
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


def save_config(path: str | Path, cfg: AppConfig, backup_dir: str | Path) -> None:
    """Writes what the panel edits (watches, groups, limits); other keys stay as in the file.

    Comments are lost, so every previous version is copied to backup_dir first.
    """
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    raw["watches"] = [w.model_dump(exclude_defaults=True) for w in cfg.watches]
    raw["groups"] = cfg.groups
    raw["limits"] = cfg.limits.model_dump()
    text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, width=1000)
    # shortcut: backups are never pruned (a few KB each), prune if the folder ever gets big
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    shutil.copyfile(path, Path(backup_dir) / f"config-{stamp}.yaml")
    # Written in place: config.yaml is a single-file Docker mount, which cannot be renamed over
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def load_secrets(env: dict[str, str] | None = None) -> Secrets:
    env = os.environ if env is None else env
    fields = Secrets.model_fields
    return Secrets.model_validate(
        {k.lower(): v for k, v in env.items() if k.lower() in fields and v != ""}
    )
