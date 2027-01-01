"""Bounded missing-item recovery; never infer an option from price or PID alone."""
from __future__ import annotations
import json
from html import unescape
import re
import unicodedata
import time
from urllib import request, error
from urllib.parse import urlencode, urlsplit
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
    title = re.sub(r"</?(?:b|strong|em)\b[^>]*>", "", unescape(title), flags=re.I)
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


MAX_DETAIL_PAGES = 18
SEARCH_BUDGET_SECONDS = 45
MAX_INDEX_QUERIES = 3


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def search_queries(link, title, pid, vendor=None):
    """Use the received link, human-readable product URL/ID and name."""
    rows = [link]
    if valid_id(pid):
        product_url = "https://www.coupang.com/vp/products/" + pid
        if valid_id(vendor):
            rows.append(product_url + "?vendorItemId=" + vendor)
        rows.extend((product_url, pid))
    rows.append(title)
    return list(dict.fromkeys(x for x in rows if isinstance(x, str) and x.strip()))


def indexed_queries(title, pid, vendor):
    # Independent of the redirect PID: a sale listing can return a wrong
    # product ID while still containing the true vendorItemId.
    queries = []
    if valid_id(vendor):
        queries.extend((f"쿠팡 {title} {vendor}", f"쿠팡 {vendor}"))
    if valid_id(pid):
        queries.append(f"쿠팡 {title} {pid}")
    if not valid_id(vendor):
        queries.append(f"쿠팡 {title}")
    return list(dict.fromkeys(queries))[:MAX_INDEX_QUERIES]


def _merchant_vendors(urls, pid, iid):
    """Only direct public merchant links explicitly binding all three IDs."""
    vendors = set()
    for url in urls:
        if not isinstance(url, str):
            continue
        found = identify_url(url)
        if (found.get("url_kind") == "coupang_product"
                and found.get("product_id") == pid
                and found.get("item_id") == iid
                and valid_id(found.get("vendor_item_id"))):
            vendors.add(found["vendor_item_id"])
    return vendors


def _candidate_routes(current_url, anchors, pid, title, vendor=None):
    """Prioritize exact search-card names before broad same-PID options.

    Other product IDs are only candidates when a source vendor is available;
    the detail page must later provide an explicit matching vendor binding.
    """
    candidates = {}
    if route_ids(current_url):
        candidates[current_url] = 0
    for a in anchors:
        if not isinstance(a, dict):
            continue
        url = a.get("url")
        ids = route_ids(url)
        if not ids:
            continue
        named = any(exact_title(title, s) for s in a.get("names", [])
                    if isinstance(s, str))
        if ids[0] == pid:
            rank = 1 if named else 3
        elif valid_id(vendor) and named:
            rank = 2
        else:
            continue
        candidates[url] = min(candidates.get(url, rank), rank)
    return sorted(candidates.items(), key=lambda pair: (pair[1], pair[0]))


