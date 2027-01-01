"""Playwright fallback for the exact-item Lowchart public page.

Plain HTTP requests from GitHub runners started receiving Cloudflare
challenge 403s on every product (2027-01-01), while the same page is a
normal public page in a real browser. This module is ONLY a fallback for
that 403: callers keep the existing HTTP path first, and any failure here
returns None so the existing no-retry Muse handoff still applies.

The browser is unauthenticated (no Naver/Daangn cookies), opens only the
exact productId-itemId URL, and the returned HTML must contain both IDs
and no challenge markers before callers parse it with the existing strict
photo/price parsers. While the page is open it also keeps the native
chart PNG response (if the lazy chart loads) so chart capture does not
need a second challenged page load for the same item.

Kill switch: JIRUM_LOWCHART_BROWSER_PAGE_ENABLED=false disables it.
"""
from __future__ import annotations

import os
import re
import time

MAX_HTML_BYTES = 1_800_000
MAX_CHART_BYTES = 2_500_000
# Hard caps so one product can never stall the batch: navigation plus a
# bounded wait for a managed challenge to clear, then give up to handoff.
NAV_TIMEOUT_MS = 25_000
CHALLENGE_WAIT_SECONDS = 20.0
CHART_WAIT_SECONDS = 8.0
WINDOWS_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_CHALLENGE_MARKERS = (
    "just a moment",
    "cf-mitigated",
    "challenge-platform",
    "cdn-cgi/challenge",
    "attention required",
)
_chart_png_cache: dict[tuple[str, str], bytes] = {}
# One persistent challenge failure means this runner's IP is challenged;
# retrying the browser for every product in the same run would only add
# delay before the Muse handoff. Trip a per-process breaker instead and
# let the next run (new runner/IP) test again.
_browser_challenged = False


def enabled() -> bool:
    return os.getenv("JIRUM_LOWCHART_BROWSER_PAGE_ENABLED") != "false"


def is_challenge_page(html: str, title: str = "") -> bool:
    sample = (title + " " + html[:20_000]).lower()
    return any(marker in sample for marker in _CHALLENGE_MARKERS)


def looks_like_product_page(html: str, product_id: str, item_id: str,
                            title: str = "") -> bool:
    return (
        isinstance(html, str)
        and 0 < len(html.encode("utf-8", "replace")) <= MAX_HTML_BYTES
        and product_id in html
        and item_id in html
        and not is_challenge_page(html, title)
    )


def cached_chart_png(product_id: str, item_id: str) -> bytes | None:
    return _chart_png_cache.get((product_id, item_id))


def _store_chart_png(product_id: str, item_id: str, data) -> None:
    if isinstance(data, (bytes, bytearray)) and 0 < len(data) <= MAX_CHART_BYTES:
        _chart_png_cache[(product_id, item_id)] = bytes(data)


def reset_for_tests() -> None:
    global _browser_challenged
    _chart_png_cache.clear()
    _browser_challenged = False


def fetch_page_html(product_id: str, item_id: str, *,
                    playwright_factory=None, clock=None,
                    operation: str = "photo") -> str | None:
    """Return verified exact-item HTML via a real browser, or None.

    Never raises: every failure degrades to the caller's existing
    403/handoff behaviour.
    """
    if not enabled() or _browser_challenged:
        return None
    if not (isinstance(product_id, str) and isinstance(item_id, str)
            and re.fullmatch(r"\d{5,18}", product_id)
            and re.fullmatch(r"\d{5,18}", item_id)):
        return None
    clock = clock or time.monotonic
    started = clock()
    url = f"https://www.lowchart.com/{product_id}-{item_id}"
    chart_url = f"https://chart.lowchart.com/{product_id}-{item_id}.png"
    try:
        from gh_only.lowchart_denial_diagnostics import (
            begin_request, record_response)
        from gh_only.lowchart_pacing import wait_for_slot
    except Exception:
        begin_request = record_response = None
        wait_for_slot = None
    observation = None
    try:
        if wait_for_slot is not None:
            wait_for_slot()
        if begin_request is not None:
            observation = begin_request(operation, product_id, item_id)
        if playwright_factory is None:
            from playwright.sync_api import sync_playwright
            playwright_factory = sync_playwright
        with playwright_factory() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(
                    locale="ko-KR",
                    timezone_id="Asia/Seoul",
                    viewport={"width": 1180, "height": 950},
                    user_agent=WINDOWS_CHROME_UA,
                    extra_http_headers={
                        "Accept-Language":
                            "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
                    },
                )
                page = ctx.new_page()

                def _keep_chart(resp):
                    try:
                        if resp.url == chart_url and resp.status == 200:
                            _store_chart_png(product_id, item_id, resp.body())
                    except Exception:
                        pass

                try:
                    page.on("response", _keep_chart)
                except Exception:
                    pass
                try:
                    response = page.goto(
                        url, wait_until="domcontentloaded",
                        timeout=NAV_TIMEOUT_MS)
                except Exception:
                    # A challenge page can hang navigation; the rendered
                    # content may still clear, so poll it below.
                    response = None
                status = getattr(response, "status", None)
                # A managed challenge usually clears itself in a real
                # browser and reloads into the product page; poll the
                # rendered content for a bounded time instead of
                # judging the first 403 response.
                html = ""
                title = ""
                deadline = started + CHALLENGE_WAIT_SECONDS
                while True:
                    try:
                        title = page.title()
                    except Exception:
                        title = ""
                    try:
                        html = page.content()
                    except Exception:
                        html = ""
                    if looks_like_product_page(html, product_id, item_id,
                                               title):
                        break
                    if clock() >= deadline:
                        break
                    page.wait_for_timeout(1_500)
                ok = looks_like_product_page(html, product_id, item_id, title)
                if record_response is not None and observation is not None:
                    record_response(observation, 200 if ok else status,
                                    getattr(response, "headers", None))
                if not ok:
                    if is_challenge_page(html, title):
                        globals()["_browser_challenged"] = True
                    print("LOWCHART_BROWSER_PAGE_FAILED " + str({
                        "product_id": product_id, "item_id": item_id,
                        "http_status": status,
                        "challenge": is_challenge_page(html, title),
                        "seconds": round(clock() - started, 1),
                    }))
                    return None
                # Best effort: scroll so the lazy native chart PNG loads
                # and is kept for chart capture. Never fail the page
                # fetch over the chart.
                try:
                    if cached_chart_png(product_id, item_id) is None:
                        page.evaluate(
                            "window.scrollTo(0, document.body.scrollHeight)")
                        chart_deadline = clock() + CHART_WAIT_SECONDS
                        while (cached_chart_png(product_id, item_id) is None
                               and clock() < chart_deadline):
                            page.wait_for_timeout(500)
                except Exception:
                    pass
                print("LOWCHART_BROWSER_PAGE_OK " + str({
                    "product_id": product_id, "item_id": item_id,
                    "initial_http_status": status,
                    "chart_png_bytes": len(
                        cached_chart_png(product_id, item_id) or b""),
                    "seconds": round(clock() - started, 1),
                }))
                return html
            finally:
                browser.close()
    except Exception as exc:
        if record_response is not None and observation is not None:
            try:
                record_response(observation, None,
                                error_type=type(exc).__name__)
            except Exception:
                pass
        print("LOWCHART_BROWSER_PAGE_ERROR " + type(exc).__name__)
        return None
