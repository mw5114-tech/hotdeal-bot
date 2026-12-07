"""A/B-tier Coupang API Radar -> Naver Blog publisher.

Completely independent from Telegram, Daangn and the existing Naver FIFO.
No daily post quota; release at most one product after a verified 15-minute gap.
A durable claim is written BEFORE any submit;
uncertain failures are quarantined and never auto-retried.

A: exact product/item plus Lowchart-verified >=15% real observed discount.
B: official same-day Goldbox API product without an unverified discount claim.
Both require an exact API product/item URL, valid product image, officially
issued naverblog deeplink, and authenticated SmartEditor session.

No false firsthand reviews; no invented discount/normal price.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path

from api_radar.collector import safe_url
from api_radar.quality import (QualityError, resolve_exact_identity,
                               check_exact_history, download_verified_image)
from api_radar.state_store import load_state, save_state, RadarStateError
from api_radar.trend import TrendError, matching_topic, fetch_topic_trend
from gh_only.coupang_partners_api import CoupangPartnersError

KST = timezone(timedelta(hours=9))
CANDIDATE_LIMIT = 110
MAX_A_HISTORY_CHECKS_PER_RUN = 8  # bounded price-verification priority window
MAX_PUBLISH_PER_RUN = 1
MIN_PUBLISH_GAP_SECONDS = 15 * 60
# Goldbox feeds often contain no exact keyword from optional shopping trends.
# Restrict fallback to official product categories suitable for shopping
# intent; actual search demand remains UNKNOWN without NAVER API HUB.
CURATED_CATEGORY_PRIORITY = (
    "가전디지털", "생활용품", "주방용품", "반려/애완용품",
    "가구/홈인테리어", "뷰티", "식품", "로켓프레시",
)
FRESH_SECONDS = 12 * 3600
# The day is the queue boundary, NOT a publication-count quota.
WORK_DIR = Path("api-radar-local")
BLOG_PUBLICATION_ENABLED = "API_RADAR_PUBLISH_ENABLED"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def safe_stop(reason: str) -> int:
    print("API_RADAR_PUBLISH_SAFE_STOP " + reason + " posts=0")
    return 0


def daily_slot_count(state: dict, now: datetime) -> int:
    """Count confirmed posts AND uncertain attempts against the KST-day cap.

    An ambiguous Naver result must consume a daily slot so the next scheduled
    run cannot exceed the intended number of attempts.
    """
    today = now.astimezone(KST).date().isoformat()
    posted = state.get("published", {})
    claims = state.get("api_publish_claims", {})
    if not isinstance(posted, dict) or not isinstance(claims, dict):
        raise RadarStateError("RADAR_PUBLISH_STATE_INVALID")
    successes = sum(1 for obj in posted.values()
                    if isinstance(obj, dict) and obj.get("kst_date") == today)
    pending = 0
    for obj in claims.values():
        if not isinstance(obj, dict) or not isinstance(obj.get("claimed_at"), str):
            raise RadarStateError("RADAR_CLAIM_DATE_INVALID")
        try:
            when = datetime.fromisoformat(obj["claimed_at"].replace("Z", "+00:00"))
            if when.tzinfo is None:
                raise ValueError("timezone missing")
        except (ValueError, TypeError):
            raise RadarStateError("RADAR_CLAIM_DATE_INVALID") from None
        pending += when.astimezone(KST).date().isoformat() == today
    return successes + pending


# Non-physical / travel listings have no stable physical option and should
# not be auto-published as a tangible retail deal. Every other normalized
# Goldbox category, including new categories, remains eligible.
NON_RETAIL_GOLDBOX_CATEGORIES = frozenset((
    "국내투어", "해외투어", "여행", "여행/티켓", "상품권", "기프티콘",
))


def source_is_current(state: dict, product: dict, now: datetime) -> bool:
    """Prevent posting an expired day's promotion or stale option/price."""
    pid = product.get("id")
    day = now.astimezone(KST).date().isoformat()
    inventory = state.get("goldbox_today")
    if isinstance(inventory, dict):
        if inventory.get("kst_date") != day:
            return False
        row = inventory.get("items", {}).get(pid)
        return (isinstance(row, dict)
                and row.get("source") == "goldbox"
                and row.get("price") == product.get("price")
                and row.get("checked_at") == product.get("checked_at")
                and row.get("url") == product.get("url"))
    # Backward-compatible startup: existing store predates daily Goldbox queue.
    obj = state.get("products", {}).get(pid)
    return (isinstance(obj, dict) and obj.get("last_source") == "goldbox"
            and obj.get("last_price") == product.get("price")
            and obj.get("last_checked_at_utc") == product.get("checked_at")
            and obj.get("last_product_url") == product.get("url"))


