"""Entry point: `dealwatch run`, `dealwatch login`, `dealwatch --dry-run fixtures/messages.json`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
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


async def warm_up(cfg: AppConfig) -> None:
    """Load the model at startup so the first deal does not wait minutes for a cold load."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=cfg.local.timeout_s) as http:
            await http.post(
                cfg.local.base_url.rstrip("/") + "/api/generate",
                json={
                    "model": cfg.local.triage_model,
                    "prompt": "",
                    "keep_alive": cfg.local.keep_alive,
                    "options": {"num_ctx": cfg.local.num_ctx},  # same ctx as real calls: no reload
                },
            )
        log.info("Modelo carregado na GPU", extra={"fields": {"model": cfg.local.triage_model}})
    except httpx.HTTPError as e:
        log.warning("Pré-carga do modelo falhou", extra={"fields": {"error": str(e)}})


async def check_ollama(cfg: AppConfig) -> bool:
    """Warn early if the server or models are missing; detect vision. Returns False if unusable.

    Never exits: in the service, Ollama may simply start later.
    """
    import httpx

    base = cfg.local.base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            tags = (await http.get(f"{base}/api/tags")).json()
            have = {m.get("name") for m in tags.get("models", [])}
            ok = True
            for model in {cfg.local.triage_model, cfg.local.judge_model}:
                if model not in have and f"{model}:latest" not in have:
                    log.error("Modelo não baixado no Ollama", extra={"fields": {"model": model}})
                    ok = False
            if ok:
                show = await http.post(f"{base}/api/show", json={"model": cfg.local.triage_model})
                caps = show.json().get("capabilities") or []
                cfg.local.vision = "vision" in caps
                if not cfg.local.vision:
                    log.warning(
                        "Modelo de triagem sem visão: ofertas só com imagem serão triadas "
                        "apenas pela legenda",
                        extra={"fields": {"model": cfg.local.triage_model}},
                    )
            return ok
    except (httpx.HTTPError, ValueError) as e:
        log.error("Ollama inacessível", extra={"fields": {"url": base, "error": str(e)}})
        return False


def live_check(out, exp: dict, image_only: bool) -> tuple[bool, str]:
    """What a real model must get right; verdicts themselves depend on the search results.

    - free stages (prefilter, dedupe) must match exactly;
    - a post that should NOT notify must not notify (rejected in triage, rules or judge: all fine);
    - a post that SHOULD notify must reach the judge under the right watch.
    """
    if out.stage == "error":
        return False, ""
    if exp["stage"] in ("prefilter", "duplicate") or out.stage in ("prefilter", "duplicate"):
        return out.stage == exp["stage"], ""
    if not exp.get("notified"):
        return not out.notified, ""
    if image_only and out.stage != "judge":
        return True, "  [sem foto real na fixture: preço só na imagem]"
    ok = out.stage == "judge" and (out.watch == exp["watch"] if "watch" in exp else True)
    return ok, ""


def live_pipeline(cfg: AppConfig, storage: Storage, notifier):
    """Real model backend (Ollama/SearXNG or Claude) without Telegram."""
    claude = None
    if cfg.provider == "anthropic":
        import anthropic

        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise SystemExit("provider: anthropic exige ANTHROPIC_API_KEY no ambiente")
        claude = anthropic.AsyncAnthropic(api_key=key, max_retries=4, timeout=180.0)
    return build_pipeline(cfg, storage, UrlResolver(), notifier, claude=claude)


def apply_overrides(cfg: AppConfig, config_path: str | None, model: str | None) -> None:
    """Live runs over fixtures take backend settings (models, URLs) from config.yaml if present."""
    if config_path and os.path.exists(config_path):
        user = load_config(config_path)
        cfg.local, cfg.models = user.local, user.models
        if cfg.provider != user.provider:
            cfg.provider = user.provider
    if model:
        cfg.local.triage_model = cfg.local.judge_model = model


async def try_message(text: str, config_path: str, model: str | None) -> int:
    """Runs one pasted message through the real pipeline and prints every step."""
    from dealwatch.notifier import ConsoleNotifier

    path = config_path if os.path.exists(config_path) else "config.example.yaml"
    if path != config_path:
        print(f"{config_path} não existe; usando os interesses de exemplo de {path}\n")
    cfg = load_config(path)
    if model:
        cfg.local.triage_model = cfg.local.judge_model = model
    setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
    if cfg.provider == "local" and not await check_ollama(cfg):
        return 1
    storage = Storage(":memory:")
    pipeline = live_pipeline(cfg, storage, ConsoleNotifier())
    started = time.monotonic()
    out = await pipeline.process(
        IncomingMessage(chat="try", msg_id=0, text=text, urls=extract_urls(text))
    )
    row = storage.db.execute("SELECT * FROM evaluations ORDER BY id DESC LIMIT 1").fetchone()
    print(f"\nEtapa: {out.stage} | decisão: {out.decision} | interesse: {out.watch or '-'}")
    print(f"Motivo: {out.reason}")
    for title, col in (("Triagem", "triage_json"), ("Julgamento", "judge_json")):
        if row and row[col]:
            print(f"\n{title}:\n{json.dumps(json.loads(row[col]), ensure_ascii=False, indent=2)}")
    print(f"\nTempo total: {time.monotonic() - started:.1f}s")
    return 0


