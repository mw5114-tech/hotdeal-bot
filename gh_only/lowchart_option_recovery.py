"""Bounded missing-item recovery; never infer an option from price or PID alone."""
from __future__ import annotations
import json
import re
import unicodedata
from urllib import request, error
from urllib.parse import urlencode, urlsplit, urljoin
from gh_only.pipeline import identify_url
from gh_only.lowchart_price_reference import TITLE_PRICE_SUFFIX
from gh_only.shortlink_probe import StopRedirect

ID = re.compile(r"[1-9]\d{4,20}\Z")
ROUTE = re.compile(r"/([1-9]\d{4,20})-([1-9]\d{4,20})/?\Z")
SPEC = re.compile(r"\d+(?:\.\d+)?\s*(?:kg|ml|gb|tb|g|l|개|팩|입|봉|병|정|세트)(?![a-z])", re.I)
HOME = "https://www.lowchart.com/"
# Public indexed Coupang page showed this exact vendor and visible product-item
# pair. A seed is accepted only for the identical PID, vendor and named option.
# https://www.coupang.com/vp/products/9436907925?sourceType=SDP_ALSO_VIEWED&vendorItemId=85068699317
VERIFIED_SEEDS = (
    ("9436907925", "28593998764", "85068699317", "삼양 까르보불닭소스, 200g, 2개"),
)


def clean_query_title(title):
    if not isinstance(title, str):
        return ""
    title = unicodedata.normalize("NFKC", title).casefold()
    title = re.sub(r"^\s*\[(?:쿠팡|핫딜)\]\s*", "", title)
    title = re.sub(r"\s*\([^()]*[\d,]+\s*원[^()]*\)\s*$", "", title)
    title = re.sub(r"(?<=\d[gGlL])\s*[x×]\s*(?=\d+\s*개)", " ", title)
    return title.strip()


def title_key(title):
    title = clean_query_title(title)
    if not title:
        return None
    title = TITLE_PRICE_SUFFIX.split(title, maxsplit=1)[0].strip()
    title = re.sub(r"\s+-\s+[^|]*\|\s*쿠팡\s*$", "", title)
    title = re.sub(r"\s+[\d,]+\s*원\s*$", "", title)
    specs = tuple(sorted(re.sub(r"\s+", "", x) for x in SPEC.findall(title)))
    name = re.sub(r"[\W_]+", "", SPEC.sub(" ", title))
    # A descriptive name without a numeric option may be searched, but
    # acceptance below additionally requires exact vendor evidence.
    return (name, specs) if len(name) >= (3 if specs else 6) else None


def exact_title(a, b):
    key = title_key(a)
    return key is not None and key == title_key(b)


def route_ids(url):
    try:
        u = urlsplit(url)
        if (u.scheme != "https" or u.hostname not in ("www.lowchart.com", "lowchart.com")
                or u.username or u.password or u.port not in (None, 443)
                or u.query or u.fragment):
            return None
        m = ROUTE.fullmatch(u.path)
        return m.groups() if m else None
    except (TypeError, ValueError):
        return None


def lowchart_candidates(link, title, pid):
    """Use the public search box, never challenge solving or private endpoints."""
    from playwright.sync_api import sync_playwright
    rows = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="ko-KR")
        # Do not navigate to any merchant or affiliate redirect during search.
        page.route("**/*", lambda r: r.abort() if (
            r.request.is_navigation_request() and
            urlsplit(r.request.url).hostname not in ("www.lowchart.com", "lowchart.com")
        ) else r.continue_())
        try:
            for query in (link, title):
                response = page.goto(HOME, wait_until="domcontentloaded", timeout=12000)
                if response is None or response.status != 200:
                    return [], "LOWCHART_SEARCH_HTTP_" + str(response.status if response else None)
                fields = [f for f in page.locator("input:visible").all()
                          if re.search(r"검색|search|링크|키워드",
                                       (f.get_attribute("placeholder") or "") + " " +
                                       (f.get_attribute("type") or ""), re.I)]
                if len(fields) != 1:
                    return [], "LOWCHART_SEARCH_INPUT_UNVERIFIED"
                fields[0].fill(query)
                fields[0].press("Enter")
                page.wait_for_timeout(1800)
                urls = [page.url] + page.locator("a[href]").evaluate_all(
                    "(els) => els.map(e => e.href)")
                candidates = {u for u in urls if (route_ids(u) or (None,))[0] == pid}
                if len(candidates) > 20:
                    return [], "LOWCHART_SEARCH_TOO_MANY"
                # Detail title, not card snippets or recommendation text.
                for url in sorted(candidates):
                    if url in rows:
                        continue
                    response = page.goto(url, wait_until="domcontentloaded", timeout=10000)
                    if response is None or response.status != 200 or route_ids(page.url) != route_ids(url):
                        continue
                    candidate_title = page.title()
                    if exact_title(title, candidate_title):
                        rows[url] = {"item_id": route_ids(url)[1], "title": candidate_title,
                                     "vendor_item_id": None, "method": "LOWCHART_PUBLIC_SEARCH"}
            return list(rows.values()), "LOWCHART_SEARCH_COMPLETE"
        finally:
            browser.close()