def cooldown_remaining_seconds(state: dict, now: datetime) -> int:
    """Minimum interval since last confirmed post OR uncertain submit attempt.

    The durable claim precedes clicking the editor. Counting claims prevents
    a failed/ambiguous submission from causing a rapid follow-up publication.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise RadarStateError("RADAR_COOLDOWN_NOW_INVALID")
    published = state.get("published", {})
    claims = state.get("api_publish_claims", {})
    if not isinstance(published, dict) or not isinstance(claims, dict):
        raise RadarStateError("RADAR_COOLDOWN_STATE_INVALID")
    stamps = []
    for records, field in ((published, "at"), (claims, "claimed_at")):
        for item in records.values():
            if not isinstance(item, dict):
                raise RadarStateError("RADAR_COOLDOWN_RECORD_INVALID")
            stamp = item.get(field)
            if stamp is None and field == "at":
                continue  # legacy receipts might have no timestamp
            if not isinstance(stamp, str):
                raise RadarStateError("RADAR_COOLDOWN_TIMESTAMP_MISSING")
            try:
                parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                raise RadarStateError("RADAR_COOLDOWN_TIMESTAMP_INVALID") from None
            if parsed.tzinfo is None:
                raise RadarStateError("RADAR_COOLDOWN_TIMESTAMP_NAIVE")
            stamps.append(parsed)
    if not stamps:
        return 0
    from math import ceil
    latest = max(stamps)
    return max(0, ceil(MIN_PUBLISH_GAP_SECONDS - (now - latest).total_seconds()))


def select_candidates(state: dict, now: datetime, *, trend_mode="curated") -> list[dict]:
    """Every unpublished item in today's official Goldbox feed, without daily quota."""
    posted = state.get("published", {})
    claims = state.get("api_publish_claims", {})
    if not isinstance(posted, dict) or not isinstance(claims, dict):
        raise RadarStateError("RADAR_PUBLISH_STATE_INVALID")
    if not isinstance(state.get("products", {}), dict):
        raise RadarStateError("RADAR_PRODUCTS_INVALID")
    day = now.astimezone(KST).date().isoformat()
    daily = state.get("goldbox_today")
    if isinstance(daily, dict):
        if daily.get("kst_date") != day:
            return []
        raw_items = daily.get("items", {})
        if not isinstance(raw_items, dict):
            raise RadarStateError("RADAR_GOLDBOX_ITEMS_INVALID")
        items = ((pid, {"name": obj.get("name"), "last_price": obj.get("price"),
                        "last_source": obj.get("source"), "category": obj.get("category"),
                        "last_product_url": obj.get("url"),
                        "last_image_url": obj.get("image"),
                        "last_checked_at_utc": obj.get("checked_at")})
                 for pid, obj in raw_items.items() if isinstance(obj, dict))
    else:
        items = state["products"].items()

    results = []
    for pid, obj in items:
        if pid in posted or pid in claims or not isinstance(obj, dict):
            continue
        if obj.get("last_source") != "goldbox":
            continue
        category = obj.get("category", "")
        if category in NON_RETAIL_GOLDBOX_CATEGORIES:
            continue
        raw_ts = obj.get("last_checked_at_utc")
        if not isinstance(raw_ts, str):
            continue
        try:
            stamp = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            age = (now - stamp).total_seconds()
        except (ValueError, TypeError):
            continue
        if stamp.tzinfo is None or stamp.astimezone(KST).date().isoformat() != day:
            continue
        if not 0 <= age <= FRESH_SECONDS:
            continue
        price = obj.get("last_price")
        name = obj.get("name")
        url, img = obj.get("last_product_url"), obj.get("last_image_url")
        if (type(price) is not int or not 1000 <= price <= 4000000
                or not isinstance(name, str) or not name.strip()
                or not isinstance(pid, str) or not pid.isdigit()
                or not safe_url(url) or not safe_url(img, image=True)):
            continue
        topic = matching_topic(name)
        category_fallback = topic is None
        if category_fallback and category in CURATED_CATEGORY_PRIORITY:
            topic = (category, None)  # heuristic only, no NAVER search claim
        results.append({"id": pid, "name": name, "price": price,
                        "url": url, "image": img, "topic": topic,
                        "source": "goldbox", "checked_at": raw_ts,
                        "category": category, "category_fallback": category_fallback})
    from api_radar.quality import extract_exact_identity
    # Exact item URLs first, then oldest queued items. No preference for
    # arbitrary price points or categories.
    results.sort(key=lambda p: (
        extract_exact_identity(p["url"], p["id"]) is None,
        p["checked_at"], p["id"]))
    return results[:CANDIDATE_LIMIT]

