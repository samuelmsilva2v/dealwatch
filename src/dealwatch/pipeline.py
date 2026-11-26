"""Per-message pipeline: prefilter, dedupe, triage+match, rules, limits, judge, notify."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from dealwatch.config import AppConfig
from dealwatch.dedupe import UrlResolver, dedupe_key, is_landing_page
from dealwatch.filters import Prefilter, extract_price
from dealwatch.judge import Judge, over_limit, should_notify
from dealwatch.listener import IncomingMessage
from dealwatch.notifier import format_deal
from dealwatch.storage import Storage
from dealwatch.triage import Triager, profile_matches

log = logging.getLogger(__name__)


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
        self.cfg = cfg
        self.storage = storage
        self.resolver = resolver
        self.triager = triager
        self.judge = judge
        self.notifier = notifier
        self.prefilter = Prefilter(cfg.watches)

    async def process(self, msg: IncomingMessage) -> Outcome:
        """Never raises: one bad message must not take the service down."""
        ctx = {"chat": msg.chat, "msg_id": msg.msg_id, "edited": msg.edited}
        key = None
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
            if self.storage.is_duplicate(key, price_hint, self.cfg.limits.dedupe_hours):
                return done(Outcome("duplicate", "skipped", "repetida nas últimas horas"))
            self.storage.mark_seen(key, price_hint)

            image = await msg.load_image() if msg.has_image and msg.load_image else None
            triage = await self.triager.run(msg.text, url, image, candidates)
            if not triage.is_deal:
                return done(Outcome("triage", "not_deal", "não é uma oferta"))
            watch = self.cfg.watch(triage.watch)
            if watch is None:
                return done(Outcome("triage", "no_match", "não corresponde a nenhum interesse"))
            ok, why = profile_matches(triage, watch)
            if not ok:
                return done(Outcome("profile", "mismatch", why, watch=watch.name))
            if limit := over_limit(self.storage, self.cfg.limits):
                self.storage.forget(key)  # let a later repost try again when budget frees up
                return done(Outcome("limit", "skipped", limit, watch=watch.name))

            verdict = await self.judge.run(triage, msg.text, watch)
            notify = should_notify(verdict, self.cfg.limits, watch)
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
            try:
                return done(Outcome("error", "error", f"{type(e).__name__}: {e}"[:300]))
            except Exception:
                return Outcome("error", "error", str(e))
