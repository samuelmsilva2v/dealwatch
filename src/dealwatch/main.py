"""Entry point: `dealwatch run`, `dealwatch login`, `dealwatch --dry-run fixtures/messages.json`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime

from dealwatch.config import AppConfig, load_config, load_secrets
from dealwatch.dedupe import UrlResolver
from dealwatch.filters import extract_urls
from dealwatch.judge import Judge
from dealwatch.listener import IncomingMessage
from dealwatch.storage import Storage
from dealwatch.triage import Triager

log = logging.getLogger("dealwatch")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level.upper(), handlers=[handler], force=True)
    # httpx logs full request URLs at INFO, and Bot API URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def build_pipeline(cfg: AppConfig, storage: Storage, resolver, notifier, claude=None, http=None):
    """claude: Anthropic client (provider anthropic). http: httpx client for Ollama/SearXNG."""
    from dealwatch.pipeline import Pipeline

    if cfg.provider == "local":
        from dealwatch.local import LocalJudge, LocalTriager, OllamaClient, SearxClient

        ollama = OllamaClient(cfg.local, storage, http)
        searx = SearxClient(cfg.local.searxng_url, http)
        triager = LocalTriager(ollama, cfg.local)
        judge = LocalJudge(ollama, searx, cfg.local)
    else:
        triager = Triager(claude, cfg.models.triage, storage)
        judge = Judge(claude, cfg.models.judge, storage)
    return Pipeline(cfg, storage, resolver, triager, judge, notifier)


async def check_ollama(cfg: AppConfig) -> None:
    """Warn early (without exiting: Ollama may start later) if the server or models are missing."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5) as http:
            tags = (await http.get(cfg.local.base_url.rstrip("/") + "/api/tags")).json()
    except (httpx.HTTPError, ValueError) as e:
        log.error(
            "Ollama inacessível", extra={"fields": {"url": cfg.local.base_url, "error": str(e)}}
        )
        return
    have = {m.get("name") for m in tags.get("models", [])}
    for model in {cfg.local.triage_model, cfg.local.judge_model}:
        if model not in have and f"{model}:latest" not in have:
            log.error("Modelo não baixado no Ollama", extra={"fields": {"model": model}})


async def dry_run(path: str, provider: str | None = None) -> int:
    """Runs fixtures through the real pipeline with a mocked model, no Telegram, no network."""
    import httpx

    from dealwatch.fakes import FakeAnthropic, FakeLocal
    from dealwatch.notifier import ConsoleNotifier

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    cfg = AppConfig.model_validate(data["config"])
    if provider:
        cfg.provider = provider
    setup_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    storage = Storage(":memory:")
    notifier = ConsoleNotifier()
    resolver = UrlResolver(offline=True)
    if cfg.provider == "local":
        claude = FakeLocal()
        http = httpx.AsyncClient(transport=httpx.MockTransport(claude.handle))
        pipeline = build_pipeline(cfg, storage, resolver, notifier, http=http)
    else:
        claude = FakeAnthropic()
        pipeline = build_pipeline(cfg, storage, resolver, notifier, claude=claude)
    print(f"provider: {cfg.provider}", end="\n\n")

    failures = 0
    for fx in data["messages"]:
        claude.next = {"triage": fx.get("mock_triage"), "judge": fx.get("mock_judge")}
        image = b"\xff\xd8fake-jpeg" if fx.get("image") else None

        async def load(img=image):
            return img

        msg = IncomingMessage(
            chat=fx.get("chat", "dry-run"),
            msg_id=fx.get("msg_id", 0),
            text=fx.get("text", ""),
            urls=fx.get("urls") or extract_urls(fx.get("text", "")),  # same as listener
            edited=fx.get("edited", False),
            has_image=image is not None,
            load_image=load,
        )
        before = len(claude.requests)
        out = await pipeline.process(msg)
        paid = len(claude.requests) - before
        exp = fx["expect"]
        ok = out.stage == exp["stage"] and out.notified == exp.get("notified", False)
        for field in ("decision", "watch"):
            if field in exp:
                ok = ok and getattr(out, field) == exp[field]
        failures += not ok
        print(
            f"{'OK ' if ok else 'ERR'} {fx['id']:<31} stage={out.stage:<9} "
            f"decision={out.decision:<9} interesse={out.watch or '-':<13} "
            f"aviso={'sim' if out.notified else 'não'} chamadas_modelo={paid}  {out.reason}"
        )
        if not ok:
            print(f"    esperado: {exp}")
    cost = storage.day_counters()["cost_usd"]
    print(
        f"\n{len(data['messages']) - failures}/{len(data['messages'])} conforme esperado; "
        f"{len(notifier.sent)} avisos; custo simulado US$ {cost:.4f}"
    )
    return 1 if failures else 0


async def run_service(config_path: str) -> None:
    import anthropic

    from dealwatch.listener import build_client, listen
    from dealwatch.notifier import TelegramBot

    cfg = load_config(config_path)
    setup_logging(cfg.log_level)
    secrets = load_secrets()
    storage = Storage(os.environ.get("DB_PATH", "data/dealwatch.db"))
    claude = None
    if cfg.provider == "anthropic":
        if secrets.anthropic_api_key is None:
            raise SystemExit("provider: anthropic exige ANTHROPIC_API_KEY no .env")
        claude = anthropic.AsyncAnthropic(
            api_key=secrets.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180.0
        )
    else:
        await check_ollama(cfg)
    resolver = UrlResolver()
    bot = TelegramBot(
        secrets.bot_token.get_secret_value(), secrets.bot_chat_id, storage, cfg.limits
    )
    pipeline = build_pipeline(cfg, storage, resolver, bot, claude=claude)
    client = build_client(secrets)
    log.info(
        "Iniciando dealwatch",
        extra={
            "fields": {
                "groups": len(cfg.groups),
                "watches": len(cfg.watches),
                "provider": cfg.provider,
            }
        },
    )
    try:
        commands = asyncio.create_task(bot.poll_commands())
        await listen(client, cfg.groups, pipeline.process)
        commands.cancel()
    finally:
        await resolver.aclose()
        await bot.aclose()
        await client.disconnect()
    log.warning("Telegram desconectado; encerrando para o Docker reiniciar")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dealwatch", description="Monitor de promoções de TV")
    parser.add_argument("command", nargs="?", choices=["run", "login"], default="run")
    parser.add_argument("--config", default=os.environ.get("CONFIG_PATH", "config.yaml"))
    parser.add_argument("--dry-run", metavar="FIXTURES_JSON", help="processa fixtures localmente")
    parser.add_argument(
        "--provider", choices=["local", "anthropic"], help="sobrescreve o provider no dry-run"
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252

    if args.dry_run:
        sys.exit(asyncio.run(dry_run(args.dry_run, args.provider)))
    if args.command == "login":
        from dealwatch.listener import login

        asyncio.run(login(load_secrets()))
        return
    asyncio.run(run_service(args.config))


if __name__ == "__main__":
    main()