def compose_article(product: dict, history: dict, trend: dict | None,
                    image: Path, issued: str) -> dict:
    from gh_only.naver_blog_jirum import DISCLOSURE, naver_title
    from gh_only.naver_blog_format import plain_body, validate_blocks
    from gh_only.coupang_partners_api import issued_link_url
    if not (history.get("exact_product_item_verified") is True
            and (trend is None or (trend.get("verified") is True and trend.get("demand_uptrend") is True))
            and isinstance(image, Path) and image.is_file()
            and issued_link_url(issued)):
        raise QualityError("ARTICLE_GATES_NOT_VERIFIED")
    name = product["name"]
    price = product["price"]
    ref_price = history["reference_price"]
    percentage = history["discount_pct"]
    basis = history["history_window"]
    ref_label = (
        f"최근 {basis.split('_')[1]}주 관측 평균" if basis.startswith("recent_")
        else "관측 기간이 명시되지 않은 전체 평균"
    )
    # No claim of product-specific NAVER traffic; the trend is topical.
    blocks = [
        {"type": "text", "text": DISCLOSURE, "bold_prefix": "", "kind": "disclosure"},
        {"type": "image", "kind": "hero_photo"},
        {"type": "text", "text": "🛍️ 쿠팡 상품 가격 확인", "bold_prefix": "🛍️ 쿠팡 상품 가격 확인", "kind": "heading"},
        {"type": "text", "text": name, "bold_prefix": "", "kind": "product"},
        {"type": "text", "text": f"💸 로우차트 {ref_label} : 약 {ref_price:,}원",
         "bold_prefix": "💸 로우차트", "kind": "reference"},
        {"type": "text", "text": f"🔥 오늘 특가 : 약 {price:,}원 (관측 평균 대비 약 {percentage:.1f}% 저렴)",
         "bold_prefix": "🔥 오늘 특가", "kind": "price"},
        {"type": "text", "text": "📊 가격 비교는 로우차트 동일 상품·옵션 관측값 기준이며 쿠팡 공식 정가가 아닙니다.",
         "bold_prefix": "📊 가격 비교", "kind": "source_basis"},
        *([{"type": "text", "text": f"🔎 네이버쇼핑에서 '{trend['keyword']}' 관련 클릭지수의 최근 7일 평균은 "
             f"{trend['recent_seven_day_mean']:.1f}입니다. 이는 상대 지수이며 검색량이나 판매량이 아닙니다.",
             "bold_prefix": "🔎 네이버쇼핑", "kind": "search_context"}]
          if trend is not None else []),
        {"type": "text", "text": "※ 상품 가격·배송조건은 확인 시점에 따라 변할 수 있으며, "
         "할인·품절 여부는 구매 직전 상품 페이지에서 다시 확인해 주세요.",
         "bold_prefix": "", "kind": "note"},
        {"type": "text", "text": "📦 쿠팡에서 상품정보 더보기",
         "bold_prefix": "📦 쿠팡에서 상품정보 더보기",
         "kind": "affiliate_link", "link_url": issued},
    ]
    validate_blocks(blocks, issued)
    title = naver_title("[쿠팡🔥핫딜] " + name + " 가격 비교")
    return {"title": title, "body": plain_body(blocks),
            "blocks": blocks, "image": image, "link": issued, "grade": "A"}


