"""Local web panel: edit watches, groups and limits, and see what was evaluated and why.

No login: it is published on 127.0.0.1 only. What protects it from other sites open in the same
browser is the Host check (DNS rebinding) and the Origin + JSON checks on every change (CSRF).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
import yaml
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from dealwatch.config import AppConfig, Limits, Watch, load_config, save_config
from dealwatch.pipeline import HISTORY_DAYS, product_key
from dealwatch.storage import EVALUATED_STAGES
from dealwatch.triage import TriageResult

log = logging.getLogger(__name__)

WEB = Path(__file__).parent / "web"
MAX_DEALS = 1000
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-cache",
}


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                extra = [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]
                message["headers"] = [*message["headers"], *extra]
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def read_json(request: Request) -> dict:
    """Body of a change. Rejects what a page from another site could make the browser send."""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Pedido de outro site recusado.")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Envie JSON.")
    try:
        body = await request.json()
    except ValueError as e:
        raise HTTPException(400, "JSON inválido.") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON inválido.")
    return body


def parse_group(text: object) -> str | int:
    value = str(text or "").strip()
    if not value:
        raise HTTPException(400, "Informe o @canal, o link t.me ou o id do grupo.")
    return int(value) if re.fullmatch(r"-?\d+", value) else value


def invalid(e: ValidationError) -> str:
    fields = sorted({".".join(str(p) for p in err["loc"]) or err["msg"] for err in e.errors()})
    return "Valor inválido: " + ", ".join(fields)


class Panel:
    def __init__(self, config_path, backup_dir, storage, pipeline, bot, listener):
        self.config_path = config_path
        self.backup_dir = backup_dir
        self.storage = storage
        self.pipeline = pipeline
        self.bot = bot
        self.listener = listener
        self.lock = asyncio.Lock()  # one read-change-write of config.yaml at a time
        self.app = Starlette(
            routes=[
                Route("/", self.index),
                Route("/api/state", self.state),
                Route("/api/deals", self.deals),
                Route("/api/deals/{id:int}", self.deal),
                Route("/api/pause", self.pause, methods=["POST"]),
                Route("/api/watches", self.save_watch, methods=["PUT"]),
                Route("/api/watches", self.delete_watch, methods=["DELETE"]),
                Route("/api/watches/enabled", self.enable_watch, methods=["PUT"]),
                Route("/api/groups", self.add_group, methods=["POST"]),
                Route("/api/groups", self.remove_group, methods=["DELETE"]),
                Route("/api/limits", self.save_limits, methods=["PUT"]),
                Mount("/static", StaticFiles(directory=WEB)),
            ],
            middleware=[
                Middleware(SecurityHeaders),
                Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]),
            ],
            exception_handlers={HTTPException: self.error},
        )

    async def serve(self) -> None:
        host = os.environ.get("PANEL_HOST", "127.0.0.1")  # 0.0.0.0 only inside the container
        port = int(os.environ.get("PANEL_PORT", "8787"))
        config = uvicorn.Config(
            self.app,
            host=host,
            port=port,
            log_config=None,  # keep the service's JSON logs
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=2,
        )
        log.info("Painel no ar", extra={"fields": {"url": f"http://localhost:{port}"}})
        await uvicorn.Server(config).serve()

    @staticmethod
    async def error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    # --- reading ----------------------------------------------------------------
    async def index(self, request: Request) -> FileResponse:
        return FileResponse(WEB / "index.html")

    def _state(self) -> dict:
        cfg = self.pipeline.cfg
        day = self.storage.day_counters()
        stages = day["stages"]
        return {
            "paused": self.storage.is_paused(),
            "problem": self.listener.problem,
            "day": {
                "messages": sum(stages.values()),
                "evaluated": sum(stages.get(s, 0) for s in EVALUATED_STAGES),
                "judged": self.storage.judge_calls_today(),
                "judged_hour": self.storage.judge_calls_since(3600),
                "notified": day["notified"],
                "errors": stages.get("error", 0),
            },
            "watches": [w.model_dump() for w in cfg.watches],
            "groups": [
                {"id": g, "title": self.listener.title(g), "error": self.listener.errors.get(g)}
                for g in cfg.groups
            ],
            "limits": cfg.limits.model_dump(),
            "paid": cfg.provider == "anthropic",
        }

    async def state(self, request: Request) -> JSONResponse:
        return JSONResponse(self._state())

    @staticmethod
    def _row(r) -> dict:
        tri = json.loads(r["triage_json"]) if r["triage_json"] else {}
        name = tri.get("product") or " ".join(x for x in (tri.get("brand"), tri.get("model")) if x)
        return {
            "id": r["id"],
            "ts": r["ts"],
            "stage": r["stage"],
            "decision": r["decision"],
            "reason": r["reason"],
            "notified": bool(r["notified"]),
            "product": name or " ".join((r["text"] or "").split())[:80],
            "store": tri.get("store"),
            "watch": tri.get("watch"),
            "price": tri.get("price_brl"),
        }

    async def deals(self, request: Request) -> JSONResponse:
        q = request.query_params
        try:
            limit = min(max(int(q.get("limit", 100)), 1), MAX_DEALS)
        except ValueError as e:
            raise HTTPException(400, "Limite inválido.") from e
        rows = self.storage.list_evaluations(
            watch=q.get("watch", ""),
            result=q.get("result", ""),
            duplicates=q.get("duplicates") == "1",
            prefiltered=q.get("prefiltered") == "1",
            limit=limit + 1,  # one more tells whether "show more" makes sense
        )
        return JSONResponse(
            {
                "deals": [self._row(r) for r in rows[:limit]],
                "more": len(rows) > limit and limit < MAX_DEALS,
            }
        )

    async def deal(self, request: Request) -> JSONResponse:
        r = self.storage.evaluation(request.path_params["id"])
        if r is None:
            raise HTTPException(404, "Oferta não encontrada.")
        triage = json.loads(r["triage_json"]) if r["triage_json"] else None
        history = []
        if triage:
            t = TriageResult.model_validate(triage)
            if key := product_key(t):
                history = self.storage.seen_prices(*key, t.price_brl, HISTORY_DAYS)
        return JSONResponse(
            {
                **self._row(r),
                "chat": self.listener.chat_titles().get(r["chat"], r["chat"]),
                "text": r["text"],
                "url": (triage or {}).get("url") or r["url"],
                "triage": triage,
                "judge": json.loads(r["judge_json"]) if r["judge_json"] else None,
                "history": history,
            }
        )

    # --- changing ---------------------------------------------------------------
    async def pause(self, request: Request) -> JSONResponse:
        body = await read_json(request)
        if not isinstance(body.get("paused"), bool):
            raise HTTPException(400, "Informe paused: true ou false.")
        self.storage.set_paused(body["paused"])
        return JSONResponse(self._state())

    async def _change(self, change: Callable[[AppConfig], None]) -> JSONResponse:
        """Applies one change over the file as it is now, so edits made by hand are kept."""
        async with self.lock:
            try:
                cfg = load_config(self.config_path)
            except (OSError, yaml.YAMLError, ValidationError) as e:
                log.exception("config.yaml inválido")
                raise HTTPException(
                    409, "O config.yaml está inválido ou ilegível. Corrija o arquivo e tente aqui."
                ) from e
            try:
                change(cfg)
                cfg.provider = self.pipeline.cfg.provider  # validate for the one running
                cfg = AppConfig.model_validate(cfg.model_dump())
            except ValidationError as e:
                raise HTTPException(400, invalid(e)) from e
            # everything that can fail comes before the service starts using the new config
            if self.listener.ready:
                try:
                    await self.listener.resolve_all(cfg.groups)
                except ConnectionError as e:
                    raise HTTPException(503, "O Telegram está desconectado.") from e
            try:
                save_config(self.config_path, cfg, self.backup_dir)
            except OSError as e:
                log.exception("Falha ao gravar o config.yaml")
                raise HTTPException(500, "Não foi possível gravar o config.yaml.") from e
            # model and provider settings only change on restart
            live = self.pipeline.cfg.model_copy(
                update={"watches": cfg.watches, "groups": cfg.groups, "limits": cfg.limits}
            )
            self.pipeline.apply(live)
            self.bot.limits = live.limits
            if self.listener.ready:
                self.listener.apply(live.groups)
            else:
                self.listener.groups = live.groups
        log.info("Configuração alterada pelo painel")
        return JSONResponse(self._state())

    @staticmethod
    def _find(cfg: AppConfig, name: object) -> int:
        for i, w in enumerate(cfg.watches):
            if w.name == name:
                return i
        raise HTTPException(404, "Este interesse não existe mais. Recarregue a página.")

    async def save_watch(self, request: Request) -> JSONResponse:
        body = await read_json(request)
        try:
            watch = Watch.model_validate(body.get("watch"))
        except ValidationError as e:
            raise HTTPException(400, invalid(e)) from e
        low, high = watch.min_price_brl, watch.max_price_brl
        if low is not None and high is not None and low > high:
            raise HTTPException(400, "O preço mínimo é maior que o máximo.")
        original = body.get("original")  # null = new

        def change(cfg: AppConfig) -> None:
            if any(w.name == watch.name and w.name != original for w in cfg.watches):
                raise HTTPException(400, "Já existe um interesse com este nome.")
            if original is None:
                cfg.watches.append(watch)
            else:
                cfg.watches[self._find(cfg, original)] = watch

        return await self._change(change)

    async def enable_watch(self, request: Request) -> JSONResponse:
        body = await read_json(request)
        if not isinstance(body.get("enabled"), bool):
            raise HTTPException(400, "Informe enabled: true ou false.")

        def change(cfg: AppConfig) -> None:
            cfg.watches[self._find(cfg, body.get("name"))].enabled = body["enabled"]

        return await self._change(change)

    async def delete_watch(self, request: Request) -> JSONResponse:
        body = await read_json(request)

        def change(cfg: AppConfig) -> None:
            i = self._find(cfg, body.get("name"))
            if len(cfg.watches) == 1:
                raise HTTPException(
                    400, "É preciso ter ao menos um interesse. Desligue este em vez de excluir."
                )
            del cfg.watches[i]

        return await self._change(change)

    async def add_group(self, request: Request) -> JSONResponse:
        group = parse_group((await read_json(request)).get("group"))
        if not self.listener.ready:
            raise HTTPException(503, self.listener.problem or "O Telegram está desconectado.")
        try:
            entity = await self.listener.resolve(group)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except ConnectionError as e:
            raise HTTPException(503, "O Telegram está desconectado.") from e
        if getattr(entity, "left", False):  # found, but its messages would never arrive
            raise HTTPException(400, "Sua conta não participa deste grupo. Entre nele no Telegram.")

        def change(cfg: AppConfig) -> None:
            known = [self.listener.entities.get(g) for g in cfg.groups]
            if group in cfg.groups or any(e is not None and e.id == entity.id for e in known):
                raise HTTPException(400, "Este grupo já está na lista.")
            self.listener.entities[group] = entity
            cfg.groups.append(group)

        return await self._change(change)

    async def remove_group(self, request: Request) -> JSONResponse:
        group = (await read_json(request)).get("group")

        def change(cfg: AppConfig) -> None:
            if group not in cfg.groups:
                raise HTTPException(404, "Este grupo não está mais na lista. Recarregue a página.")
            cfg.groups.remove(group)

        return await self._change(change)

    async def save_limits(self, request: Request) -> JSONResponse:
        body = await read_json(request)
        try:
            limits = Limits.model_validate(body)
        except ValidationError as e:
            raise HTTPException(400, invalid(e)) from e
        return await self._change(lambda cfg: setattr(cfg, "limits", limits))
