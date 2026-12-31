"""Free local checks that run before any model call."""

from __future__ import annotations

import re
import unicodedata

from dealwatch.config import Watch

URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
# R$ 2.999,90 | R$2999 | R$ 2.999 | R$ 49,90
PRICE_RE = re.compile(r"r\$\s*(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{2}))?", re.IGNORECASE)
# Values that are not the product price: installments, coupons, discounts, shipping.
NOT_PRICE_BEFORE = re.compile(
    r"(?:\d+\s*x\s*(?:de\s*)?|cupom\s*(?:de\s*)?|frete\s*(?:de\s*)?"
    r"|economi[az]e?\s*(?:de\s*)?|desconto\s*(?:de\s*)?)$"
)
NOT_PRICE_AFTER = re.compile(r"^\s*(?:off\b|de\s+desconto|desconto|de\s+cashback|cashback)")


def normalize(text: str) -> str:
    """Lowercase and strip accents so 'Televisão' matches 'televisao'."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def compile_keywords(keywords: list[str]) -> re.Pattern:
    words = sorted({normalize(k).strip() for k in keywords if k.strip()}, key=len, reverse=True)
    if not words:
        return re.compile(r"(?!x)x")  # matches nothing
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b")


class Prefilter:
    """Keyword match per watch. Returns the watches a message could be about."""

    def __init__(self, watches: list[Watch]):
        self.rules = [(w, compile_keywords(w.keywords)) for w in watches if w.enabled]

    def candidates(self, text: str) -> list[Watch]:
        if not text:
            return []
        norm = normalize(URL_RE.sub(" ", text))  # don't match keywords inside URLs
        return [w for w, rx in self.rules if rx.search(norm)]


def extract_urls(text: str) -> list[str]:
    return [u.rstrip(".,;!?*_") for u in URL_RE.findall(text or "")]


def extract_price(text: str) -> float | None:
    """Best guess of the cash price: lowest R$ value that is not installment/coupon/shipping."""
    norm = normalize(text or "")
    prices = []
    for m in PRICE_RE.finditer(norm):
        if NOT_PRICE_BEFORE.search(norm[max(0, m.start() - 12) : m.start()].rstrip()):
            continue
        if NOT_PRICE_AFTER.search(norm[m.end() : m.end() + 20]):
            continue
        value = float(m.group(1).replace(".", "") + "." + (m.group(2) or "00"))
        if value > 0:
            prices.append(value)
    return min(prices) if prices else None