def goldbox_title(name: str) -> str:
    """Independent B-grade title fit; never re-label as a verified hot deal."""
    from gh_only.naver_blog_jirum import NAVER_TITLE_MAX_UTF16_UNITS
    prefix = "[쿠팡🎁골드박스] "
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not name:
        raise QualityError("GOLDBOX_NAME_MISSING")
    def units(value: str) -> int:
        return len(value.encode("utf-16-le")) // 2
    if units(prefix + name) <= NAVER_TITLE_MAX_UTF16_UNITS:
        return prefix + name
    remaining = NAVER_TITLE_MAX_UTF16_UNITS - units(prefix) - units("…")
    trimmed = ""
    for char in name:
        if units(trimmed + char) > remaining:
            break
        trimmed += char
    if units(trimmed.strip()) < 8:
        raise QualityError("GOLDBOX_TITLE_TOO_LONG")
    return prefix + trimmed.rstrip() + "…"


def goldbox_comparison_blocks(history: dict | None) -> list[dict]:
    """Show historical comparison ONLY after exact-item and current-price checks."""
    if not isinstance(history, dict):
        return [{"type": "text",
                 "text": "🔎 쿠팡 공식 골드박스 API에 등록된 상품으로 확인했습니다. 과거 평균가격 대비 할인율은 검증되지 않아 표시하지 않습니다.",
                 "bold_prefix": "🔎 쿠팡 공식 골드박스", "kind": "source_basis"}]
    average, pct, window = (history.get("reference_price"),
                            history.get("discount_pct"),
                            history.get("history_window", ""))
    if (history.get("exact_product_item_verified") is not True
            or type(average) is not int or average <= 0
            or type(pct) not in (float, int) or not -70 <= pct <= 70
            or not (re.fullmatch(r"recent_\d{1,2}_weeks", window)
                    or window == "entire_tracked_history_unspecified_days")):
        return goldbox_comparison_blocks(None)
    basis = (f"최근 {window.split('_')[1]}주 관측 평균"
             if window.startswith("recent_") else "관측 기간 미상 전체 평균")
    if pct > 0:
        diff = f"관측 평균 대비 약 {pct:.1f}% 저렴"
    elif pct < 0:
        diff = f"관측 평균 대비 약 {abs(pct):.1f}% 비쌈"
    else:
        diff = "관측 평균과 거의 동일"
    return [
        {"type": "text", "text": f"💸 로우차트 {basis} : 약 {average:,}원",
         "bold_prefix": "💸 로우차트", "kind": "reference"},
        {"type": "text", "text": f"📊 동일 상품·옵션 가격 비교 : {diff}. 로우차트 관측값이며 공식 정가나 골드박스 표시 할인율은 아닙니다.",
         "bold_prefix": "📊 동일 상품·옵션 가격 비교", "kind": "source_basis"},
    ]


