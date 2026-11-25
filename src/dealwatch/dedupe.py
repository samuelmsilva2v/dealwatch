"""Link normalization (safe redirect resolution + tracking removal) and dedupe keys."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import re
import socket
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from dealwatch.filters import URL_RE, normalize

log = logging.getLogger(__name__)

TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid", "ref", "ref_", "tag",
    "ascsubtag", "linkcode", "camp", "creative", "smid", "psc", "spm", "aff", "afid",
    "affiliate", "affiliate_id", "partner", "source", "src", "share", "pf_rd_p", "pf_rd_r",
    "content-id", "pd_rd_r", "pd_rd_w", "pd_rd_wg", "_encoding", "srsltid", "matt_tool",
    "matt_word", "matt_source", "deviceid", "click_id", "clickid",
}  # fmt: skip
TRACKING_PREFIXES = ("utm_", "pf_rd_", "pd_rd_", "mkt_", "matt_", "ga_", "_ga")
AMAZON_ASIN_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})", re.I)
MAX_REDIRECTS = 5


def strip_tracking(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    if "amazon." in host and (m := AMAZON_ASIN_RE.search(path)):
        # every Amazon URL shape -> canonical /dp/ASIN, query is only tracking/variant noise
        return urlunsplit(("https", host, f"/dp/{m.group(1).upper()}", "", ""))
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
    )
    return urlunsplit(("https", host, path, urlencode(query), ""))


def _site(host: str | None) -> str:
    # shortcut: "registrable domain" by label count (com.br, co.uk); use a PSL if it misfires
    labels = (host or "").lower().split(".")
    n = 3 if len(labels) > 2 and len(labels[-2]) <= 3 else 2
    return ".".join(labels[-n:])


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return True


class UrlResolver:
    """Follows shortener/affiliate redirects without fetching bodies and without SSRF."""

    def __init__(self, offline: bool = False, timeout: float = 5.0):
        self.offline = offline
        self.client = (
            None
            if offline
            else httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                headers={"User-Agent": "Mozilla/5.0 (compatible; dealwatch/0.1)"},
            )
        )

    async def resolve(self, url: str) -> str:
        if self.offline:
            return strip_tracking(url)
        current = url
        try:
            for _ in range(MAX_REDIRECTS):
                parts = urlsplit(current)
                if parts.scheme not in ("http", "https") or not parts.hostname:
                    break
                # shortcut: DNS is checked before the request (no rebinding guard); fine for HEADs
                if not await asyncio.to_thread(_is_public_host, parts.hostname):
                    log.warning("url_blocked_non_public", extra={"fields": {"url": current}})
                    break
                resp = await self.client.head(current)
                if resp.status_code in (405, 403, 501):  # some shorteners refuse HEAD
                    async with self.client.stream("GET", current) as r:
                        resp = r
                if not resp.is_redirect or "location" not in resp.headers:
                    break
                target = urljoin(current, resp.headers["location"])
                # shorteners leave their own site; a same-site hop is a bot check/login wall
                if _site(urlsplit(target).hostname) == _site(parts.hostname):
                    break
                current = target
        except httpx.HTTPError as e:
            log.info("url_resolve_failed", extra={"fields": {"url": current, "error": str(e)}})
        return strip_tracking(current)

    async def aclose(self) -> None:
        if self.client:
            await self.client.aclose()


def normalize_text(text: str) -> str:
    text = normalize(URL_RE.sub(" ", text))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def is_landing_page(url: str | None) -> bool:
    """Affiliate showcase that is the same for every product (Mercado Livre meli.la links land on
    /social/<affiliate>; the product is only in an encrypted ref): useless as link or dedupe key."""
    if not url:
        return False
    parts = urlsplit(url)
    return "mercadolivre." in (parts.hostname or "") and parts.path.startswith("/social/")


def dedupe_key(url: str | None, text: str) -> str:
    basis = f"url:{url}" if url else f"text:{normalize_text(text)}"
    return hashlib.sha256(basis.encode()).hexdigest()
