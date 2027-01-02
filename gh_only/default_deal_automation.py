"""Read-only @jirum deal enrichment: Telegram price + Lowchart exact-item photo and history.

CLI intentionally processes at most one recent Coupang post per execution (no cron,
no retries, no publishing, no affiliate rewriting). Default production photo
source is public Lowchart, never a Kakao login; legacy Kakao code is diagnostic only.
Product/option mismatches suppress historical discount claims.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from urllib import request, error
from urllib.parse import parse_qs, urlsplit

from gh_only.pipeline import COUPANG_KINDS, enrich_posts, fetch_public_html, identify_url
from gh_only.daangn_draft import normalized_title
from gh_only.shortlink_probe import one_hop, StopRedirect
from gh_only.lowchart_price_reference import fetch_one, build_url
from gh_only.default_deal_format import (
    create_default_preview, validated_history,
    validated_lowchart_observation, normalized_product_name, deal1_price_difference_notice,
)
from gh_only.affsdp_candidate import compose_affsdp_candidate
from gh_only.lowchart_product_photo import (
    lookup_exact_item_photo, download_exact_photo, is_coupang_cdn_url,
)
from gh_only.telegram_source_photo import download_source_photo
from gh_only.search_product_photo import (
    lookup_search_product_photo, download_search_photo,
)
ALLOWED_CDN = ("thumbnail.coupangcdn.com", "image.coupangcdn.com")
MAX_IMAGE_BYTES = 2_500_000


def resolve_identity(link: str) -> dict:
    """Resolve up to four trusted shortlink hops; never guess an itemId."""
    identity = identify_url(link)
    if identity.get("url_kind") == "coupang_shortlink":
        seen = set()
        current = link
        for _ in range(4):
            if current in seen:
                return {"status": "SHORTLINK_REDIRECT_LOOP"}
            seen.add(current)
            try:
                result = one_hop(current)
            except Exception as exc:
                return {"status": "SHORTLINK_ERROR", "error_type": type(exc).__name__}
            if result.get("result") == "DIRECT_PRODUCT_ID_CANDIDATE":
                identity = {
                    "url_kind": "coupang_shortlink",
                    "product_id": result.get("product_id"),
                    "item_id": result.get("item_id"),
                    "vendor_item_id": result.get("vendor_item_id"),
                }
                break
            nxt = result.get("next_url")
            if (result.get("result") != "ADDITIONAL_HOP_NEEDED"
                    or not isinstance(nxt, str)
                    or identify_url(nxt).get("url_kind") != "coupang_shortlink"):
                return {"status": result.get("result", "UNRESOLVED")}
            current = nxt
        else:
            return {"status": "SHORTLINK_REDIRECT_LIMIT"}
    if identity.get("url_kind") not in ("coupang_shortlink", "coupang_product"):
        return {"status": "NOT_COUPANG_PRODUCT"}
    p, i = identity.get("product_id"), identity.get("item_id")
    if not (isinstance(p, str) and p.isdigit()
            and isinstance(i, str) and i.isdigit()):
        return {**identity, "status": "EXACT_ITEM_ID_MISSING"}
    return {**identity, "status": "EXACT_ITEM_IDENTIFIED"}


def resolve_source(deal: dict) -> dict:
    link = deal.get("original_purchase_url") or ""
    if identify_url(link)["url_kind"] != "deal1_product":
        return resolve_identity(link)
    from gh_only.deal1 import resolve_deal1
    title = normalized_title(deal.get("source_text") or "")
    result = resolve_deal1(link, title, deal.get("sale_price_krw"))
    print("DEAL1_MATCH " + json.dumps({
        "source_id": deal.get("source_message_id"), **result,
    }, ensure_ascii=False))
    return result


class UnresolvedSourceIdentity(RuntimeError):
    """A source-specific failure before any affiliate issue or publish claim."""
    def __init__(self, source_id: int, identity: dict | None = None):
        self.source_id = source_id
        self.reason = ("SOURCE_NON_COUPANG_DESTINATION"
                       if isinstance(identity, dict)
                       and identity.get("status") == "DEAL1_UNEXPECTED_DESTINATION"
                       and identity.get("terminal_non_coupang") is True
                       else "SOURCE_EXACT_ITEM_UNRESOLVED")
        super().__init__(self.reason)



def get_kakao_og(link: str, secret: str) -> dict:
    """Single user-facing Kakao sharing OG lookup; no session file output."""
    out = {"status": "NOT_RUN", "submitted_queries": 0,
           "og_title": None, "og_url": None, "og_image": None}
    if not secret:
        out["status"] = "KAKAO_SESSION_SECRET_MISSING"
        return out
    from gh_only.kakao_og_authenticated_probe import (TOOL_URL, extract_og_table, safe_session_state)
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
        state = safe_session_state(secret)
        with sync_playwright() as play:
            browser = play.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(storage_state=state, locale="ko-KR")
                page = ctx.new_page()
                page.goto(TOOL_URL, wait_until="domcontentloaded", timeout=25000)
                p = urlsplit(page.url)
                if p.hostname == "accounts.kakao.com" or "/login" in p.path:
                    out["status"] = "KAKAO_LOGIN_EXPIRED"
                    return out
                if p.hostname != "developers.kakao.com":
                    out["status"] = "UNEXPECTED_PAGE"
                    return out
                try:
                    page.wait_for_load_state("networkidle", timeout=9000)
                except PWTimeout:
                    pass
                field = None
                for css in ('input[placeholder*="URL"]', 'input[aria-label*="URL"]',
                            'input[type="url"]', 'input[placeholder*="url"]'):
                    el = page.locator(css)
                    if el.count() and el.first.is_visible():
                        field = el.first
                        break
                if field is None:
                    out["status"] = "KAKAO_URL_FIELD_NOT_FOUND"
                    return out
                field.fill(link, timeout=6500)
                button = page.get_by_role("button", name=re.compile("메타 정보 조회"))
                if not button.count():
                    button = page.get_by_text("메타 정보 조회", exact=True)
                if not button.count():
                    out["status"] = "KAKAO_BUTTON_NOT_FOUND"
                    return out
                button.first.click(timeout=7000)
                out["submitted_queries"] = 1
                try:
                    page.get_by_text("og:image", exact=True).wait_for(timeout=18000)
                except PWTimeout:
                    pass
                md = extract_og_table(page)
                out.update({"status": "KAKAO_METADATA_READ" if md else "KAKAO_NO_METADATA",
                            "og_title": md.get("og:title"),
                            "og_url": md.get("og:url"),
                            "og_image": md.get("og:image")})
            finally:
                browser.close()
    except Exception as exc:
        out["status"] = "KAKAO_EXCEPTION"
        out["error_type"] = type(exc).__name__
    return out


def og_matches_product(og: dict, identity: dict) -> bool:
    page_url = og.get("og_url")
    if not isinstance(page_url, str):
        return False
    try:
        u = urlsplit(page_url)
    except ValueError:
        return False
    if u.scheme != "https" or u.username or u.password:
        return False
    if u.hostname in ("lowchart.com", "www.lowchart.com"):
        return (og.get("status") == "LOWCHART_EXACT_ITEM_IMAGE"
                and u.path.rstrip("/") ==
                f"/{identity.get('product_id')}-{identity.get('item_id')}"
                and not u.query)
    if (u.hostname not in ("coupang.com", "www.coupang.com")
            or u.path.rstrip("/") != f"/vp/products/{identity.get('product_id')}"):
        return False
    vendor = identity.get("vendor_item_id")
    og_vendor = parse_qs(u.query).get("vendorItemId", [])
    return not (vendor and og_vendor and (len(og_vendor) != 1 or og_vendor[0] != vendor))


def get_title_tokens(title: str | None) -> tuple[str, ...]:
    if not title:
        return ()
    base = re.split(r"\s+[-–]\s+", title, maxsplit=1)[0].strip()
    words = [w.strip(" ,()[]") for w in base.split() if len(w.strip(" ,()[]")) >= 2]
    weights = re.findall(r"\b\d+(?:\.\d+)?\s*(?:kg|g|ml|l|개|팩|입|봉|병|정)\b",
                         base, flags=re.I)
    # Brand + last one or two package quantities; strict title equivalence
    # also checked independently by validated_history.
    chosen = ([words[0]] if words else []) + [x.replace(" ", "") for x in weights[-2:]]
    return tuple(dict.fromkeys(chosen))


def download_og_photo(url: str | None, output: Path, source_message_id: int) -> dict:
    out = {"status": "NOT_DOWNLOADED", "saved_name": None,
           "bytes": 0, "width_height_verified": False}
    from gh_only.kakao_og_authenticated_probe import image_is_cdn
    if not isinstance(url, str) or not image_is_cdn(url):
        out["status"] = "NO_TRUSTED_CDN_URL"
        return out
    u = urlsplit(url)
    if u.hostname not in ALLOWED_CDN or u.username or u.password:
        out["status"] = "IMAGE_HOST_REJECTED"
        return out
    req = request.Request(url, headers={"Accept": "image/*"})
    opener = request.build_opener(StopRedirect)
    try:
        with opener.open(req, timeout=25) as resp:
            data = resp.read(MAX_IMAGE_BYTES + 1)
            mime = resp.headers.get_content_type()
            status = resp.status
    except Exception as exc:
        out["status"] = "IMAGE_FETCH_ERROR"
        out["error_type"] = type(exc).__name__
        return out
    ext = { "image/jpeg": ".jpg", "image/png": ".png",
            "image/webp": ".webp" }.get(mime)
    valid = ((ext == ".jpg" and data.startswith(b"\xff\xd8\xff"))
             or (ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
             or (ext == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"))
    if status != 200 or not valid or not (1000 <= len(data) <= MAX_IMAGE_BYTES):
        out["status"] = "IMAGE_INVALID"
        return out
    filename = f"jirum_{int(source_message_id)}_kakao_og{ext}"
    (output / filename).write_bytes(data)
    out.update({"status": "IMAGE_SAVED", "saved_name": filename, "bytes": len(data)})
    return out


def enrich_deal(deal: dict, output_dir: Path,
                resolver=resolve_identity, og_lookup=None,
                history_fetch=fetch_one, photo_downloader=None,
                session_secret: str = "", owner_tag: str = "",
                *, search_lookup=None, search_downloader=None,
                naver_price_lookup=None, fallcent_lookup=None,
                fallcent_high_lookup=None,
                fallcent_similar_current_lookup=None) -> dict:
    """Dependency-injected single item for deterministic offline contract tests."""
    from gh_only import naver_muse_handoff as muse_handoff
    source_id = deal.get("source_message_id")
    sale = deal.get("sale_price_krw")
    link = deal.get("original_purchase_url") or ""
    fallback_title = normalized_title(deal.get("source_text") or "") or deal.get("title")
    from gh_only.lowchart_deferred import DeferredLowchart, enabled as deferred_enabled, exact_identity
    retry_marker = deal.get("lowchart_retry") if deferred_enabled() else None
    cache_only = bool(retry_marker and retry_marker["phase"] == "cache")
    if retry_marker:
        identity = exact_identity(retry_marker["identity"])
    elif resolver is resolve_identity:
        identity = resolve_source(deal)
    else:
        identity = resolver(link)
    # Only production resolver: injected/offline resolvers remain network-free.
    if (resolver is resolve_identity and identity.get("status") == "EXACT_ITEM_ID_MISSING"):
        if muse_handoff.enabled():
            # Missing option IDs cannot be safely linked. Do not start a
            # multi-query Lowchart identity search in no-retry handoff mode.
            raise muse_handoff.LowchartHandoff(source_id, identity, "EXACT_ITEM_ID_REQUIRED")
        from gh_only.lowchart_option_recovery import recover_identity
        identity = recover_identity(identity, link, fallback_title)
    link_authoritative = identify_url(link).get("url_kind") == "deal1_product"
    if link_authoritative:
        # On a deferred retry the marker contains the already-resolved IDs.
        # A verified Lowchart/cache name can recover the title; never use the
        # Telegram title or attachment, even when the storefront is unavailable.
        fallback_title = identity.get("link_product_title") or None
    p, i = identity.get("product_id"), identity.get("item_id")
    # Explicit injectable overrides retain existing read-only regression
    # contracts; production never calls the login-based Kakao debugger.
    using_public_lowchart = og_lookup is None
    bundle_enabled = (
        using_public_lowchart and
        os.getenv("JIRUM_LOWCHART_BUNDLE_ENABLED") == "true" and
        identity.get("status") == "EXACT_ITEM_IDENTIFIED" and
        isinstance(p, str) and isinstance(i, str) and
        type(source_id) is int
    )
    cache_first = (bundle_enabled and history_fetch is fetch_one
                   and os.getenv("JIRUM_LOWCHART_CACHE_FIRST_ENABLED") == "true"
                   and type(sale) is int and 0 < sale <= 100_000_000)

    sku_enabled = cache_first and os.getenv("JIRUM_LOWCHART_SKU_CACHE_ENABLED") == "true"

    def read_sku_bundle(after_403=False):
        if not sku_enabled:
            return None
        from gh_only.lowchart_sku_cache import recover_sku_bundle
        return recover_sku_bundle(source_id, identity, output_dir, after_403=after_403)

    def read_ready_bundle():
        if not cache_first:
            return None
        from gh_only.lowchart_shared_bundle import recover_bundle
        shared = recover_bundle(source_id, identity, output_dir, wait=False, **({"require_chart": True} if cache_only else {}))
        if (shared is not None
                and validated_history(shared["history"], p, i, shared["title"]) is not None):
            print("LOWCHART_CACHE_FIRST_HIT source_id=" + str(source_id))
            return shared
        return None

    cached = read_ready_bundle() or read_sku_bundle(after_403=bool(retry_marker))
    if cache_only and (cached is None or cached.get("chart_path") is None):
        raise DeferredLowchart(source_id, identity)
    # Prefer Naver as the initial collector on an explicit joint dispatch;
    # independent backups retain their normal collection path.
    if (cached is None and cache_first and sku_enabled
            and os.getenv("JIRUM_LOWCHART_SIBLING_SOURCE_ID") == str(source_id)):
        import time
        for _ in range(5):
            time.sleep(4)
            cached = read_ready_bundle() or read_sku_bundle()
            if cached is not None:
                print("LOWCHART_SIBLING_INITIAL_WAIT_HIT source_id=" + str(source_id))
                break
    if using_public_lowchart:
        def og_lookup(_link, _session):
            if cache_first and not muse_handoff.enabled():
                return lookup_exact_item_photo(identity, fallback_title, ready=ready_photo)
            return lookup_exact_item_photo(identity, fallback_title)
        photo_downloader = photo_downloader or download_exact_photo
    else:
        photo_downloader = photo_downloader or download_og_photo
    def cached_og(shared):
        return {
            "status": "LOWCHART_EXACT_ITEM_IMAGE",
            "og_title": shared["title"],
            "og_url": build_url(p, i),
            "og_image": shared["image_url"],
            "lowchart_title_verified": True,
            "image_source": "lowchart_exact_item_public_page",
            "image_match_basis": "EXACT_LOWCHART_PRODUCT_ID_AND_ITEM_ID",
            "image_same_named_option": False,
        }

    def ready_photo():
        nonlocal cached
        shared = read_ready_bundle()
        if shared is None or shared.get("chart_path") is None:
            return None
        cached = shared
        print("LOWCHART_RETRY_STOP_SHARED_READY source_id=" + str(source_id))
        return cached_og(shared)

    def ready_history():
        if ready_photo() is None:
            return None
        return {**cached["history"], "shared_from_verified_sibling": True}

    relay_chart = None
    if cached is not None:
        og = cached_og(cached)
    else:
        og = (og_lookup(link, session_secret)
              if identity.get("status") == "EXACT_ITEM_IDENTIFIED"
              else {"status": "UNRESOLVED_COUPANG_ITEM", "og_title": None,
                    "og_url": None, "og_image": None})
        if muse_handoff.enabled() and using_public_lowchart and identity.get("status") == "EXACT_ITEM_IDENTIFIED":
            if cache_first and os.getenv("JIRUM_LOWCHART_ORACLE_RELAY_ENABLED") == "true":
                from gh_only.lowchart_oracle_relay import lookup
                relayed = lookup(og, identity, fallback_title, get_title_tokens(fallback_title),
                                 sale, source_id)
                if relayed is not None:
                    og, relay_chart = relayed
            failure = muse_handoff.failure_reason(og)
            if failure:
                raise muse_handoff.LowchartHandoff(source_id, identity, failure,
                    og.get("og_title") if og.get("lowchart_title_verified") is True else None)
        # A sibling may finish during the normal photo request. Read the
        # ready verified bundle once before issuing a separate price request.
        if og.get("http_status") == 403:
            cached = read_ready_bundle() or read_sku_bundle(after_403=True)
            if cached is not None:
                og = cached_og(cached)
    if (deferred_enabled() and using_public_lowchart and cached is None
            and og.get("http_status") == 403
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"):
        # Do not repeat the denied identical page as a separate price request.
        raise DeferredLowchart(source_id, identity, og.get("retry_after_seconds"))
    lowchart_unlisted = (og.get("http_status") == 200
                         and og.get("status") == "LOWCHART_CONFIRMED_UNLISTED_200")
    og_title = og.get("og_title") if isinstance(og.get("og_title"), str) else None
    # Safety: if OG explicitly contradicts link product/vendor, do not use its
    # image or price-title identity. Still keep the source sale.
    matching = (identity.get("status") == "EXACT_ITEM_IDENTIFIED"
                and og_matches_product(og, identity))
    # The name displayed in BOTH Daangn headline and body comes from the
    # verified exact-item Lowchart page. Telegram is retained for diagnostics
    # only when the page is unavailable; the draft then cannot be published.
    lowchart_title_verified = bool(
        using_public_lowchart
        and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
        and og.get("lowchart_title_verified") is True
        and isinstance(og_title, str) and bool(og_title.strip())
        and og.get("og_url") == build_url(p, i)
    )
    title = (
        og_title.strip() if lowchart_title_verified
        else fallback_title if using_public_lowchart
        else (re.split(r"\s+[-–]\s+", og_title, maxsplit=1)[0]
              if matching and og_title else fallback_title)
    )
    if link_authoritative and lowchart_title_verified:
        fallback_title = title
    history = {"reason": "LINK_OR_OG_NOT_VERIFIED", "usable_historical_reference": False}
    average = None
    # Independent price query: photo failure cannot suppress an otherwise
    # verifiable exact productId/itemId price history.
    price_title = (og_title if matching or lowchart_title_verified else
                   fallback_title if using_public_lowchart else None)
    price_lookup_allowed = (
        identity.get("status") == "EXACT_ITEM_IDENTIFIED"
        and type(sale) is int and 0 < sale <= 100_000_000
        and isinstance(price_title, str) and bool(price_title.strip())
        and (using_public_lowchart or matching)
    )
    if price_lookup_allowed:
        try:
            # Prefer the SAME verified product HTML already fetched for
            # the photo. One public request per SKU instead of two reduces
            # transient WAF/403 mismatches and saves runner/network time.
            snapshot = og.get("_verified_public_item_html")
            if cached is not None:
                history = {**cached["history"], "shared_from_verified_sibling": True}
            elif (using_public_lowchart and history_fetch is fetch_one
                    and lowchart_title_verified
                    and isinstance(snapshot, str) and snapshot):
                from gh_only.lowchart_price_reference import parse_reference
                history = {
                    "http_status": 200,
                    **parse_reference(snapshot, build_url(p, i), p, i,
                                      get_title_tokens(price_title), sale)
                }
                history["read_from_verified_photo_response"] = True
            elif lowchart_unlisted:
                history = {"http_status": 200, "reason": "LOWCHART_CONFIRMED_UNLISTED_200",
                           "usable_historical_reference": False}
            elif (using_public_lowchart and sku_enabled and og.get("http_status") == 403
                  and (og.get("retry_exhausted") or og.get("retry_after_seconds"))):
                # Same exact public HTML route was already denied. Keep the
                # photo retry budget; do not repeat it under another label.
                history = {"http_status":403,"reason":"HTTP_ERROR",
                           "usable_historical_reference":False,"same_page_denial_reused":True}
                print("LOWCHART_DUPLICATE_PRICE_REQUEST_SUPPRESSED source_id=" + str(source_id))
            elif cache_first and not muse_handoff.enabled():
                history = history_fetch(p, i, get_title_tokens(price_title), sale,
                                        ready=ready_history)
                if cached is not None:
                    og = cached_og(cached)
                    og_title = title = price_title = cached["title"]
                    matching = og_matches_product(og, identity)
                    lowchart_title_verified = True
            else:
                history = history_fetch(p, i, get_title_tokens(price_title), sale)
            average = validated_history(history, p, i, price_title)
            history["comparison_verification"] = (
                "EXACT_ITEM_AVERAGE_VERIFIED" if average is not None
                else "NO_VERIFIED_EXACT_ITEM_AVERAGE"
            )
        except Exception as exc:
            history = {"reason": "HISTORY_QUERY_ERROR",
                       "error_type": type(exc).__name__}

    if muse_handoff.enabled() and using_public_lowchart and price_lookup_allowed:
        failure = muse_handoff.failure_reason(history, stage="history")
        if failure:
            raise muse_handoff.LowchartHandoff(source_id, identity, failure,
                                               og_title if lowchart_title_verified else None)

    # Both channels can hit different Lowchart GitHub runner outcomes for the
    # same Telegram source (e.g., 96120: Naver 403; Daangn 200/10,840 KRW).
    # Publish only locally verified public historical means, and if a runner
    # was denied, briefly consult the OTHER runner's immutable exact-SKU
    # receipt. Never substitute current price or another source's item.
    if (cached is None and not lowchart_unlisted and using_public_lowchart and history_fetch is fetch_one
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
            and isinstance(p, str) and isinstance(i, str)
            and type(source_id) is int):
        from gh_only.lowchart_shared_reference import maybe_share_or_recover
        recovered = maybe_share_or_recover(
            source_id, p, i, history, price_title,
        )
        if average is None and recovered is not None:
            from gh_only.default_deal_format import same_named_option
            sibling_title = recovered.get("page_title")
            if (not lowchart_title_verified or
                    same_named_option(price_title, sibling_title)):
                sibling_average = validated_history(
                    recovered, p, i, sibling_title)
                if sibling_average is not None:
                    history = {**recovered, "shared_from_verified_sibling": True}
                    average = sibling_average
                    print("LOWCHART_SHARED_PRICE_USED " + json.dumps({
                        "source_id": source_id, "product_id": p, "item_id": i,
                        "average_krw": average,
                    }, ensure_ascii=False))

    # STRICT price priority: exact-item Lowchart observed average -> exact-item
    # Fallcent public snapshot. Naver shopping comparison is NEVER used.
    # Fallcent prices must be explicitly visible on the product's verified ID
    # page, not inferred from a sale-percent badge or representative search image.
    comparison_price = average
    comparison_source = "lowchart_public_history"
    if using_public_lowchart and average is None and price_lookup_allowed:
        for field, label in (
            ("observed_high_krw", "lowchart_observed_high"),
            ("observed_current_krw", "lowchart_observed_current"),
            ("observed_low_krw", "lowchart_observed_low"),
        ):
            value = validated_lowchart_observation(
                history, p, i, price_title, field
            )
            if value is not None:
                comparison_price = value
                comparison_source = label
                break
    fallcent_high = {"status": "NOT_ATTEMPTED", "observed_high_krw": None}
    image_source = og.get(
        "image_source",
        "lowchart_exact_item_public_page" if using_public_lowchart
        else "legacy_kakao_og",
    )
    photo = {"status": "NO_MATCHING_PRODUCT_IMAGE", "saved_name": None}
    if not matching:
        eligible_cdn = False
    elif image_source == "lowchart_exact_item_public_page":
        eligible_cdn = is_coupang_cdn_url(og.get("og_image"))
    else:
        # A legacy diagnostic OG photo must not require Playwright at import
        # time; the same strict Coupang CDN allowlist is already available.
        eligible_cdn = is_coupang_cdn_url(og.get("og_image"))
    if cached is not None:
        imgpath = cached["photo_path"]
        photo = {
            "status": "IMAGE_SAVED", "saved_name": imgpath.name,
            "bytes": imgpath.stat().st_size,
            "image_source": "lowchart_exact_item_public_page",
        }
    elif matching and eligible_cdn:
        photo = photo_downloader(og["og_image"], output_dir, source_id)
        if relay_chart is not None and photo.get("status") == "IMAGE_SAVED":
            from gh_only.lowchart_shared_bundle import _photo_quality
            path = output_dir / photo["saved_name"]
            if not _photo_quality(path.read_bytes(), path.suffix):
                path.unlink()
                photo = {"status": "LOWCHART_IMAGE_CONTENT_INVALID", "saved_name": None}
    if (muse_handoff.enabled() and using_public_lowchart and cached is None
            and not lowchart_unlisted and photo.get("status") != "IMAGE_SAVED"
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"):
        raise muse_handoff.LowchartHandoff(source_id, identity,
            "LOWCHART_PHOTO_UNAVAILABLE", og_title if lowchart_title_verified else None)
    # Preserve the underlying download outcome before bundle/fallback logic
    # replaces an unavailable image with the generic missing-photo status.
    exact_photo_attempt = None
    if (using_public_lowchart and cached is None and matching and eligible_cdn
            and photo.get("status") != "IMAGE_SAVED"):
        exact_photo_attempt = {
            "provider": "lowchart_exact_cdn",
            "status": photo.get("status"),
            "error_type": photo.get("error_type"),
        }
        if photo.get("status") != "IMAGE_SAVED":
            print("LOWCHART_EXACT_PHOTO_DOWNLOAD " + json.dumps({
                "source_id": source_id, **exact_photo_attempt,
            }, ensure_ascii=False))

    # One runner's successful exact Lowchart page is the source of truth for
    # BOTH channels. The dedicated GitHub cache branch now transports actual
    # image bytes and original chart PNG, not merely a price or guessed URL.
    # Product/item/source binding and independent image integrity checks are
    # applied on both write and read. No other product's image is accepted.
    if bundle_enabled and cached is None and not lowchart_unlisted:
        from gh_only.lowchart_shared_bundle import (
            publish_bundle, recover_bundle, prepare_native_chart,
        )
        if (lowchart_title_verified and matching and average is not None
                and image_source == "lowchart_exact_item_public_page"
                and photo.get("status") == "IMAGE_SAVED"
                and isinstance(photo.get("saved_name"), str)):
            source_photo = output_dir / photo["saved_name"]
            # Capture original chart while a runner has Lowchart access.
            # The publisher later consumes the same verified local file.
            if relay_chart is None:
                native_chart = prepare_native_chart(identity, output_dir, source_id)
            else:
                native_chart = output_dir / f"jirum_{source_id}_lowchart_chart.png"
                native_chart.write_bytes(relay_chart)
            if (muse_handoff.enabled() and os.getenv("JIRUM_LOWCHART_CHART_IMAGE_ENABLED") == "true"
                    and native_chart is None):
                raise muse_handoff.LowchartHandoff(source_id, identity, "LOWCHART_CHART_UNAVAILABLE", og_title)
            stored = publish_bundle(
                source_id, identity, history, og_title.strip(),
                og.get("og_image"), source_photo, native_chart,
            )
            print("LOWCHART_BUNDLE_PUBLISH_RESULT " + json.dumps({
                "source_id": source_id, "stored": stored,
                "chart_ready": native_chart is not None,
            }))
        else:
            # E.g. 96396: Daangn 403 and Naver 200. Wait for the real
            # source image/title/chart from the successful sibling.
            shared = recover_bundle(
                source_id, identity, output_dir,
            )
            if shared is not None:
                title = shared["title"]
                og_title = shared["title"]
                price_title = title
                lowchart_title_verified = True
                og = {
                    "status": "LOWCHART_EXACT_ITEM_IMAGE",
                    "og_title": title,
                    "og_url": build_url(p, i),
                    "og_image": shared["image_url"],
                    "lowchart_title_verified": True,
                    "image_source": "lowchart_exact_item_public_page",
                    "image_match_basis": "EXACT_LOWCHART_PRODUCT_ID_AND_ITEM_ID",
                    "image_same_named_option": False,
                }
                matching = og_matches_product(og, identity)
                image_source = "lowchart_exact_item_public_page"
                imgpath = shared["photo_path"]
                photo = {
                    "status": "IMAGE_SAVED",
                    "saved_name": imgpath.name,
                    "bytes": imgpath.stat().st_size,
                    "image_source": "lowchart_exact_item_public_page",
                }
                if average is None:
                    recovered_history = shared["history"]
                    sibling_average = validated_history(
                        recovered_history, p, i, title)
                    if sibling_average is not None:
                        history = {**recovered_history,
                                   "shared_from_verified_sibling": True}
                        average = sibling_average
                        comparison_price = sibling_average
                        comparison_source = "lowchart_public_history"
                print("LOWCHART_BUNDLE_EXACT_ITEM_USED " + json.dumps({
                    "source_id": source_id, "product_id": p,
                    "item_id": i,
                    "image_shared": True,
                    "chart_shared": shared["chart_path"] is not None,
                    "name_shared": True,
                    "mean_krw": average,
                }, ensure_ascii=False))

    # Search-result thumbnails do NOT prove product identity. When verified
    # Lowchart media sharing is enabled, do not allow a random Naver first
    # image or Fallcent representative photo into the publisher.
    # Photo order: verified Lowchart original -> verified sibling.
    # Search results are representative images, not exact item/option proof.
    if link_authoritative and lowchart_title_verified:
        fallback_title = title
    source_photo_verified = False
    telegram_404_sale_only = bool(
        not link_authoritative and using_public_lowchart and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
        and og.get("http_status") == 404 and history.get("http_status") == 404
        and comparison_price is None and photo.get("status") != "IMAGE_SAVED"
        and type(sale) is int and sale > 0
    )
    search_result = {"status": "NOT_ATTEMPTED"}
    search_photo_verified = False
    search_title = None
    provider_photo = {}
    photo_attempts = [exact_photo_attempt] if exact_photo_attempt is not None else []
    if telegram_404_sale_only:
        from gh_only.telegram_source_photo import fetch_404_source_photo
        source_media = fetch_404_source_photo(deal, output_dir)
        photo_attempts.append({"provider": "telegram_404", "status": source_media.get("status")})
        if source_media.get("status") == "IMAGE_SAVED":
            photo = {k: source_media[k] for k in ("status", "saved_name", "bytes", "image_source")}
            image_source = "telegram_attached_photo"
            title = source_media["source_title"]
            source_photo_verified = True
            print("TELEGRAM_404_SALE_ONLY_READY source_id=" + str(source_id))
    if (not link_authoritative and using_public_lowchart and not bundle_enabled and not telegram_404_sale_only
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
            and photo.get("status") != "IMAGE_SAVED"):
        from gh_only.fallcent_search_photo import fetch_fallcent_product_photo
        fetch_fallcent = fallcent_lookup or fetch_fallcent_product_photo
        try:
            provider_photo = fetch_fallcent(
                fallback_title or title, output_dir, source_id)
        except Exception as exc:
            provider_photo = {"status": "FALLCENT_LOOKUP_ERROR",
                              "error_type": type(exc).__name__}
        photo_attempts.append({
            "provider": "fallcent_search",
            "status": provider_photo.get("status"),
            "error_type": provider_photo.get("error_type"),
        })
        if (provider_photo.get("status") != "IMAGE_SAVED"
                or provider_photo.get("image_source") != "fallcent_search_representative"
                or provider_photo.get("representative_fallcent_image") is not True):
            from gh_only.naver_web_image_photo import fetch_first_naver_photo
            try:
                provider_photo = fetch_first_naver_photo(
                    fallback_title or title, output_dir, source_id)
            except Exception as exc:
                provider_photo = {"status": "NAVER_IMAGE_LOOKUP_ERROR",
                                  "error_type": type(exc).__name__}
            photo_attempts.append({
                "provider": "naver_web",
                "status": provider_photo.get("status"),
                "error_type": provider_photo.get("error_type"),
            })
        if provider_photo.get("status") == "IMAGE_SAVED":
            photo = {k: provider_photo[k] for k in ("status", "saved_name",
                     "bytes", "image_source") if k in provider_photo}
            image_source = provider_photo["image_source"]
            title = fallback_title or title
        else:
            photo = {"status": "PHOTO_EVIDENCE_UNAVAILABLE", "saved_name": None}
    if (bundle_enabled and lowchart_unlisted and fallback_title
            and photo.get("status") != "IMAGE_SAVED"
            and os.getenv("JIRUM_NAVER_API_UNLISTED_FALLBACK") == "true"):
        from gh_only.naver_api_image_photo import fetch_matched_photo
        provider_photo = fetch_matched_photo(fallback_title, output_dir, source_id)
        photo_attempts.append({"provider": "naver_api", "status": provider_photo.get("status")})
        if provider_photo.get("status") == "IMAGE_SAVED":
            photo = {k: provider_photo[k] for k in ("status", "saved_name", "bytes", "image_source")}
            image_source = provider_photo["image_source"]
            title = fallback_title
            print("NAVER_API_UNLISTED_PHOTO_READY source_id=" + str(source_id))
    if bundle_enabled and photo.get("status") != "IMAGE_SAVED":
        photo = {"status": "PHOTO_EVIDENCE_UNAVAILABLE", "saved_name": None}
    representative_naver_api_image = (
        lowchart_unlisted and provider_photo.get("status") == "IMAGE_SAVED"
        and provider_photo.get("representative_naver_api_image") is True
        and image_source == "naver_api_matched_image"
    )
    provider_verified = False
    representative_fallcent_image = (
        provider_photo.get("status") == "IMAGE_SAVED"
        and provider_photo.get("image_source") == "fallcent_search_representative"
        and provider_photo.get("representative_fallcent_image") is True
        and provider_photo.get("image_match_basis") ==
            "UNVERIFIED_FALLCENT_SEARCH_RESULT"
    )
    representative_naver_image = (
        provider_photo.get("status") == "IMAGE_SAVED"
        and provider_photo.get("image_source") == "naver_web_first_image"
        and provider_photo.get("image_match_basis") ==
            "UNVERIFIED_FIRST_NAVER_IMAGE_RESULT"
    )
    # Owner requested NAME-based Fallcent current-price fallback when an
    # exact Lowchart price is unavailable. Different weights/pack counts are
    # intentionally allowed, but the display MUST say 'similar product'.
    # Do not compute any percentage or imply the same Coupang item/option.
    similar_fallcent = {
        "status": "NOT_ATTEMPTED", "observed_current_krw": None,
    }
    similar_query_title = fallback_title or title
    if (similar_query_title and using_public_lowchart and not telegram_404_sale_only and comparison_price is None
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
            and type(sale) is int and 0 < sale <= 100_000_000
            and os.getenv("JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED") == "true"):
        try:
            from gh_only.fallcent_similar_current import (
                fetch_similar_current, valid_search_price,
            )
            query = fallcent_similar_current_lookup or fetch_similar_current
            similar_fallcent = query(similar_query_title)
            found_price = valid_search_price(
                similar_fallcent, similar_query_title)
            if found_price is not None:
                comparison_price = found_price
                comparison_source = "fallcent_similar_search_current"
        except Exception as exc:
            similar_fallcent = {
                "status": "FALLCENT_SIMILAR_SEARCH_ERROR",
                "observed_current_krw": None,
                "error_type": type(exc).__name__,
            }

    # If the similar-current listing fails, keep the existing strict
    # exact-item Fallcent evidence path as an additional fallback.
    # A representative photo alone is never historical price proof.
    if (similar_query_title and using_public_lowchart and not telegram_404_sale_only and comparison_price is None
            and identity.get("status") == "EXACT_ITEM_IDENTIFIED"
            and type(sale) is int and 0 < sale <= 100_000_000):
        try:
            if fallcent_high_lookup is None:
                from gh_only.fallcent_high_reference import fetch_exact_fallcent_high
                fallcent_high_lookup = fetch_exact_fallcent_high
            fallcent_high = fallcent_high_lookup(identity, fallback_title or title)
            from gh_only.fallcent_high_reference import exact_item_title_compatible
            source_page = urlsplit(fallcent_high.get("source_url") or "")
            verified = (
                fallcent_high.get("status") in (
                    "HIGH_FOUND", "FALLCENT_HIGH_NOT_VISIBLE"
                )
                and fallcent_high.get("product_id") == p
                and fallcent_high.get("item_id") == i
                and exact_item_title_compatible(
                    fallback_title or title,
                    fallcent_high.get("source_title")
                )
                and source_page.scheme == "https"
                and source_page.hostname in ("fallcent.com", "www.fallcent.com")
                and source_page.path.startswith("/product/")
            )
            high = fallcent_high.get("observed_high_krw")
            fallcent_average = fallcent_high.get("observed_average_krw")
            average_ok = (
                verified and type(fallcent_average) is int
                and 100 <= fallcent_average <= 100_000_000
                and fallcent_high.get("average_basis") ==
                    "fallcent_public_visible_observed_average"
            )
            high_ok = (
                verified and fallcent_high.get("status") == "HIGH_FOUND"
                and type(high) is int and 100 <= high <= 100_000_000
                and fallcent_high.get("price_basis") ==
                    "fallcent_public_visible_historical_high"
            )
            # User-selected fallback order after verified Lowchart average:
            # Fallcent's *visible, verified historical HIGH* takes precedence
            # over its average. Never call it a typical/normal selling price.
            if high_ok:
                comparison_price = high
                comparison_source = "fallcent_observed_high"
            elif average_ok:
                # Only when the exact-item high is not visible/verified.
                comparison_price = fallcent_average
                comparison_source = "fallcent_observed_average"
            elif (verified and
                  fallcent_high.get("current_basis") ==
                  "fallcent_public_visible_current" and
                  type(fallcent_high.get("observed_current_krw")) is int):
                comparison_price = fallcent_high["observed_current_krw"]
                comparison_source = "fallcent_observed_current"
            elif (verified and
                  fallcent_high.get("low_basis") ==
                  "fallcent_public_visible_historical_low" and
                  type(fallcent_high.get("observed_low_krw")) is int):
                comparison_price = fallcent_high["observed_low_krw"]
                comparison_source = "fallcent_observed_low"
            # Current and low remain explicitly labelled, NEVER 'usual price'
            # or merchant list price. Fallcent's percent badge is diagnostic.
        except Exception as exc:
            fallcent_high = {"status": "FALLCENT_PRICE_QUERY_ERROR",
                             "observed_high_krw": None,
                             "observed_current_krw": None,
                             "observed_low_krw": None,
                             "observed_average_krw": None,
                             "error_type": type(exc).__name__}
    naver_price = {"status": "DISABLED_BY_USER_PRICE_SOURCE_POLICY",
                   "price_krw": None}
    caption = create_default_preview(
        sale, title, comparison_price, source_id,
        reference_source=comparison_source)
    if telegram_404_sale_only and source_photo_verified:
        caption["caption"] = (f"[핫딜] {caption['product_name']}\n\n"
                              f"🔥 핫딜 특가 : {sale:,}원")
    # Omit the routine source-specific notice. Keep only a measured price
    # difference so a displayed price is not confused with the advertised deal.
    notice = deal1_price_difference_notice(identity, sale)
    if notice:
        caption["caption"] += "\n\n" + notice
    # Log ONLY public source-price decisions, never link secrets or cookies.
    # An operator can now tell "no price on site" apart from "photo failed"
    # and "exact-item/title verification rejected the price".
    print("JIRUM_PRICE_REFERENCE_DECISION " + json.dumps({
        "source_id": source_id,
        "product_id": p,
        "item_id": i,
        "lowchart_http": history.get("http_status"),
        "lowchart_sku_cache_observed_at_utc": history.get("sku_cache_observed_at_utc"),
        "lowchart_sku_cache_after_403": history.get("sku_cache_after_403",False),
        "lowchart_status": history.get("reason"),
        "lowchart_average_krw": history.get("observed_average_krw"),
        "lowchart_price_verified": history.get("visible_exact_item_prices_verified"),
        "lowchart_shared_verified_mean": history.get("shared_from_verified_sibling") is True,
        "lowchart_shared_photo_response": history.get("read_from_verified_photo_response") is True,
        "photo_status": og.get("status"),
        "fallcent_status": fallcent_high.get("status"),
        "fallcent_similar_status": similar_fallcent.get("status"),
        "fallcent_similar_reference": comparison_source == "fallcent_similar_search_current",
        "comparison_source": (comparison_source if comparison_price is not None else None),
        "comparison_price_krw": comparison_price,
        "discount_pct": caption.get("approx_discount_vs_reference_pct"),
        "under_one_pct": caption.get("reference_discount_under_one_pct"),
        "no_external_post": True,
    }, ensure_ascii=False))
    # The candidate is composed ONLY from the already-resolved product/item.
    # It has not been formally issued and its commission credit is unknown.
    candidate = (
        compose_affsdp_candidate(
            identity, owner_tag, subid=os.getenv("COUPANG_PARTNER_SUBID", "")
        ) if owner_tag else
        {"status": "OWNER_LPTAG_NOT_CONFIGURED", "candidate_url": None,
         "official_link_issued": False, "commission_attribution_verified": False,
         "ready_for_automatic_publication": False}
    )
    if candidate.get("candidate_url"):
        caption["caption"] += (
            "\n\n🛒 쿠팡에서 상품정보 더보기 : " + candidate["candidate_url"]
        )
    return {
        "source_post_url": deal.get("source_post_url"),
        "source_message_id": source_id,
        "status": "DRAFT_ONLY_DO_NOT_PUBLISH",
        "caption": caption,
        "product_identity": identity,
        "og_title": og_title,
        "og_url": og.get("og_url"),
        "lowchart_title_verified": lowchart_title_verified,
        "lowchart_product_title": og_title.strip() if lowchart_title_verified else None,
        "product_name_source": (
            "lowchart_exact_item_page" if lowchart_title_verified
            else "deal1_link_selected_title" if (
                link_authoritative and isinstance(identity.get("link_product_title"), str))
            else "telegram_product_title" if (
                source_photo_verified or representative_naver_api_image or representative_naver_image or representative_fallcent_image)
            else "unverified_fallback"
        ) if using_public_lowchart else "legacy_kakao",
        "search_product_title": search_title,
        "image_search_product_id_verified": search_photo_verified,
        "image_search_title_verified": search_photo_verified,
        "image_search_exact_item_id_verified": False,
        "search_status": (provider_photo.get("status") if (
            representative_naver_image or representative_fallcent_image)
            else search_result.get("status")),
        "search_provider": ("naver_image_index" if search_photo_verified else None),
        "kakao_status": og.get("status"),
        "kakao_product_match": matching and image_source == "legacy_kakao_og",
        "image_product_match": matching or provider_verified,
        "image_source": image_source,
        "image_metadata_status": og.get("status"),
        "image_http_status": og.get("http_status"),
        "image_error_type": og.get("error_type"),
        "source_photo_verified": source_photo_verified,
        "telegram_404_sale_only": telegram_404_sale_only and source_photo_verified,
        "image_match_basis": (
            "UNVERIFIED_FALLCENT_SEARCH_RESULT" if representative_fallcent_image
            else "UNVERIFIED_FIRST_NAVER_IMAGE_RESULT" if representative_naver_image
            else "NAVER_API_TITLE_OPTION_MATCH_REPRESENTATIVE" if representative_naver_api_image
            else og.get("image_match_basis")
        ),
        "image_same_named_option": (
            provider_photo.get("image_provider_item_id") == i if provider_verified
            else og.get("image_same_named_option")
        ),
        "image_provider_verified": provider_verified,
        "representative_naver_image": representative_naver_image,
        "representative_naver_api_image": representative_naver_api_image,
        "naver_api_query_title": provider_photo.get("image_query_title") if representative_naver_api_image else None,
        "representative_fallcent_image": representative_fallcent_image,
        "image_provider_title": provider_photo.get("image_provider_title"),
        "image_provider_product_id": provider_photo.get("image_provider_product_id"),
        "image_provider_item_id": provider_photo.get("image_provider_item_id"),
        "photo_provider_attempts": photo_attempts,
        "photo": photo,
        "history": history,
        "history_avg_accepted": average is not None,
        "price_lookup_attempted": bool(price_lookup_allowed),
        "price_reference_verified": comparison_price is not None,
        "price_reference_missing_reason": (
            None if comparison_price is not None
            else (fallcent_high.get("status")
                  if fallcent_high.get("status") != "NOT_ATTEMPTED"
                  else history.get("reason"))
        ),
        "naver_price_lookup": naver_price,
        "fallcent_high_lookup": fallcent_high,
        "fallcent_similar_price_lookup": similar_fallcent,
        "fallcent_similar_query_title": similar_query_title,
        "comparison_price_source": (comparison_source if comparison_price is not None else None),
        "observed_low_verified_for_deal": (
            average is not None
            and not history.get("sku_cache_observed_at_utc")
            and type(history.get("observed_low_krw")) is int
            and type(sale) is int
            and sale <= history["observed_low_krw"]
        ),
        "image_exact_option_verified": False,
        "image_exact_item_page_verified": bool(
            matching and image_source == "lowchart_exact_item_public_page"),
        "price_is_live_coupang_verified": False,
        "posts_published": 0,
        "personal_affiliate_link_created": False,
        "affsdp": candidate,
        "composed_affiliate_url": candidate.get("candidate_url"),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default="default-deal-drafts")
    parser.add_argument("--max-source-posts", type=int, default=8)
    parser.add_argument("--exclude-source-id", type=int, action="append", default=[])
    parser.add_argument("--source-id", type=int, default=None)
    args = parser.parse_args()
    if not 1 <= args.max_source_posts <= 20:
        parser.error("max-source-posts must be 1..20")
    root = Path(args.output_dir)
    root.mkdir(parents=True, exist_ok=True)
    evidence = enrich_posts(fetch_public_html(), max_posts=args.max_source_posts)
    # Latest viable Coupang post only; explicit one metadata lookup per run.
    eligible = [d for d in reversed(evidence)
                if d.get("url_kind") in COUPANG_KINDS
                and isinstance(d.get("sale_price_krw"), int)
                and d["sale_price_krw"] > 0]
    selected = next(
        (d for d in eligible
         if d.get("source_message_id") not in args.exclude_source_id
         and (args.source_id is None or d.get("source_message_id") == args.source_id)),
        None
    )
    results = []
    if selected is not None:
        results.append(enrich_deal(selected, root,
                                  session_secret=os.getenv("KAKAO_DEV_STORAGE_STATE_JSON", ""),
                                  owner_tag=os.getenv("COUPANG_PARTNER_LPTAG", "")))
    report = {
        "schema": "github-jirum-default-price-photo-affsdp-draft-v2",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "https://t.me/s/jirum",
        "source_posts_sampled": len(evidence),
        "eligible_coupang_posts": len(eligible),
        "attempted_items": len(results),
        "max_metadata_lookups": 1,
        "publish_count": 0,
        "affiliate_link_issuance_count": 0,
        "affiliate_commission_verified": False,
        "drafts": results,
    }
    (root / "drafts.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (root / "captions.txt").write_text(
        "\n\n".join(r["caption"]["caption"] for r in results) +
        ("\n" if results else ""), encoding="utf-8")
    safe = [{
        "message_id": r["source_message_id"],
        "sale": r["caption"]["sale_price_krw"],
        "observed_average": r["caption"]["observed_average_krw"],
        "approx_discount": r["caption"]["approx_discount_vs_historical_mean_pct"],
        "history_reason": r["history"].get("reason"),
        "og_status": r["kakao_status"],
        "photo_status": r["photo"]["status"],
        "image_file": r["photo"].get("saved_name"),
        "affsdp_status": r["affsdp"]["status"],
        "has_composed_url": bool(r["composed_affiliate_url"])
    } for r in results]
    print("JIRUM_DEFAULT_AUTOMATION " + json.dumps(
        {"source_posts": len(evidence), "eligible": len(eligible),
         "drafts": safe, "published": 0}, ensure_ascii=False))


if __name__ == "__main__":
    main()
