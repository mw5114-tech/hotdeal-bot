"""Naver-only pre-submit, no-retry handoff for manual Muse completion."""
from datetime import datetime, timedelta, timezone
import json
import os
import re

LOG_PREFIX = "NAVER_MUSE_DRAFT "
SKIP_REASON = "LOWCHART_MUSE_DRAFT_NO_AUTORETRY"


def enabled():
    return os.getenv("NAVER_LOWCHART_MUSE_HANDOFF_ENABLED") == "true"


def direct_draft_enabled():
    """Skip Lowchart collection and hand off a draft immediately.

    Owner decision 2027-01-02: GitHub runner IPs are Cloudflare-challenged
    by Lowchart, so main publishing cannot succeed and every Lowchart
    attempt only delays the Muse draft. Default ON while handoff mode is
    on; set NAVER_LOWCHART_SKIP_DIRECT_DRAFT_ENABLED=false in the main
    workflow env to restore the Lowchart collection / main publish path
    once Lowchart access recovers.
    """
    return enabled() and os.getenv(
        "NAVER_LOWCHART_SKIP_DIRECT_DRAFT_ENABLED", "true") == "true"


class LowchartHandoff(RuntimeError):
    """No Naver editor or submit has been attempted for this source."""
    def __init__(self, source_id, identity, reason, title=None):
        self.source_id = source_id
        self.identity = identity if isinstance(identity, dict) else {}
        self.reason = reason
        self.title = title
        super().__init__(reason)


def failure_reason(result, *, stage="photo"):
    code = result.get("http_status")
    if type(code) is int and code != 200:
        return "LOWCHART_HTTP_" + str(code)
    if stage == "photo":
        status = result.get("status")
        # An explicit unlisted 200 is also a manual handoff, not an
        # authorization to fetch fallback media or automatically publish.
        if status == "LOWCHART_CONFIRMED_UNLISTED_200":
            return "LOWCHART_CONFIRMED_UNLISTED_200"
        if status != "LOWCHART_EXACT_ITEM_IMAGE":
            return "LOWCHART_PHOTO_PAGE_UNAVAILABLE"
    if stage == "history" and result.get("reason") in (
        "HTTP_ERROR", "NETWORK_ERROR", "UNEXPECTED_RESPONSE", "HISTORY_QUERY_ERROR",
    ):
        return "LOWCHART_HISTORY_UNAVAILABLE"
    return None


