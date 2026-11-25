"""Free local checks that run before any paid API call."""

from __future__ import annotations

import re
import unicodedata

URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
# 55", 55'', 55 pol, 55 polegadas, 55in
SIZE_RE = re.compile(r"\b\d{2,3}\s*(?:\"|''|”|pol\b|polegadas\b|in\b)", re.IGNORECASE)
# R$ 2.999,90 | R$2999 | R$ 2.999
PRICE_RE = re.compile(r"(\d+\s*x\s*(?:de\s*)?)?r\$\s*(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d{2}))?", re.I)
MIN_TV_PRICE = 200.0  # below this a "R$" value is a coupon/shipping/installment, not the TV price


def normalize(text: str) -> str:
    """Lowercase and strip accents so 'Televisão' matches 'televisao'."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def compile_keywords(keywords: list[str]) -> re.Pattern:
    words = sorted({normalize(k).strip() for k in keywords if k.strip()}, key=len, reverse=True)
    if not words:
        return re.compile(r"(?!x)x")  # matches nothing
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b")


def prefilter(text: str, keyword_re: re.Pattern) -> bool:
    if not text:
        return False
    norm = normalize(URL_RE.sub(" ", text))  # don't match keywords inside URLs
    return bool(keyword_re.search(norm) or SIZE_RE.search(norm))


def extract_urls(text: str) -> list[str]:
    return [u.rstrip(".,;!?*_") for u in URL_RE.findall(text or "")]


def extract_price(text: str) -> float | None:
    """Best guess of the final cash price: lowest R$ value that is not an installment."""
    prices = []
    for m in PRICE_RE.finditer(text or ""):
        if m.group(1):  # "10x de R$ 299" -> installment
            continue
        value = float(m.group(2).replace(".", "") + "." + (m.group(3) or "00"))
        if value >= MIN_TV_PRICE:
            prices.append(value)
    return min(prices) if prices else None