def indexed_candidates(title, pid, vendor, opener=None):
    """Naver public indexed Coupang records; only explicit exact product links."""
    from gh_only.search_product_photo import MAX_HTML_BYTES, MAX_IMAGE_RESULTS
    query = " ".join(x for x in ("쿠팡", title, pid, vendor) if x)
    url = "https://search.naver.com/search.naver?" + urlencode({"where":"image","query":query})
    req = request.Request(url, headers={"Accept":"text/html","User-Agent":"Mozilla/5.0"})
    open_fn = opener or request.build_opener(StopRedirect()).open
    try:
        with open_fn(req, timeout=12) as resp:
            if resp.status != 200 or resp.geturl() != url:
                return []
            raw = resp.read(MAX_HTML_BYTES + 1)
        if len(raw) > MAX_HTML_BYTES:
            return []
        html = raw.decode("utf-8", "replace")
        m = re.search(r"\bitems:\s*(?=\[\{)", html)
        if not m:
            return []
        records, _ = json.JSONDecoder().raw_decode(html[m.end():])
        if not isinstance(records, list) or len(records) > MAX_IMAGE_RESULTS:
            return []
    except (error.HTTPError, error.URLError, TimeoutError, OSError, ValueError):
        return []
    rows = []
    for row in records:
        if not isinstance(row, dict):
            continue
        found = identify_url(row.get("link")) if isinstance(row.get("link"), str) else {}
        if found.get("product_id") == pid and exact_title(title, row.get("title")):
            rows.append({"item_id":found.get("item_id"),"vendor_item_id":found.get("vendor_item_id"),
                         "title":row.get("title"),"method":"PUBLIC_INDEXED_COUPANG_OPTION"})
    return rows


def recover_identity(identity, link, title, *, lowchart=lowchart_candidates, indexed=indexed_candidates):
    if (identity.get("status") != "EXACT_ITEM_ID_MISSING"
            or identity.get("item_id") is not None
            or not isinstance(identity.get("product_id"), str)
            or not ID.fullmatch(identity["product_id"]) or not title_key(title)):
        return identity
    pid, vendor = identity["product_id"], identity.get("vendor_item_id")
    key = title_key(title)
    title = clean_query_title(title)
    descriptive_only = not key[1]
    if vendor is not None and (not isinstance(vendor, str) or not ID.fullmatch(vendor)):
        return identity
    try:
        rows, status = lowchart(link, title, pid)
    except Exception as exc:
        rows, status = [], "LOWCHART_SEARCH_" + type(exc).__name__
    print("OPTION_RECOVERY_SEARCH_STATUS " + status)
    if descriptive_only and vendor is None:
        print("OPTION_RECOVERY_DESCRIPTIVE_REQUIRES_VENDOR")
    try:
        rows = list(rows) + indexed(title, pid, vendor)
    except Exception:
        rows = list(rows)
    rows += [{"item_id":i,"vendor_item_id":v,"title":t,"method":"VERIFIED_PUBLIC_VENDOR_MAPPING"}
             for p,i,v,t in VERIFIED_SEEDS if p == pid and v == vendor]
    valid = {}
    for row in rows:
        i, v = row.get("item_id"), row.get("vendor_item_id")
        if (not isinstance(i, str) or not ID.fullmatch(i) or not exact_title(title, row.get("title"))
                or (vendor is not None and vendor != v)
                or (descriptive_only and (not vendor or v != vendor))):
            continue
        valid[i] = row
    # Reject contradictory same-name candidates even if a vendor proof exists.
    matched_ids = {r.get("item_id") for r in rows
                   if exact_title(title, r.get("title")) and isinstance(r.get("item_id"), str)
                   and (vendor is None or r.get("vendor_item_id") in (None, vendor))}
    if len(valid) != 1 or len(matched_ids) != 1:
        print("OPTION_RECOVERY_NO_UNIQUE_MATCH")
        return identity
    i, row = next(iter(valid.items()))
    print("OPTION_RECOVERY_MATCH " + json.dumps({"product_id":pid,"item_id":i,
          "method":row["method"],"vendor_match":vendor is not None}))
    return {**identity, "status":"EXACT_ITEM_IDENTIFIED", "item_id":i,
            "option_recovery_method":row["method"]}