def lowchart_candidates(link, title, pid, vendor=None):
    """Bounded public search; no merchant navigation or challenge bypass."""
    from playwright.sync_api import sync_playwright
    from gh_only.lowchart_pacing import wait_for_slot
    rows, seen = {}, set()
    deadline = time.monotonic() + SEARCH_BUDGET_SECONDS
    incomplete = False
    def timeout_ms(cap):
        return max(1, min(cap, int((deadline - time.monotonic()) * 1000)))
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # Same ordinary Windows Chrome profile as the exact-item
        # browser fallback; default headless UA is needlessly distinct.
        from gh_only.lowchart_browser_page import WINDOWS_CHROME_UA
        ctx = browser.new_context(
            locale="ko-KR", timezone_id="Asia/Seoul",
            viewport={"width": 1180, "height": 950},
            user_agent=WINDOWS_CHROME_UA)
        page = ctx.new_page()
        page.route("**/*", lambda r: r.abort() if (
            r.request.is_navigation_request() and
            urlsplit(r.request.url).hostname not in ("www.lowchart.com", "lowchart.com")
        ) else r.continue_())
        try:
            # Collect candidate routes from every search form before spending
            # the detail-page budget; a large product family must not crowd
            # out an exact title hit from the final keyword search.
            prioritized = {}
            for query in search_queries(link, title, pid, vendor):
                if time.monotonic() >= deadline:
                    incomplete = True
                    break
                try:
                    wait_for_slot()
                    response = page.goto(HOME, wait_until="domcontentloaded", timeout=timeout_ms(8000))
                    if response is None or response.status != 200:
                        if response is not None and response.status in (403,429):
                            return [], "LOWCHART_SEARCH_HTTP_" + str(response.status)
                        incomplete = True
                        continue
                    fields = [f for f in page.locator("input:visible").all()
                              if re.search(r"검색|search|링크|키워드",
                                           (f.get_attribute("placeholder") or "") + " " +
                                           (f.get_attribute("type") or ""), re.I)]
                    if len(fields) != 1:
                        incomplete = True
                        continue
                    fields[0].fill(query, timeout=timeout_ms(3500))
                    fields[0].press("Enter", timeout=timeout_ms(3500))
                    page.wait_for_timeout(timeout_ms(1800))
                    anchors = page.locator("a[href]").evaluate_all(
                        """els => els.map(e => ({url:e.href,names:[
                            e.innerText,e.getAttribute('title'),e.getAttribute('aria-label'),
                            ...Array.from(e.querySelectorAll('img[alt]')).map(i=>i.alt)
                        ]}))""")
                    for url,rank in _candidate_routes(page.url,anchors,pid,title,vendor):
                        prioritized[url] = min(prioritized.get(url,rank),rank)
                except Exception:
                    incomplete = True
            for url in sorted(prioritized,key=lambda u:(prioritized[u],u)):
                if len(seen) >= MAX_DETAIL_PAGES or time.monotonic() >= deadline:
                    incomplete = True
                    break
                seen.add(url)
                try:
                    wait_for_slot()
                    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms(6000))
                    if response is None or response.status != 200 or route_ids(page.url) != route_ids(url):
                        incomplete = True
                        if response is not None and response.status in (403,429):
                            return list(rows.values()), "LOWCHART_SEARCH_HTTP_" + str(response.status)
                        continue
                    candidate_title = page.title()
                    if not exact_title(title, candidate_title):
                        continue
                    p_id, i_id = route_ids(url)
                    urls = page.locator("a[href]").evaluate_all("els => els.map(e=>e.href)")
                    vendors = _merchant_vendors(urls, p_id, i_id)
                    for v in vendors or {None}:
                        rows[(p_id,i_id,v)] = {
                            "product_id":p_id,"item_id":i_id,"title":candidate_title,
                            "vendor_item_id":v,"method":"LOWCHART_PUBLIC_SEARCH",
                        }
                except Exception:
                    incomplete = True
            return list(rows.values()), ("LOWCHART_SEARCH_PARTIAL" if incomplete else "LOWCHART_SEARCH_COMPLETE")
        finally:
            browser.close()


def _index_records(html, title, pid, vendor):
    """Only explicit indexed links, preserving the real product ID and vendor."""
    from gh_only.search_product_photo import MAX_IMAGE_RESULTS
    m = re.search(r"\bitems:\s*(?=\[\{)", html)
    if not m:
        return []
    try:
        records, _ = json.JSONDecoder().raw_decode(html[m.end():])
    except (ValueError, TypeError):
        return []
    if not isinstance(records, list) or len(records) > MAX_IMAGE_RESULTS:
        return []
    rows = []
    for row in records:
        if not isinstance(row, dict) or not isinstance(row.get("link"), str):
            continue
        found = identify_url(row["link"])
        p_id, i_id, v_id = (found.get(k) for k in ("product_id","item_id","vendor_item_id"))
        if (found.get("url_kind") != "coupang_product" or not valid_id(p_id)
                or not exact_title(title, row.get("title"))):
            continue
        # Cross-product or PID-less discovery must match the vendor from the
        # original shortlink. An incomplete link is a search hint, not proof.
        if p_id != pid and (not valid_id(vendor) or v_id != vendor):
            continue
        if v_id is not None and vendor is not None and v_id != vendor:
            continue
        rows.append({"product_id":p_id,"item_id":i_id,"vendor_item_id":v_id,
                     "title":row.get("title"),"method":"PUBLIC_INDEXED_COUPANG_OPTION"})
    return rows


def indexed_candidates(title, pid, vendor, opener=None):
    """Bounded public search by title/PID and separately by vendorItemId."""
    from gh_only.search_product_photo import MAX_HTML_BYTES
    open_fn = opener or request.build_opener(StopRedirect()).open
    rows = {}
    for query in indexed_queries(title,pid,vendor):
        url = "https://search.naver.com/search.naver?" + urlencode({"where":"image","query":query})
        req = request.Request(url, headers={"Accept":"text/html","User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36","Accept-Language":"ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"})
        try:
            with open_fn(req, timeout=9) as resp:
                if resp.status != 200 or resp.geturl() != url:
                    continue
                raw = resp.read(MAX_HTML_BYTES + 1)
            if len(raw) > MAX_HTML_BYTES:
                continue
            for row in _index_records(raw.decode("utf-8","replace"),title,pid,vendor):
                rows[(row["product_id"],row["item_id"],row["vendor_item_id"])] = row
        except error.HTTPError as exc:
            if exc.code in (403,429):
                break
        except (error.URLError, TimeoutError, OSError, ValueError):
            continue
    return list(rows.values())


