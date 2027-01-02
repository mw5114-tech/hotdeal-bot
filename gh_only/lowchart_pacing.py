"""Process-wide pacing and exact-item page reuse for Lowchart requests.

One product used to hit lowchart.com several times back to back (photo page,
price page, chart page, chart PNG), which correlates with intermittent
Cloudflare 403s from GitHub runners. This module keeps a minimum gap with
jitter between consecutive Lowchart requests in the same process and lets the
photo/price readers share one already-fetched exact-item page instead of
requesting the identical URL twice.

It never retries a denied request and never changes a caller's result: a 403
still flows to the existing no-retry Muse handoff exactly as before.
"""
from __future__ import annotations

import os
import random
import threading
import time

_LOCK = threading.Lock()
_last_request_at = 0.0
_page_cache: dict[tuple[str, str], tuple[float, str]] = {}

# 1.2s base gap + up to 0.8s jitter => consecutive Lowchart requests start
# 1.2-2.0s apart. One product needs only a handful of requests, so total
# publish latency grows by a few seconds at most.
DEFAULT_MIN_GAP_SECONDS = 1.2
DEFAULT_JITTER_SECONDS = 0.8
PAGE_CACHE_MAX_AGE_SECONDS = 180.0


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default
    return value if 0.0 <= value <= 10.0 else default


def wait_for_slot(*, sleeper=None, clock=None, rand=None) -> float:
    """Block until the next Lowchart request may start; return seconds slept.

    The slot is reserved under the lock before sleeping so concurrent callers
    queue behind each other instead of bursting together after the wait.
    """
    global _last_request_at
    clock = clock or time.monotonic
    sleeper = sleeper or time.sleep
    rand = rand or random.uniform
    gap = _env_seconds("JIRUM_LOWCHART_MIN_GAP_SECONDS",
                       DEFAULT_MIN_GAP_SECONDS)
    jitter = _env_seconds("JIRUM_LOWCHART_GAP_JITTER_SECONDS",
                          DEFAULT_JITTER_SECONDS)
    if gap <= 0 and jitter <= 0:
        return 0.0
    with _LOCK:
        now = clock()
        earliest = _last_request_at + gap + (rand(0.0, jitter) if jitter else 0.0)
        start = max(now, earliest) if _last_request_at else now
        _last_request_at = start
        delay = start - now
    if delay > 0:
        sleeper(delay)
    return delay


def store_page(product_id: str, item_id: str, html: str, *, clock=None, max_entries=None) -> None:
    """Remember one verified 200 exact-item page for in-process reuse."""
    if not (isinstance(product_id, str) and isinstance(item_id, str)
            and isinstance(html, str) and html):
        return
    clock = clock or time.monotonic
    with _LOCK:
        _page_cache[(product_id, item_id)] = (clock(), html)
        if max_entries is not None and len(_page_cache) > max_entries:
            oldest = min(_page_cache, key=lambda key: _page_cache[key][0])
            del _page_cache[oldest]


def cached_page(product_id: str, item_id: str, *, clock=None,
                max_age: float = PAGE_CACHE_MAX_AGE_SECONDS) -> str | None:
    """Return the shared exact-item HTML if fetched recently, else None."""
    clock = clock or time.monotonic
    with _LOCK:
        row = _page_cache.get((product_id, item_id))
        if row is None:
            return None
        fetched_at, html = row
        if clock() - fetched_at > max_age:
            del _page_cache[(product_id, item_id)]
            return None
        return html


def reset_for_tests() -> None:
    global _last_request_at
    with _LOCK:
        _last_request_at = 0.0
        _page_cache.clear()