def build_receipt(row, exc):
    """Use only observed source price, not an invented reference or link."""
    from gh_only.daangn_draft import normalized_title
    from gh_only.lowchart_deferred import exact_identity
    from gh_only.coupang_partners_api import create_product_deeplink, issued_link_url
    from gh_only.naver_blog_jirum import DISCLOSURE, naver_title, source_fresh
    from gh_only.lowchart_price_reference import build_url
    sid = row["id"]
    identity = {}
    try:
        identity = exact_identity(exc.identity)
    except (ValueError, TypeError):
        pass
    # The Telegram title is only a source claim until manually checked.
    # For deal1 use the selected storefront name when available.
    raw_lines = (row.get("source_text") or "").splitlines()
    # @jirum sources include '[FM코리아/쿠팡와우] ☆특가 3,450원'
    # as the first line. It is a channel/price header, not a product name.
    product_lines = []
    for raw in raw_lines:
        line = raw.strip()
        if re.match(r"^\s*\[[^\]]+\].*(?:특가|핫딜|할인)", line):
            continue
        if re.match(r"^[📌📦📋]|^https?://|^※", line):
            break
        product_lines.append(line)
    product = (exc.title or exc.identity.get("link_product_title")
               or normalized_title("\n".join(product_lines)))
    product = re.sub(r"\s+", " ", product).strip()[:120] if isinstance(product, str) else ""
    if not product or re.search(r"https?://|www\.", product, re.I):
        product = ""
    sale = row.get("sale_price_krw")
    price = sale if type(sale) is int and 0 < sale <= 100_000_000 else None
    link = None
    link_status = "EXACT_ITEM_ID_REQUIRED"
    if not source_fresh(row):
        link_status = "SOURCE_EXPIRED"
    elif identity:
        try:
            official = create_product_deeplink(identity)
            candidate = official.get("partners_link")
            if (not issued_link_url(candidate)
                    or official.get("product_id") != identity["product_id"]
                    or official.get("item_id") != identity["item_id"]
                    or official.get("vendor_item_id") != identity.get("vendor_item_id")
                    or official.get("subid_requested") is not None):
                raise ValueError("OFFICIAL_LINK_IDENTITY_MISMATCH")
            link = candidate
            link_status = "OFFICIAL_COUPANG_PARTNERS_API"
        except Exception as exc_api:
            # Do not retry, print secrets/errors, or use the source's affiliate link.
            link_status = "OFFICIAL_LINK_UNAVAILABLE"
            print("NAVER_MUSE_OFFICIAL_LINK_FAILED source_id=" + str(sid)
                  + " error_type=" + type(exc_api).__name__)
    try:
        expires = (datetime.fromisoformat(row["posted_at_utc"].replace("Z", "+00:00"))
                   + timedelta(hours=1)).isoformat()
    except (ValueError, TypeError, KeyError, AttributeError):
        expires = None
    ready = bool(link and product and price and source_fresh(row))
    title = naver_title("[쿠팡🔥핫딜] " + (product or "상품명 확인 필요"))
    shown = product or "[정확한 상품명 확인 필요]"
    body = "\n\n".join([
        DISCLOSURE,
        "[상품 사진 삽입]",
        f"▲ {shown} 상품 사진",
        "🛍️ 실시간 쿠팡 핫딜",
        shown,
        f"{shown} 쿠팡 핫딜 특가 정보입니다. 오늘 특가 가격과 상품 옵션을 확인해 보세요.",
        "💸 평소 판매가 : 확인되지 않음",
        "🔥 오늘 특가 : " + (f"약 {price:,}원 (원본 게시 시점)" if price else "확인 필요"),
        "※ 실시간 핫딜 특성상 준비된 재고가 소진되면 가격이 원래대로 인상되거나 품절될 수 있습니다. 구매 전 가격과 옵션을 확인해 주세요.",
        "[가격 그래프 삽입]",
        f"▲ {shown} 쿠팡 가격 변동 그래프",
        f"{shown} 구매 전 쿠팡 상세페이지에서 최종 가격과 옵션, 배송 조건을 확인해 주세요.",
        "📦 쿠팡에서 상품정보 더보기\n" + (link or "[공식 파트너스 링크 확인 필요]"),
    ])
    return {
        "schema": "naver-muse-handoff-v1",
        "status": "MUSE_DRAFT_READY_NO_POST" if ready else "MUSE_DRAFT_INCOMPLETE_NO_POST",
        "source_id": sid, "source_post_url": row.get("source_post_url"),
        "posted_at_utc": row.get("posted_at_utc"), "fresh_until_utc": expires,
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "run_id": os.getenv("GITHUB_RUN_ID", ""),
        "reason": exc.reason, "publish_attempted": False, "automatic_retry": False,
        "product_id": identity.get("product_id"), "item_id": identity.get("item_id"),
        "vendor_item_id": identity.get("vendor_item_id"),
        "product_name": product or None,
        "product_name_source": ("verified_lowchart_title" if exc.title else
            "source_link_selected_title" if exc.identity.get("link_product_title") else "telegram_source_unverified"),
        "lowchart_item_url": build_url(identity["product_id"], identity["item_id"]) if identity else None,
        "source_identity_hint": {key: value for key in ("product_id", "item_id", "vendor_item_id")
            if isinstance((value := exc.identity.get(key)), str) and re.fullmatch(r"\d{1,18}", value)},
        "source_sale_price_krw": price,
        "reference_price_krw": None, "discount_pct": None,
        "affiliate_link": link, "affiliate_link_status": link_status,
        "title": title, "body": body,
        "media_to_add": ["product_photo", "price_graph"], "manual_completion_required": True,
        "manual_requirements": ["정확한 상품명·옵션·현재 판매가 확인", "사진 및 실제 가격 그래프 추가", "평균가·할인율은 확인된 자료만 사용", "6시간 동일 상품 중복 및 발행 여부 확인"],
    }


def emit(receipt, folder):
    # The Actions transcript is the primary downstream handoff. Persist the
    # same record as an artifact even if Muse does not parse JSON logs.
    print(LOG_PREFIX + json.dumps(receipt, ensure_ascii=False), flush=True)
    # GitHub masks some JSON delimiters in Actions logs. Also emit
    # plain, line-delimited public fields so Muse need not parse masked JSON.
    # The exact unmodified Markdown-style title/body remain in the artifact.
    print("NAVER_MUSE_TEXT_BEGIN source_id=" + str(receipt["source_id"]))
    for key in ("status", "reason", "product_id", "item_id", "vendor_item_id",
                "source_post_url", "posted_at_utc", "fresh_until_utc",
                "source_sale_price_krw", "affiliate_link_status", "affiliate_link"):
        print("NAVER_MUSE_" + key.upper() + " " + str(receipt[key] if receipt[key] is not None else "UNAVAILABLE"))
    print("NAVER_MUSE_TITLE_FORMAT 상품명 쿠팡 핫딜")
    print("NAVER_MUSE_TITLE_PRODUCT " + str(receipt.get("product_name") or receipt["title"]))
    print("NAVER_MUSE_BODY_BEGIN")
    print(receipt["body"].replace("[상품 사진 삽입]", "(상품 사진 삽입)")
                       .replace("[가격 그래프 삽입]", "(가격 그래프 삽입)")
                       .replace("[정확한 상품명 확인 필요]", "(정확한 상품명 확인 필요)")
                       .replace("[공식 파트너스 링크 확인 필요]", "(공식 파트너스 링크 확인 필요)"))
    print("NAVER_MUSE_BODY_END")
    print("NAVER_MUSE_TEXT_END source_id=" + str(receipt["source_id"]), flush=True)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "muse_handoff.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (folder / "muse_handoff.txt").write_text(
        receipt["title"] + "\n\n" + receipt["body"] + "\n", encoding="utf-8")
