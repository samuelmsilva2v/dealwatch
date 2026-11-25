"""Entry point: `tvdeals run`, `tvdeals login`, `tvdeals --dry-run fixtures/messages.json`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime

from tvdeals.config import AppConfig, load_config, load_secrets
from tvdeals.dedupe import UrlResolver
from tvdeals.filters import extract_urls
from tvdeals.judge import Judge
from tvdeals.listener import IncomingMessage
from tvdeals.storage import Storage
from tvdeals.triage import Triager

log = logging.getLogger("tvdeals")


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


def build_pipeline(cfg: AppConfig, storage: Storage, claude, resolver, notifier):
    from tvdeals.pipeline import Pipeline

    return Pipeline(
        cfg,
        storage,
        resolver,
        Triager(claude, cfg.models.triage, storage),
        Judge(claude, cfg.models.judge, storage, cfg.tv_profile),
        notifier,
    )


async def dry_run(path: str) -> int:
    """Runs fixtures through the real pipeline with a mocked Claude, no Telegram, no network."""
    from tvdeals.fakes import FakeAnthropic
    from tvdeals.notifier import ConsoleNotifier

    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    cfg = AppConfig.model_validate(data["config"])
    setup_logging(os.environ.get("LOG_LEVEL", "WARNING"))
    storage = Storage(":memory:")
    claude = FakeAnthropic()
    notifier = ConsoleNotifier()
    pipeline = build_pipeline(cfg, storage, claude, UrlResolver(offline=True), notifier)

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
        if "decision" in exp:
            ok = ok and out.decision == exp["decision"]
        failures += not ok
        print(
            f"{'OK ' if ok else 'ERR'} {fx['id']:<28} stage={out.stage:<9} "
            f"decision={out.decision:<11} aviso={'sim' if out.notified else 'não'} "
            f"chamadas_api={paid}  {out.reason}"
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

    from tvdeals.listener import build_client, listen
    from tvdeals.notifier import TelegramBot

    cfg = load_config(config_path)
    setup_logging(cfg.log_level)
    secrets = load_secrets()
    storage = Storage(os.environ.get("DB_PATH", "data/tvdeals.db"))
    claude = anthropic.AsyncAnthropic(
        api_key=secrets.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180.0
    )
    resolver = UrlResolver()
    bot = TelegramBot(
        secrets.bot_token.get_secret_value(), secrets.bot_chat_id, storage, cfg.limits
    )
    pipeline = build_pipeline(cfg, storage, claude, resolver, bot)
    client = build_client(secrets)
    log.info("Iniciando tvdeals", extra={"fields": {"groups": len(cfg.groups)}})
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
    parser = argparse.ArgumentParser(prog="tvdeals", description="Monitor de promoções de TV")
    parser.add_argument("command", nargs="?", choices=["run", "login"], default="run")
    parser.add_argument("--config", default=os.environ.get("CONFIG_PATH", "config.yaml"))
    parser.add_argument("--dry-run", metavar="FIXTURES_JSON", help="processa fixtures localmente")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252

    if args.dry_run:
        sys.exit(asyncio.run(dry_run(args.dry_run)))
    if args.command == "login":
        from tvdeals.listener import login

        asyncio.run(login(load_secrets()))
        return
    asyncio.run(run_service(args.config))


if __name__ == "__main__":
    main()
