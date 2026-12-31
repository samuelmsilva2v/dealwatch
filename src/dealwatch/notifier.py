"""Bot API notifications and commands (/status, /pause, /resume, /last). Bot account only."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from html import escape

import httpx

from dealwatch.config import Limits, Models, Watch
from dealwatch.costs import claude_equivalent
from dealwatch.judge import Verdict
from dealwatch.storage import Storage, _tz
from dealwatch.triage import TriageResult, brl

log = logging.getLogger(__name__)

HEADLINE = {
    "great": "🔥 Promoção de verdade: ótima",
    "good": "✅ Promoção de verdade: boa",
    "ok": "🟡 Não é promoção: preço de mercado",
    "bad": "❌ Oferta ruim",
}


def format_deal(t: TriageResult, v: Verdict, watch: Watch) -> str:
    e = escape
    title = t.product or " ".join(x for x in (t.brand, t.model) if x) or watch.name
    model = f" ({e(t.model)})" if t.model and t.model not in title else ""
    lines = [
        f"<b>{HEADLINE[v.verdict]}</b> · {e(watch.name)} (confiança {v.confidence:.0%})",
        f"🛍️ {e(title)}{model}",
    ]
    if v.verdict == "ok":
        lines.insert(
            1,
            "<i>Preço justo, não abaixo do mercado. Avisado porque o interesse aceita "
            "ofertas ok (min_verdict: ok).</i>",
        )
    if t.specs:
        lines.append("📋 " + e(" · ".join(t.specs[:6])))
    lines.append(f"💰 <b>{brl(t.price_brl)}</b> em {e(t.store or 'loja não informada')}")
    if v.reference_price_brl:
        pct = v.savings_pct
        saving = "" if pct is None else f" ({abs(pct):.0f}% {'abaixo' if pct >= 0 else 'acima'})"
        lines.append(f"📉 Referência: {brl(v.reference_price_brl)}{saving}")
    if t.coupon:
        lines.append(f"🏷️ Cupom: <code>{e(t.coupon)}</code>")
    if v.reasons:
        lines.append("\n<b>Motivos</b>\n" + "\n".join(f"• {e(r)}" for r in v.reasons[:4]))
    if v.caveats:
        lines.append("\n<b>Ressalvas</b>\n" + "\n".join(f"⚠️ {e(c)}" for c in v.caveats[:4]))
    if t.url:
        lines.append(f'\n<a href="{e(t.url, quote=True)}">Abrir oferta</a>')
    return "\n".join(lines)


def format_status(storage: Storage, limits: Limits, models: Models | None = None) -> str:
    c = storage.day_counters()
    s = c["stages"]
    judge_hour = storage.judge_calls_since(3600)
    judge_day = storage.judge_calls_today()
    tokens_in = sum(x["in"] for x in c["calls"].values())
    tokens_out = sum(x["out"] for x in c["calls"].values())
    return "\n".join(
        [
            "<b>Status de hoje</b>" + (" — ⏸️ PAUSADO" if storage.is_paused() else ""),
            f"Mensagens vistas: {sum(s.values())}",
            f"Descartadas no pré-filtro: {s.get('prefilter', 0)}",
            f"Repetidas: {s.get('duplicate', 0)}",
            f"Triadas: {c['calls'].get('triage', {}).get('count', 0)}",
            f"Sem interesse correspondente: {s.get('triage', 0)}",
            f"Fora das regras (preço, marca, requisitos): {s.get('profile', 0)}",
            f"Julgadas: {judge_day}/{limits.judge_per_day} hoje, "
            f"{judge_hour}/{limits.judge_per_hour} na última hora"
            if limits.judge_limit
            else f"Julgadas: {judge_day} hoje, {judge_hour} na última hora (sem limite)",
            f"Barradas por limite: {s.get('limit', 0)}",
            f"Avisos enviados: {c['notified']}",
            f"Erros: {s.get('error', 0)}",
            f"Tokens: {tokens_in} entrada / {tokens_out} saída",
            f"Custo real: US$ {c['cost_usd']:.4f}",
            f"Na API da Claude seria: ~US$ {claude_equivalent(c['calls'], models or Models()):.3f} "
            "(estimativa)",
        ]
    )


def format_last(storage: Storage) -> str:
    rows = storage.last_evaluations(5)
    if not rows:
        return "Nenhuma avaliação ainda."
    out = ["<b>Últimas avaliações</b>"]
    for r in rows:
        when = datetime.fromtimestamp(r["ts"], _tz()).strftime("%d/%m %H:%M")
        tri = json.loads(r["triage_json"]) if r["triage_json"] else {}
        name = tri.get("product") or " ".join(x for x in (tri.get("brand"), tri.get("model")) if x)
        name = name or r["text"][:40]
        if tri.get("watch"):
            name = f"[{tri['watch']}] {name}"
        price = brl(tri.get("price_brl")) if tri else ""
        bell = " 🔔" if r["notified"] else ""
        out.append(
            f"\n{when} · <b>{escape(r['decision'])}</b>{bell} · {escape(name)} {price}\n"
            f"<i>{escape(r['reason'] or '')}</i>"
        )
    return "\n".join(out)


def command_reply(
    command: str, storage: Storage, limits: Limits, models: Models | None = None
) -> str:
    cmd = command.strip().split()[0].split("@")[0].lower() if command.strip() else ""
    if cmd == "/status":
        return format_status(storage, limits, models)
    if cmd == "/pause":
        storage.set_paused(True)
        return "⏸️ Pausado. Nenhuma mensagem será avaliada até /resume."
    if cmd == "/resume":
        storage.set_paused(False)
        return "▶️ Retomado."
    if cmd == "/last":
        return format_last(storage)
    return "Comandos: /status, /pause, /resume, /last"


class ConsoleNotifier:
    """Used by --dry-run: prints instead of sending."""

    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)
        print("\n--- aviso que seria enviado ---\n" + text + "\n-------------------------------")


class TelegramBot:
    def __init__(self, token: str, chat_id: int, storage: Storage, limits: Limits, models: Models):
        self.base = f"https://api.telegram.org/bot{token}"  # never log this URL
        self.chat_id = chat_id
        self.storage = storage
        self.limits = limits
        self.models = models
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=40.0))

    async def _call(self, method: str, attempts: int = 4, **payload) -> dict:
        delay = 1.0
        for attempt in range(1, attempts + 1):
            try:
                r = await self.http.post(f"{self.base}/{method}", json=payload)
                data = r.json()
                if data.get("ok"):
                    return data
                retry_after = (data.get("parameters") or {}).get("retry_after")
                if r.status_code < 500 and r.status_code != 429:
                    raise RuntimeError(f"Bot API {method}: {data.get('description')}")
                delay = max(delay, retry_after or 0)
            except (httpx.HTTPError, ValueError) as e:
                log.warning(
                    "Falha na Bot API",
                    extra={
                        "fields": {"method": method, "attempt": attempt, "error": type(e).__name__}
                    },
                )
            if attempt < attempts:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
        raise RuntimeError(f"Bot API {method} failed after {attempts} attempts")

    async def send(self, text: str) -> None:
        await self._call(
            "sendMessage",
            chat_id=self.chat_id,
            text=text,
            parse_mode="HTML",
            link_preview_options={"is_disabled": False},
        )

    async def poll_commands(self) -> None:
        offset = None
        while True:
            try:
                data = await self._call(
                    "getUpdates", attempts=1, timeout=30, offset=offset, allowed_updates=["message"]
                )
            except Exception:
                await asyncio.sleep(5)
                continue
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message") or {}
                if (msg.get("chat") or {}).get("id") != self.chat_id:
                    continue  # only the owner may command the bot
                text = msg.get("text") or ""
                if text.startswith("/"):
                    log.info("Comando recebido", extra={"fields": {"command": text.split()[0]}})
                    try:
                        await self.send(command_reply(text, self.storage, self.limits, self.models))
                    except Exception:
                        log.exception("Falha ao responder comando")

    async def aclose(self) -> None:
        await self.http.aclose()
