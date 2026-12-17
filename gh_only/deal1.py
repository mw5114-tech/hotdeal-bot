"""Resolve a public Jirum Deal1 link. Never reuse storefront tracking data."""
from __future__ import annotations

from http.client import HTTPException
import json
import re
import unicodedata
from urllib import error, request
from urllib.parse import parse_qs, urlsplit

from jirum_forward import DEAL1_PRODUCT
from gh_only.shortlink_probe import StopRedirect

MAX_BYTES = 1_500_000
PUSH = re.compile(r'<script\b[^>]*>\s*self\.__next_f\.push\((.*?)\);?\s*</script>', re.S)
FIELDS = {"productId": "product_id", "itemId": "item_id", "vendorItemId": "vendor_item_id"}


def _highlights(node):
    if isinstance(node, list):
        for child in node:
            yield from _highlights(child)
    elif isinstance(node, dict):
        if node.get("isHighlighted") is True:
            yield node
        for child in node.values():
            yield from _highlights(child)


def _rows(html: str):
    # Next.js streams JSON across multiple script tags. Never evaluate JS.
    chunks = []
    for raw in PUSH.findall(html):
        part = json.loads(raw)
        if (isinstance(part, list) and len(part) == 2 and part[0] == 1
                and isinstance(part[1], str)):
            # A length-prefixed text record may end without a newline.
            if re.match(r"[0-9a-f]+:[\[{]", part[1]):
                chunks.append("\n")
            chunks.append(part[1])
    for line in "".join(chunks).split("\n"):
        key, _, payload = line.partition(":")
        if re.fullmatch("[0-9a-f]+", key) and payload.startswith(("[", "{")):
            yield from _highlights(json.loads(payload))


def _name(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", value).casefold())


def _label_name(value):
    if not isinstance(value, str):
        return None, None
    price = re.match(r"^\s*([0-9][0-9,]{0,10})원\s+", value)
    name = " ".join((value[price.end():] if price else value).split())
    if not name or not re.search(r"[^\W\d_]", name) or len(name) > 500:
        return None, None
    return name, int(price[1].replace(",", "")) if price else None


def match_store(html: str, title: str | None, sale: int) -> dict:
    if type(sale) is not int or not 0 < sale <= 100_000_000:
        return {"status": "DEAL1_INCOMPLETE_SOURCE"}
    try:
        rows = list(_rows(html))
    except (ValueError, RecursionError):
        return {"status": "DEAL1_INVALID_STORE_DATA"}
    if len(rows) != 1:
        return {"status": "DEAL1_HIGHLIGHT_COUNT", "count": len(rows)}
    row = rows[0]
    if (row.get("valid") is not True or row.get("isSoldOut") is not False
            or row.get("filtered") or row.get("isAdult")):
        return {"status": "DEAL1_UNAVAILABLE"}
    ids = {dest: str(row.get(key)) for key, dest in FIELDS.items()}
    if not all(re.fullmatch("[1-9][0-9]{4,17}", x) for x in ids.values()):
        return {"status": "DEAL1_INVALID_IDS"}
    # The unique selected storefront SKU is authoritative. Telegram supplies
    # ONLY the advertised price. Text differences are diagnostic, never gates.
    name, label_price = _label_name(row.get("customName"))
    if not name:
        name, label_price = _label_name(row.get("title"))
    if not name:
        return {"status": "DEAL1_LABEL_MISSING"}
    source_title_matches = (_name(name) == _name(title)
                            if isinstance(title, str) and title.strip() else None)
    displayed = row.get("salesPrice")
    current = (displayed.get("units") if isinstance(displayed, dict)
               and displayed.get("currencyCode") == "KRW" else None)
    if type(current) is not int or current <= 0:
        current = None
    return {"status": "EXACT_ITEM_IDENTIFIED", "url_kind": "deal1_product", **ids,
            "match_basis": "SINGLE_HIGHLIGHT_LINK_SELECTED_SKU", "source_price_krw": sale,
            "link_product_title": name, "source_title_matches": source_title_matches,
            "store_label_price_krw": label_price,
            "label_price_matches": label_price == sale if label_price is not None else None,
            "store_price_krw": current, "price_matches": current == sale if current else None}


def resolve_deal1(link: str, title: str | None, sale: int | None, *, opener=None) -> dict:
    if not DEAL1_PRODUCT.fullmatch(link):
        return {"status": "DEAL1_INVALID_LINK"}
    if type(sale) is not int or not 0 < sale <= 100_000_000:
        return {"status": "DEAL1_INCOMPLETE_SOURCE"}
    get = opener or request.build_opener(StopRedirect()).open
    req = request.Request(link, headers={
        "User-Agent": "Mozilla/5.0 (compatible; DealLinkDiagnostic/1.0)", "Accept": "text/html"})
    try:
        try:
            response = get(req, timeout=12)
        except error.HTTPError as exc:
            response = exc
        with response:
            if response.status not in (301, 302, 303, 307, 308):
                return {"status": "DEAL1_REDIRECT_FAILED", "http": response.status}
            target = response.headers.get("Location", "")
        u = urlsplit(target)
        # A well-formed redirect to an external host cannot be handled by
        # the Coupang storefront resolver. Do not visit that destination.
        host = (u.hostname or "").lower().rstrip(".")
        if (len(target) <= 2048 and u.scheme in ("http", "https")
                and not u.username and not u.password
                and u.port in (None, 80, 443)
                and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                and host != "hotdeal-site.deal1.workers.dev"
                and not any(host == domain or host.endswith("." + domain)
                            for domain in ("coupang.com", "coupa.ng"))):
            return {"status": "DEAL1_UNEXPECTED_DESTINATION",
                    "terminal_non_coupang": True, "destination_host": host}
        if (len(target) > 2048 or u.scheme != "https" or u.netloc != "influencers.coupang.com"
                or u.path != "/s/besthotdeal" or u.fragment
                or len(parse_qs(u.query).get("track", [])) != 1):
            return {"status": "DEAL1_UNEXPECTED_DESTINATION"}
        with get(target, timeout=15) as page:
            if page.status != 200:
                return {"status": "DEAL1_STORE_FAILED", "http": page.status}
            raw = page.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"status": "DEAL1_PAGE_TOO_LARGE"}
        return match_store(raw.decode("utf-8"), title, sale)
    except error.HTTPError as exc:
        exc.close()
        return {"status": "DEAL1_STORE_FAILED", "http": exc.code}
    except (OSError, ValueError, HTTPException):
        return {"status": "DEAL1_READ_FAILED"}