def recover_identity(identity, link, title, *, lowchart=lowchart_candidates, indexed=indexed_candidates):
    if (identity.get("status") != "EXACT_ITEM_ID_MISSING"
            or identity.get("item_id") is not None or not title_key(title)):
        return identity
    pid, vendor = identity.get("product_id"), identity.get("vendor_item_id")
    if ((pid is not None and not valid_id(pid))
            or (vendor is not None and not valid_id(vendor))
            or (pid is None and vendor is None)):
        return identity
    key = title_key(title)
    title = clean_query_title(title)
    descriptive_only = not key[1]
    if descriptive_only and vendor is None:
        print("OPTION_RECOVERY_DESCRIPTIVE_REQUIRES_VENDOR")
    # Keep injected/offline collectors compatible; production receives vendor.
    def lookup(search_link, product):
        try:
            if lowchart is lowchart_candidates:
                found, status = lowchart(search_link,title,product,vendor)
            else:
                found, status = lowchart(search_link,title,product)
        except Exception as exc:
            found, status = [], "LOWCHART_SEARCH_" + type(exc).__name__
        print("OPTION_RECOVERY_SEARCH_STATUS " + status)
        return [{**r,"product_id":r.get("product_id",product)}
                for r in found if isinstance(r,dict)], status

    try:
        indexed_rows = [{**r,"product_id":r.get("product_id",pid)}
                        for r in indexed(title,pid,vendor) if isinstance(r,dict)]
    except Exception:
        indexed_rows = []
    # If an indexed link supplies the same seller option and exact name, its
    # actual PID can correct a generic/wrong redirect. If itemId is absent
    # this is only a search hint and may not be published yet.
    hints = {r.get("product_id") for r in indexed_rows
             if vendor and r.get("vendor_item_id") == vendor
             and valid_id(r.get("product_id")) and exact_title(title,r.get("title"))}
    search_pid = next(iter(hints)) if len(hints)==1 else pid
    search_link = link
    if search_pid != pid:
        search_link = "https://www.coupang.com/vp/products/" + search_pid + "?vendorItemId=" + vendor
        print("OPTION_RECOVERY_VENDOR_PID_HINT " + json.dumps({
            "redirect_product_id":pid,"candidate_product_id":search_pid
        }))
    low_rows,status = lookup(search_link,search_pid)
    rows = low_rows + indexed_rows
    rows += [{"product_id":p,"item_id":i,"vendor_item_id":v,"title":t,
              "method":"VERIFIED_PUBLIC_VENDOR_MAPPING"}
             for p,i,v,t in VERIFIED_SEEDS if p == pid and v == vendor]
    valid = {}
    compatible = set()
    for row in rows:
        p_id,i,v = (row.get(k) for k in ("product_id","item_id","vendor_item_id"))
        if not valid_id(p_id) or not valid_id(i) or not exact_title(title,row.get("title")):
            continue
        if vendor is not None and v not in (None,vendor):
            continue
        # Never broaden an unknown vendor/PID. With a known vendor, only an
        # explicit match can authorize cross-PID recovery or a descriptive
        # source title without numeric options.
        if p_id != pid and (vendor is None or v != vendor):
            continue
        if p_id == pid or v == vendor:
            compatible.add((p_id,i))
        if (vendor is not None and v != vendor) or (descriptive_only and not vendor):
            continue
        valid[(p_id,i)] = row
    if len(valid) != 1 or len(compatible) != 1:
        print("OPTION_RECOVERY_NO_UNIQUE_MATCH")
        return identity
    (p_id,i),row = next(iter(valid.items()))
    # A name-only incomplete search cannot rule out competing options.
    if (vendor is None and row["method"] == "LOWCHART_PUBLIC_SEARCH"
            and status not in ("LOWCHART_SEARCH_COMPLETE","OK")):
        print("OPTION_RECOVERY_INCOMPLETE_WITHOUT_VENDOR")
        return identity
    print("OPTION_RECOVERY_MATCH " + json.dumps({
        "product_id":p_id,"item_id":i,"method":row["method"],
        "vendor_match":vendor is not None,"redirect_pid_corrected":p_id != pid
    }))
    return {**identity,"status":"EXACT_ITEM_IDENTIFIED","product_id":p_id,"item_id":i,
            "option_recovery_method":row["method"]}