def compose_goldbox_article(product: dict, image: Path, issued: str,
                            history: dict | None = None) -> dict:
    """Official Goldbox listing: verified observed API price, NEVER a fake discount."""
    from gh_only.naver_blog_jirum import DISCLOSURE
    from gh_only.naver_blog_format import plain_body, validate_blocks
    from gh_only.coupang_partners_api import issued_link_url
    price = product.get("price")
    if (product.get("source") != "goldbox"
            or type(price) is not int or not 1000 <= price <= 4000000
            or not isinstance(image, Path) or not image.is_file()
            or not issued_link_url(issued)):
        raise QualityError("GOLDBOX_ARTICLE_GATES_UNVERIFIED")
    blocks = [
        {"type": "text", "text": DISCLOSURE, "bold_prefix": "", "kind": "disclosure"},
        {"type": "image", "kind": "hero_photo"},
        {"type": "text", "text": "🎁 쿠팡 공식 골드박스 특가 상품",
         "bold_prefix": "🎁 쿠팡 공식 골드박스 특가 상품", "kind": "heading"},
        {"type": "text", "text": product["name"], "bold_prefix": "", "kind": "product"},
        {"type": "text", "text": f"💰 수집 당시 쿠팡 판매가 : 약 {price:,}원",
         "bold_prefix": "💰 수집 당시 쿠팡 판매가", "kind": "price"},
        *goldbox_comparison_blocks(history),
        {"type": "text",
         "text": "※ 골드박스 할인 혜택은 와우 멤버십 조건에 따라 달라질 수 있습니다.",
         "bold_prefix": "", "kind": "membership_note"},
        {"type": "text",
         "text": "※ 판매가·재고·할인 적용 여부는 수시로 바뀔 수 있으니 구매 직전 상품 페이지에서 다시 확인해 주세요.",
         "bold_prefix": "", "kind": "note"},
        {"type": "text", "text": "📦 쿠팡에서 상품정보 더보기",
         "bold_prefix": "📦 쿠팡에서 상품정보 더보기",
         "kind": "affiliate_link", "link_url": issued},
    ]
    validate_blocks(blocks, issued)
    return {"title": goldbox_title(product["name"]),
            "body": plain_body(blocks), "blocks": blocks,
            "image": image, "link": issued, "grade": "B"}


def claim(state: dict, pid: str, source: dict, now: datetime, *, grade="A") -> dict:
    """No browser work until an immutable pre-publish claim is durable."""
    if pid in state.get("published", {}):
        raise RadarStateError("RADAR_ALREADY_PUBLISHED")
    claims = state.setdefault("api_publish_claims", {})
    if pid in claims:
        raise RadarStateError("RADAR_CLAIM_ALREADY_EXISTS_SAFE_STOP")
    if not source_is_current(state, source, now):
        raise RadarStateError("RADAR_SOURCE_CHANGED_BEFORE_PUBLISH")
    if cooldown_remaining_seconds(state, now):
        raise RadarStateError("RADAR_15_MINUTE_COOLDOWN_NOT_EXPIRED")
    if grade not in ("A", "B"):
        raise RadarStateError("RADAR_GRADE_INVALID")
    claims[pid] = {
        "grade": grade,
        "status": "MANUAL_REVIEW_ON_ANY_UNCERTAIN_FAILURE",
        "run_id": os.getenv("GITHUB_RUN_ID", "unknown"),
        "claimed_at": now.isoformat(), "source_price": source["price"],
        "category": source.get("category", ""),
    }
    return state


def checkpoint(state: dict, pid: str, url: str, now: datetime, *, grade="A") -> dict:
    if pid not in state.get("api_publish_claims", {}):
        raise RadarStateError("RADAR_CLAIM_NOT_FOUND")
    if pid in state.get("published", {}):
        raise RadarStateError("RADAR_DUPLICATE_RECEIPT")
    if grade not in ("A", "B") or state["api_publish_claims"][pid].get("grade", "A") != grade:
        raise RadarStateError("RADAR_GRADE_RECEIPT_MISMATCH")
    state["published"][pid] = {
        "grade": grade,
        "url": url, "at": now.isoformat(),
        "kst_date": now.astimezone(KST).date().isoformat(),
        "source": "api_radar",
        "category": state.get("products", {}).get(pid, {}).get("category", ""),
    }
    state["api_publish_claims"].pop(pid)
    return state