async def dry_run(
    path: str,
    provider: str | None = None,
    live: bool = False,
    config_path: str | None = None,
    model: str | None = None,
) -> int:
    """Runs fixtures through the real pipeline, no Telegram.

    Default: mocked model, no network. live=True: the real model/search from config.yaml; judge
    verdicts then depend on the model, so only the stage and the chosen watch are checked.
    """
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
    if live:
        apply_overrides(cfg, config_path, model)
        if provider:
            cfg.provider = provider
        if cfg.provider == "local" and not await check_ollama(cfg):
            return 1
        claude = None
        pipeline = live_pipeline(cfg, storage, notifier)
        backend = cfg.local.triage_model if cfg.provider == "local" else cfg.models.judge
        print(f"provider: {cfg.provider} (AO VIVO, modelo {backend})", end="\n\n")
    elif cfg.provider == "local":
        claude = FakeLocal()
        http = httpx.AsyncClient(transport=httpx.MockTransport(claude.handle))
        pipeline = build_pipeline(cfg, storage, UrlResolver(offline=True), notifier, http=http)
    else:
        claude = FakeAnthropic()
        pipeline = build_pipeline(cfg, storage, UrlResolver(offline=True), notifier, claude=claude)
    if not live:
        print(f"provider: {cfg.provider}", end="\n\n")

    failures = 0
    for fx in data["messages"]:
        if claude:
            claude.next = {"triage": fx.get("mock_triage"), "judge": fx.get("mock_judge")}
        # fixtures carry no real photo; live runs triage those from the caption only
        image = b"\xff\xd8fake-jpeg" if fx.get("image") and not live else None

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
        calls_before = storage.db.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0]
        started = time.monotonic()
        out = await pipeline.process(msg)
        elapsed = time.monotonic() - started
        calls = storage.db.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] - calls_before
        exp = fx["expect"]
        note = ""
        if live:
            ok, note = live_check(out, exp, image_only=bool(fx.get("image")))
        else:
            ok = out.stage == exp["stage"]
            ok = ok and (out.watch == exp["watch"] if "watch" in exp else True)
            ok = ok and out.notified == exp.get("notified", False)
            ok = ok and (out.decision == exp["decision"] if "decision" in exp else True)
        failures += not ok
        timing = f" {elapsed:5.1f}s" if live else ""
        print(
            f"{'OK ' if ok else 'ERR'} {fx['id']:<31} stage={out.stage:<9} "
            f"decision={out.decision:<9} interesse={out.watch or '-':<13} "
            f"aviso={'sim' if out.notified else 'não'} chamadas_modelo={calls}{timing}  "
            f"{out.reason}{note}"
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

    from dealwatch.listener import Listener, build_client
    from dealwatch.notifier import TelegramBot
    from dealwatch.panel import Panel

    cfg = load_config(config_path)
    setup_logging(cfg.log_level)
    secrets = load_secrets()
    db_path = os.environ.get("DB_PATH", "data/dealwatch.db")
    storage = Storage(db_path)
    claude = None
    if cfg.provider == "anthropic":
        if secrets.anthropic_api_key is None:
            raise SystemExit("provider: anthropic exige ANTHROPIC_API_KEY no .env")
        claude = anthropic.AsyncAnthropic(
            api_key=secrets.anthropic_api_key.get_secret_value(), max_retries=4, timeout=180.0
        )
    elif await check_ollama(cfg):
        warm = asyncio.create_task(warm_up(cfg))  # noqa: F841  (kept referenced while it runs)
    resolver = UrlResolver()
    bot = TelegramBot(
        secrets.bot_token.get_secret_value(), secrets.bot_chat_id, storage, cfg.limits, cfg.models
    )
    pipeline = build_pipeline(cfg, storage, resolver, bot, claude=claude)
    client = build_client(secrets)
    listener = Listener(client, cfg.groups, pipeline.process)
    backups = os.path.join(os.path.dirname(os.path.abspath(db_path)), "config-backups")
    panel = Panel(config_path, backups, storage, pipeline, bot, listener)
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
    tasks = [asyncio.create_task(c) for c in (listener.run(), panel.serve(), bot.poll_commands())]
    try:
        # Any of them ending (Telegram gone, stop signal caught by the panel) ends the service
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await resolver.aclose()
        await bot.aclose()
        await client.disconnect()
    log.warning("Encerrando (Telegram desconectado ou parada pedida)")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="dealwatch", description="Monitor de promoções do Telegram"
    )
    parser.add_argument("command", nargs="?", choices=["run", "login"], default="run")
    parser.add_argument("--config", default=os.environ.get("CONFIG_PATH", "config.yaml"))
    parser.add_argument("--dry-run", metavar="FIXTURES_JSON", help="processa fixtures localmente")
    parser.add_argument(
        "--live", action="store_true", help="com --dry-run: usa o modelo de verdade, sem mocks"
    )
    parser.add_argument("--try", dest="try_text", metavar="TEXTO", help="testa uma mensagem")
    parser.add_argument("--model", help="modelo do Ollama para --live/--try (triagem e juiz)")
    parser.add_argument(
        "--provider", choices=["local", "anthropic"], help="sobrescreve o provider no dry-run"
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252

    if args.try_text:
        sys.exit(asyncio.run(try_message(args.try_text, args.config, args.model)))
    if args.dry_run:
        sys.exit(
            asyncio.run(dry_run(args.dry_run, args.provider, args.live, args.config, args.model))
        )
    if args.command == "login":
        from dealwatch.listener import login

        asyncio.run(login(load_secrets()))
        return
    asyncio.run(run_service(args.config))


if __name__ == "__main__":
    main()
