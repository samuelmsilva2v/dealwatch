"""Per-message pipeline: prefilter, dedupe, triage+match, rules, limits, judge, notify."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from dealwatch.config import AppConfig
from dealwatch.dedupe import UrlResolver, dedupe_key, is_landing_page
from dealwatch.filters import Prefilter, extract_price, normalize
from dealwatch.judge import Judge, over_limit, should_notify
from dealwatch.listener import IncomingMessage
from dealwatch.notifier import format_deal
from dealwatch.storage import Storage
from dealwatch.triage import Triager, TriageResult, brl, profile_matches

log = logging.getLogger(__name__)


PRICE_DROP = 0.02  # a repost of a judged product is judged again only if at least 2% cheaper
HISTORY_DAYS = 30  # channel price history shown to the judge


def full_model_code(model: str | None, text: str) -> str | None:
    """'P7l' when the post also says '75P7l': use the full code, it carries the screen size."""
    if not model or len(model.split()) != 1:
        return model
    m = re.search(r"\b(\d{2,3})" + re.escape(model) + r"\b", text, re.IGNORECASE)
    return m.group(1) + model if m else model


def product_key(t: TriageResult) -> tuple[str, str] | None:
    """(brand, model code) when the post names a real model code, else None."""

    def squash(s: str | None) -> str:
        return "".join(c for c in normalize(s or "") if c.isalnum())

    if len((t.model or "").split()) != 1:  # a code is one token; '55" QLED UHD' is a description
        return None
    brand = squash(t.brand)
    model = squash(t.model).replace("4k", "").replace("8k", "")  # 'model: 50" 4K' is no code
    has_code = any(c.isdigit() for c in model) and any(c.isalpha() for c in model)
    return (brand, model) if brand and len(model) >= 3 and has_code else None


@dataclass
class Outcome:
    stage: str
    decision: str
    reason: str = ""
    notified: bool = False
    watch: str | None = None


class Pipeline:
    def __init__(
        self,
        cfg: AppConfig,
        storage: Storage,
        resolver: UrlResolver,
        triager: Triager,
        judge: Judge,
        notifier,
    ):
        self.storage = storage
        self.resolver = resolver
        self.triager = triager
        self.judge = judge
        self.notifier = notifier
        self.apply(cfg)

    def apply(self, cfg: AppConfig) -> None:
        """Next messages use this config; the ones in progress finish with the old one."""
        self.cfg = cfg
        self.prefilter = Prefilter(cfg.watches)

    async def process(self, msg: IncomingMessage) -> Outcome:
        """Never raises: one bad message must not take the service down."""
        cfg = self.cfg  # the panel may replace self.cfg while this message awaits the model
        ctx = {"chat": msg.chat, "msg_id": msg.msg_id, "edited": msg.edited}
        key = None
        product_row = None
        url = None
        triage = None

        def done(outcome: Outcome, text: str = msg.text, judge: dict | None = None) -> Outcome:
            self.storage.log_evaluation(
                stage=outcome.stage,
                decision=outcome.decision,
                reason=outcome.reason,
                text=text,
                url=url,
                triage=triage.model_dump() if triage else None,
                judge=judge,
                notified=outcome.notified,
                **ctx,
            )
            log.info(
                "Mensagem processada",
                extra={"fields": {**ctx, "stage": outcome.stage, "decision": outcome.decision,
                                  "watch": outcome.watch,
                                  "reason": outcome.reason, "notified": outcome.notified}},
            )  # fmt: skip
            return outcome

        try:
            if self.storage.is_paused():
                return done(Outcome("paused", "skipped", "serviço pausado"), text=msg.text[:300])
            candidates = self.prefilter.candidates(msg.text)
            if not candidates:
                return done(Outcome("prefilter", "discarded", "sem palavra-chave"), msg.text[:300])

            url = await self.resolver.resolve(msg.urls[0]) if msg.urls else None
            price_hint = extract_price(msg.text)
            landing = is_landing_page(url)
            key = dedupe_key(None if landing else url, msg.text)
            if landing:
                url = msg.urls[0]  # the post's own short link still opens the product
            # check+mark run with no await in between, so concurrent reposts can't both pass
            if self.storage.is_duplicate(key, price_hint, cfg.limits.dedupe_hours):
                return done(Outcome("duplicate", "skipped", "repetida nas últimas horas"))
            self.storage.mark_seen(key, price_hint)

            image = await msg.load_image() if msg.has_image and msg.load_image else None
            triage = await self.triager.run(msg.text, url, image, candidates)
            if not triage.is_deal:
                return done(Outcome("triage", "not_deal", "não é uma oferta"))
            watch = cfg.watch(triage.watch)
            if watch is None:
                return done(Outcome("triage", "no_match", "não corresponde a nenhum interesse"))
            triage.model = full_model_code(triage.model, msg.text)
            pkey = product_key(triage)
            price = triage.price_brl
            history = self.storage.seen_prices(*pkey, price, HISTORY_DAYS) if pkey else []
            if pkey and triage.price_brl is not None:  # after the lookup: excludes this post
                self.storage.record_price(*pkey, triage.price_brl, triage.store)
            ok, why = profile_matches(triage, watch)
            if not ok:
                return done(Outcome("profile", "mismatch", why, watch=watch.name))
            if pkey and triage.price_brl is not None:
                prev = self.storage.judged_price(watch.name, *pkey, price, cfg.limits.dedupe_hours)
                if prev is not None and triage.price_brl > prev * (1 - PRICE_DROP):
                    why = f"mesmo produto já avaliado a {brl(prev)}"
                    return done(Outcome("duplicate", "skipped", why, watch=watch.name))
            if limit := over_limit(self.storage, cfg.limits):
                self.storage.forget(key)  # let a later repost try again when budget frees up
                return done(Outcome("limit", "skipped", limit, watch=watch.name))

            if pkey and triage.price_brl is not None:  # reserved before the await: no twin judging
                product_row = self.storage.remember_product(watch.name, *pkey, triage.price_brl)
            verdict = await self.judge.run(triage, msg.text, watch, history)
            notify = should_notify(verdict, cfg.limits, watch)
            if notify:
                await self.notifier.send(format_deal(triage, verdict, watch))
            reason = "; ".join(verdict.reasons[:2]) + f" (confiança {verdict.confidence:.2f})"
            return done(
                Outcome("judge", verdict.verdict, reason, notify, watch=watch.name),
                judge=verdict.model_dump(),
            )
        except Exception as e:
            log.exception("Erro ao processar mensagem", extra={"fields": ctx})
            if key:
                self.storage.forget(key)  # transient failure: allow a retry on repost/edit
            if product_row:
                self.storage.forget_product(product_row)
            try:
                return done(Outcome("error", "error", f"{type(e).__name__}: {e}"[:300]))
            except Exception:
                return Outcome("error", "error", str(e))