def run(*, preview=False, now=None) -> int:
    """Drain new Goldbox SKUs; A if history proves >=15%, otherwise B.

    A shared KST-day quota covers all Naver writers. Each job attempts at most one confirmed post,
    with a durable 15-minute gap since any confirmed or uncertain submit.
    Subsequent 15-minute scheduled jobs resume the daily queue.
    Unknown outcomes remain permanently claimed until manual verification.
    """
    if os.getenv(BLOG_PUBLICATION_ENABLED, "false").lower() != "true":
        return safe_stop("OWNER_PUBLISH_SWITCH_DISABLED")
    trend_mode = os.getenv("API_RADAR_TREND_MODE", "curated").lower()
    if trend_mode not in ("curated", "hub"):
        return safe_stop("INVALID_TREND_MODE")
    if trend_mode == "hub" and (
            not os.getenv("NAVER_API_HUB_KEY_ID") or not os.getenv("NAVER_API_HUB_KEY")):
        return safe_stop("NAVER_SHOPPING_INSIGHT_KEYS_NOT_CONFIGURED")
    if not os.getenv("NAVER_BLOG_STORAGE_STATE_JSON"):
        return safe_stop("NAVER_LOGIN_SESSION_NOT_CONFIGURED")
    if not os.getenv("COUPANG_PARTNERS_ACCESS_KEY") or not os.getenv("COUPANG_PARTNERS_SECRET_KEY"):
        return safe_stop("COUPANG_PARTNERS_API_KEYS_NOT_CONFIGURED")

    from gh_only import naver_daily_quota as quota
    if not preview and not quota.can_publish():
        return safe_stop("NAVER_DAILY_QUOTA_PAUSED")
    now = now or utc_now()
    # Owner's V2 switch: only objectively verified real price drops publish.
    # Goldbox is still collected as a discovery source, but its unverified
    # B-tier queue never fills the 15-minute blog slots in this mode.
    if os.getenv("API_RADAR_VERIFIED_ONLY", "false").lower() == "true":
        from growth_lab.drop_publisher import run_one
        return run_one(now=now)
    state, _ = load_state()
    remaining = cooldown_remaining_seconds(state, now)
    if remaining:
        return safe_stop("MIN_15_MINUTE_PUBLISH_GAP_REMAINING_" + str(remaining))
    candidates = select_candidates(state, now, trend_mode=trend_mode)
    if not candidates:
        return safe_stop("NO_FRESH_UNPOSTED_GOLDBOX_CANDIDATES")

    posts = 0
    checked = 0
    deeplink_failures = 0
    a_posts = 0
    b_posts = 0
    rejected = {}
    # Check a bounded candidate window before making the one allowed post.
    # Verified >=15% savings get first priority; B candidates remain FIFO.
    audits = {}
    evaluated = []
    pool = candidates[:1 if preview else MAX_A_HISTORY_CHECKS_PER_RUN]
    for index, candidate in enumerate(pool):
        checked += 1
        pid = candidate["id"]
        try:
            identity = resolve_exact_identity(candidate)
        except QualityError as exc:
            code = "EXACT_ID_" + str(exc)
            rejected[code] = rejected.get(code, 0) + 1
            audits[pid] = {"checked_at": now.isoformat(),
                           "source_checked_at": candidate["checked_at"],
                           "source_price": candidate["price"],
                           "grade": "SKIP", "reason": code}
            print("API_RADAR_COMPARISON_AUDIT product_id=" + pid
                  + " grade=SKIP reason=" + code)
            continue

        grade, reason, history, trend = "B", "LOWCHART_UNVERIFIED", None, None
        try:
            history = check_exact_history(candidate, identity)
            pct = history["discount_pct"]
            if 15 <= pct <= 70:
                grade, reason = "A", "VERIFIED_DISCOUNT_15_TO_70"
            else:
                reason = ("VERIFIED_SAVINGS_BELOW_15"
                          if pct > 0 else "VERIFIED_AT_OR_ABOVE_AVERAGE")
        except QualityError as exc:
            code = "A_HISTORY_" + str(exc)
            reason = code
            rejected[code] = rejected.get(code, 0) + 1

        if grade == "A" and trend_mode == "hub" and candidate["topic"]:
            keyword, category = candidate["topic"]
            try:
                trend = fetch_topic_trend(keyword, category, now=now)
                if not trend["demand_uptrend"]:
                    grade, reason, trend = "B", "TREND_NOT_UP", None
            except TrendError:
                grade, reason, trend = "B", "TREND_NOT_VERIFIED", None

        audits[pid] = {
            "checked_at": now.isoformat(),
            "source_checked_at": candidate["checked_at"],
            "source_price": candidate["price"], "grade": grade,
            "reason": reason,
            "reference_price": history.get("reference_price") if history else None,
            "discount_pct": history.get("discount_pct") if history else None,
        }
        print("API_RADAR_COMPARISON_AUDIT product_id=" + pid
              + " grade=" + grade + " reason=" + reason)
        evaluated.append({"index": index, "candidate": candidate,
                          "identity": identity, "history": history,
                          "trend": trend, "grade": grade,
                          "discount": history.get("discount_pct", 0) if history else 0})

    evaluated.sort(key=lambda row: (
        0 if row["grade"] == "A" else 1,
        -row["discount"] if row["grade"] == "A" else row["index"],
        row["index"]))
    if preview:
        if evaluated:
            print("API_RADAR_PUBLISH_PREVIEW_OK posts=0 grade=" + evaluated[0]["grade"]
                  + " exact_item=true history_verified="
                  + str(evaluated[0]["history"] is not None).lower())
        return 0

    for assessment in evaluated:
        if posts >= MAX_PUBLISH_PER_RUN:
            break
        candidate = assessment["candidate"]
        pid = candidate["id"]
        identity, history, trend, grade = (
            assessment["identity"], assessment["history"],
            assessment["trend"], assessment["grade"])
        try:
            path = download_verified_image(candidate["image"], WORK_DIR, pid)
            from gh_only.coupang_partners_api import create_product_deeplink
            receipt = create_product_deeplink(identity, subid="naverblog")
            article = (compose_article(candidate, history, trend, path, receipt["partners_link"])
                       if grade == "A" else
                       compose_goldbox_article(candidate, path, receipt["partners_link"], history=history))
        except (QualityError, ValueError, RuntimeError) as exc:
            if isinstance(exc, CoupangPartnersError):
                # These are internal, static error codes. Never print raw
                # API bodies, credentials, product URLs or HTTP headers.
                raw_code = str(exc)
                code = (raw_code if re.fullmatch(r"[A-Z][A-Z0-9_]{2,96}", raw_code)
                        else "COUPANG_API_UNKNOWN_SAFE_CODE")
                rejected["LINK_" + code] = rejected.get("LINK_" + code, 0) + 1
                deeplink_failures += 1
                print("API_RADAR_LINK_REJECTED code=" + code)
                # Authentication, API policy and integration-contract errors
                # cannot be fixed by retrying all queued products in one run.
                stop_codes = {
                    "COUPANG_API_PRODUCT_IDENTITY_INVALID",
                    "COUPANG_API_KEYS_MISSING",
                    "COUPANG_API_CREDENTIALS_INVALID",
                    "COUPANG_API_HTTP_401",
                    "COUPANG_API_HTTP_403",
                    "COUPANG_API_HTTP_429",
                    "COUPANG_API_NETWORK_FAILURE",
                    "COUPANG_API_RESPONSE_NOT_JSON",
                    "COUPANG_API_ISSUED_URL_INVALID",
                }
                if code in stop_codes or code.startswith("COUPANG_API_HTTP_5"):
                    print("API_RADAR_LINK_SYSTEMIC_FAILURE_ABORT code=" + code
                          + " posts_confirmed=" + str(posts))
                    return 1
            else:
                code = "PREP_" + type(exc).__name__
                rejected[code] = rejected.get(code, 0) + 1
            continue

        latest, sha = load_state()
        # Never issue an old-day or altered-price blog article.
        if not source_is_current(latest, candidate, utc_now()):
            rejected["STALE_GOLDBOX_SOURCE"] = rejected.get("STALE_GOLDBOX_SOURCE", 0) + 1
            continue
        if cooldown_remaining_seconds(latest, utc_now()):
            print("API_RADAR_PUBLISH_COOLDOWN_AFTER_RECHECK")
            break
        if pid in latest.get("published", {}) or pid in latest.get("api_publish_claims", {}):
            continue
        # Persist each assessed product's safe reason with the existing
        # durable claim. Keep the public diagnostic map bounded.
        stored_audits = latest.setdefault("comparison_audit", {})
        stored_audits.update(audits)
        if len(stored_audits) > 300:
            keys = sorted(stored_audits, key=lambda key: stored_audits[key].get("checked_at", ""),
                          reverse=True)[:300]
            latest["comparison_audit"] = {key: stored_audits[key] for key in keys}
        if not quota.can_publish():
            return safe_stop("NAVER_DAILY_QUOTA_PAUSED")
        claim(latest, pid, candidate, utc_now(), grade=grade)
        save_state(latest, sha)  # durable claim before editor interaction

        from gh_only.naver_blog_deal_publisher import submit_one
        try:
            url = submit_one(
                article, os.environ["NAVER_BLOG_STORAGE_STATE_JSON"], publish=True)
        except Exception as exc:
            print("API_RADAR_SUBMIT_UNCERTAIN_CLAIM_LOCKED error_type="
                  + type(exc).__name__ + " confirmed_in_run=" + str(posts))
            return 1  # no automatic retry on ambiguous publish outcome
        if not isinstance(url, str) or not url.startswith("https://blog.naver.com/mw5114/"):
            raise RadarStateError("RADAR_NAVER_RESULT_UNCONFIRMED_REVIEW_REQUIRED")
        final, final_sha = load_state()
        checkpoint(final, pid, url, utc_now(), grade=grade)
        save_state(final, final_sha)
        posts += 1
        a_posts += grade == "A"
        b_posts += grade == "B"
        print("API_RADAR_BLOG_PUBLISHED post_id=" + pid + " grade=" + grade
              + " posts_confirmed_in_run=" + str(posts))
    print("API_RADAR_GOLDBOX_DRAIN_RESULT published=" + str(posts)
          + " grade_a=" + str(a_posts) + " grade_b=" + str(b_posts)
          + " checked=" + str(checked) + " queued=" + str(len(candidates))
          + " rejected=" + json.dumps(rejected, sort_keys=True))
    if posts == 0 and deeplink_failures:
        print("API_RADAR_LINKS_ALL_UNISSUED safe_errors="
              + str(deeplink_failures))
        return 1  # fail visible to Actions, never claim success after 0 links
    return 0


def pending_count(now=None) -> int:
    """Lightweight preflight; no browser install, API keys or Naver login."""
    state, _ = load_state()
    current = now or utc_now()
    if cooldown_remaining_seconds(state, current):
        print("API_RADAR_PENDING_COOLDOWN")
        return 0
    if os.getenv("API_RADAR_VERIFIED_ONLY", "false").lower() == "true":
        from growth_lab.drop_publisher import pending_count as pending_v2
        return pending_v2(state, current)
    return len(select_candidates(state, current))


if __name__ == "__main__":
    try:
        if os.getenv("API_RADAR_PENDING_ONLY") == "true":
            total = pending_count()
            print("API_RADAR_PENDING_COUNT=" + str(total))
            output = os.getenv("GITHUB_OUTPUT")
            if output:
                with open(output, "a", encoding="utf-8") as handle:
                    handle.write("pending=" + str(total > 0).lower() + "\n")
            raise SystemExit(0)
        raise SystemExit(run(preview=os.getenv("API_RADAR_PREVIEW_ONLY") == "true"))
    except (RadarStateError, QualityError, TrendError) as exc:
        print("API_RADAR_PUBLISH_HARD_STOP " + str(exc) + " posts=0_or_unconfirmed")
        raise SystemExit(1) from None
