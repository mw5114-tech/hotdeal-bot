"""Readable, truthful Naver SmartEditor hotdeal copy.

Price labels preserve each reference's provenance. Fallcent high, midpoint,
current and low are never described as official list/normal prices.
Blocks are structured so SmartEditor can apply native bold and spacing.
"""
from __future__ import annotations

import re
from pathlib import Path
from gh_only.coupang_partners_api import issued_link_url
from gh_only.naver_blog_jirum import DISCLOSURE

SOURCES = {
    "lowchart_public_history": ("로우차트 관측 평균", "로우차트 평균 대비"),
    "lowchart_observed_high": ("로우차트 관측 최고가", "로우차트 최고가 대비"),
    "lowchart_observed_current": ("로우차트 관측 현재가", "로우차트 현재가 대비"),
    "lowchart_observed_low": ("로우차트 관측 최저가", "로우차트 최저가 대비"),
    "fallcent_observed_average": ("폴센트 관측 평균", "폴센트 평균 대비"),
    "fallcent_observed_high": ("폴센트 관측 최고가", "폴센트 최고가 대비"),
    "fallcent_high_low_midpoint": (
        "폴센트 최고·최저 중간값", "폴센트 최고·최저 중간값 대비"
    ),
    "fallcent_observed_current": ("폴센트 관측 현재가", "폴센트 관측 현재가 대비"),
    "fallcent_observed_low": ("폴센트 관측 최저가", "폴센트 관측 최저가 대비"),
    "fallcent_similar_search_current": ("폴센트 유사 상품 현재가", ""),
}


def price_line(value: int | None) -> str:
    return f"약 {value:,}원" if type(value) is int and value > 0 else "확인되지 않음"


# SEO photo/chart captions stay in the body text for search, but render
# muted and centered like a Tistory photo caption (kim 2027-01-02):
# smallest SmartEditor size, mid gray.
CAPTION_FONT_SIZE = 11
CAPTION_COLOR = "#999999"
CAPTION_KINDS = {"photo_caption", "chart_caption"}


def _block(text: str, *, label: str = "", kind: str = "text") -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise ValueError("NAVER_FORMAT_EMPTY_OR_LONG_BLOCK")
    if label and not text.startswith(label):
        raise ValueError("NAVER_FORMAT_LABEL_MISMATCH")
    block = {"type": "text", "text": text, "bold_prefix": label, "kind": kind}
    if kind in CAPTION_KINDS:
        block["font_size"] = CAPTION_FONT_SIZE
        block["color"] = CAPTION_COLOR
        block["align"] = "center"
    return block


def build_blocks(draft: dict, verified: dict, source: dict,
                 *, manual_test_replay: bool = False) -> list[dict]:
    caption = draft.get("caption") or {}
    sale = caption.get("sale_price_krw")
    comparison = caption.get("comparison_reference_price_krw")
    basis = caption.get("comparison_reference_source")
    discount = caption.get("approx_discount_vs_reference_pct")
    if type(sale) is not int or sale <= 0:
        raise ValueError("NAVER_FORMAT_SOURCE_PRICE_UNVERIFIED")
    link = verified.get("candidate_url")
    if not issued_link_url(link):
        raise ValueError("NAVER_FORMAT_OFFICIAL_AFFILIATE_LINK_INVALID")
    telegram = source.get("source_post_url", "")
    if not isinstance(telegram, str) or not re.fullmatch(
        r"https://t\.me/jirum/[0-9]+", telegram
    ):
        raise ValueError("NAVER_FORMAT_SOURCE_MISSING")
    if not isinstance(verified.get("image"), Path):
        raise ValueError("NAVER_FORMAT_PRODUCT_IMAGE_REQUIRED")

    product = caption.get("product_name")
    if not isinstance(product, str) or not product.strip():
        raise ValueError("NAVER_FORMAT_PRODUCT_NAME_MISSING")
    product = product.strip()[:120]
    label, pct_basis = SOURCES.get(basis, ("확인되지 않음", ""))
    if comparison is not None and (
        type(comparison) is not int or comparison <= 0
    ):
        raise ValueError("NAVER_FORMAT_COMPARISON_INVALID")

    # SEO copy (kim 2027-01-02): photo caption and an intro sentence repeat
    # the product name with 쿠팡 핫딜/특가 search terms near the top, where
    # Naver weighs them most, without inventing any price claim.
    if basis == "fallcent_similar_search_current":
        intro = (f"{product} 쿠팡 핫딜 특가 정보입니다. "
                 "유사 상품 표시가와 비교한 가격 차이를 아래에서 확인해 보세요.")
    elif (type(discount) is int and 1 <= discount <= 95
          and comparison is not None and pct_basis):
        intro = (f"{product} 쿠팡 핫딜 특가 정보입니다. "
                 f"비교 기준가와 오늘 특가를 비교하면 약 {discount}% 할인된 가격입니다.")
    elif comparison is not None:
        intro = (f"{product} 쿠팡 핫딜 특가 정보입니다. "
                 "비교 기준가와 오늘 특가를 함께 비교해 보세요.")
    else:
        intro = (f"{product} 쿠팡 핫딜 특가 정보입니다. "
                 "오늘 특가 가격과 상품 옵션을 확인해 보세요.")
    blocks = [
        _block(DISCLOSURE, kind="disclosure"),
        {"type": "image", "kind": "hero_photo"},
        _block(f"▲ {product} 상품 사진", kind="photo_caption"),
        _block("🛍️ 실시간 쿠팡 핫딜", label="🛍️ 실시간 쿠팡 핫딜", kind="heading"),
        _block(product, kind="product"),
        _block(intro, kind="seo_intro"),
    ]

    # Do not represent Fallcent HIGH or Naver search as a usual price.
    if comparison is not None and basis == "lowchart_public_history":
        blocks.append(_block(
            f"💸 쿠팡 평소 판매가(로우차트 관측 평균) : {price_line(comparison)}",
            label="💸 쿠팡 평소 판매가", kind="reference"
        ))
    elif comparison is not None and basis in (
        "lowchart_observed_high", "lowchart_observed_current",
        "lowchart_observed_low",
    ):
        label = SOURCES[basis][0]
        blocks.append(_block(
            f"💸 {label} : {price_line(comparison)}",
            label=f"💸 {label}", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_observed_average":
        blocks.append(_block(
            f"💸 쿠팡 평소 판매가(폴센트 관측 평균) : {price_line(comparison)}",
            label="💸 쿠팡 평소 판매가", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_observed_high":
        blocks.append(_block(
            f"💸 폴센트 관측 최고가 : {price_line(comparison)}",
            label="💸 폴센트 관측 최고가", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_high_low_midpoint":
        blocks.append(_block(
            f"💸 폴센트 최고·최저 중간값 : {price_line(comparison)}",
            label="💸 폴센트 최고·최저 중간값", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_observed_current":
        blocks.append(_block(
            f"💸 폴센트 관측 현재가 : {price_line(comparison)}",
            label="💸 폴센트 관측 현재가", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_observed_low":
        blocks.append(_block(
            f"💸 폴센트 관측 최저가 : {price_line(comparison)}",
            label="💸 폴센트 관측 최저가", kind="reference"
        ))
    elif comparison is not None and basis == "fallcent_similar_search_current":
        blocks.append(_block(
            f"💸 폴센트 유사 상품 현재가(참고) : {price_line(comparison)}",
            label="💸 폴센트 유사 상품 현재가", kind="reference"
        ))
    elif comparison is not None and basis == "naver_general_search_first_shopping_card":
        # Old drafts may contain this source; never publish one after owner
        # explicitly restricted comparisons to Lowchart then Fallcent only.
        raise ValueError("NAVER_PRICE_REFERENCE_DISABLED")
    elif draft.get("telegram_404_sale_only") is not True:
        blocks.append(_block(
            "💸 평소 판매가 : 확인되지 않음", label="💸 평소 판매가",
            kind="reference"
        ))

    # Put the reference price first, then the deal price with its honest
    # reference-relative discount. Never invent a percent when history or
    # comparison price is missing. The inventory notice follows immediately.
    # Any reference-source caveat remains below the sale and notice.
    if basis == "fallcent_similar_search_current":
        from gh_only.default_deal_format import create_default_preview
        expected = create_default_preview(
            sale, product, comparison,
            draft.get("source_message_id"),
            reference_source="fallcent_similar_search_current",
        )
        if (caption.get("comparison_is_similar_product_only") is not True
                or caption.get("approx_discount_vs_reference_pct") !=
                   expected["approx_discount_vs_reference_pct"]
                or caption.get("reference_discount_under_one_pct") !=
                   expected["reference_discount_under_one_pct"]
                or caption.get("similar_reference_price_gap_pct") !=
                   expected["similar_reference_price_gap_pct"]):
            raise ValueError("NAVER_SIMILAR_PRICE_RELATIVE_GAP_MISMATCH")
    has_discount = (
        type(discount) is int and 1 <= discount <= 95
        and comparison is not None and bool(pct_basis)
    )
    sale_line = f"🔥 오늘 특가 : {price_line(sale)}"
    if basis == "fallcent_similar_search_current" and type(discount) is int:
        sale_line += f" [유사 상품가 대비 약 {discount}% 저렴]"
    elif (basis == "fallcent_similar_search_current"
          and caption.get("reference_discount_under_one_pct") is True):
        sale_line += " [유사 상품가 대비 1% 미만 저렴]"
    elif has_discount:
        sale_line += f" [약 {discount}% 할인]"
    elif draft.get("caption", {}).get("reference_discount_under_one_pct") is True:
        sale_line += " [비교 기준 대비 1% 미만 저렴]"
    blocks.append(_block(sale_line, label="🔥 오늘 특가", kind="price"))
    from gh_only.default_deal_format import deal1_price_difference_notice
    difference_notice = deal1_price_difference_notice(draft.get("product_identity") or {}, sale)
    if difference_notice:
        blocks.append(_block(difference_notice, kind="store_price_difference_notice"))
    blocks.append(_block(
        "※ 실시간 핫딜 특성상 준비된 재고가 소진되면 가격이 원래대로 인상되거나 품절될 수 있습니다.",
        kind="note"
    ))
    if basis == "fallcent_similar_search_current" and comparison is not None:
        blocks.append(_block(
            "※ 폴센트 상품명 검색 결과입니다. 소개한 상품과 "
            "용량·수량·옵션 및 실제 구매가가 다를 수 있습니다.",
            kind="similar_price_notice"
        ))

    if comparison is not None and basis in SOURCES:
        blocks.append(_block(
            f"📊 가격 비교 기준 : {label} · 쿠팡 공식 정가 아님",
            label="📊 가격 비교 기준", kind="source_basis"
        ))
    from gh_only.lowchart_sku_cache import observation_notice
    cache_notice = observation_notice(draft)
    if cache_notice:
        # Keep source_basis immediately before native chart insertion.
        blocks.append(_block(cache_notice, kind="cache_observation_notice"))
    if manual_test_replay:
        blocks.append(_block(
            "※ 자동화 서식 테스트 게시글입니다. 소개된 가격은 현재 판매가가 아닐 수 있습니다.",
            kind="test_notice"
        ))
    if draft.get("telegram_404_sale_only") is True:
        from gh_only.telegram_source_photo import eligible_404_draft
        if not eligible_404_draft(draft):
            raise ValueError("NAVER_TELEGRAM_404_DRAFT_INVALID")
        blocks.append(_block(
            "※ 사진은 원본 핫딜 게시물 첨부 이미지입니다. 실제 구매 가격과 옵션은 상세페이지에서 확인해 주세요.",
            kind="image_notice"
        ))
    if draft.get("image_source") in (
        "fallcent_search_representative", "naver_web_first_image", "naver_api_matched_image"
    ):
        blocks.append(_block(
            "※ 사진은 검색 결과의 대표 이미지이며 실제 상품·옵션과 다를 수 있습니다.",
            kind="image_notice"
        ))

    # Show one short, readable clickable label; never put the 100+ character
    # AFFSDP URL into public visible text. Store the full verified URL only as
    # structured metadata for Naver's native hyperlink editor.
    blocks.append(_block(
        f"{product} 구매 전 쿠팡 상세페이지에서 최종 가격과 옵션, "
        "배송 조건을 확인해 주세요.", kind="seo_closing"))
    blocks.append({
        **_block("📦 쿠팡에서 상품정보 더보기",
                 label="📦 쿠팡에서 상품정보 더보기", kind="affiliate_link"),
        "link_url": link,
    })

    return blocks


def validate_price_presentation(blocks: list[dict], draft: dict) -> None:
    """Stop before external submit if a VERIFIED source price was dropped.

    No automatic promotion from arbitrary text: evidence is validated in the
    enrichment and Daangn draft layers. This only ensures it survives layout.
    """
    caption = draft.get("caption") or {}
    price = caption.get("comparison_reference_price_krw")
    basis = caption.get("comparison_reference_source")
    discount = caption.get("approx_discount_vs_reference_pct")
    under_one = caption.get("reference_discount_under_one_pct") is True
    if price is None:
        if basis is not None or under_one:
            raise ValueError("NAVER_PRICE_REFERENCE_INCONSISTENT")
        return
    if type(price) is not int or price <= 0 or basis not in SOURCES:
        raise ValueError("NAVER_PRICE_REFERENCE_INVALID")
    if basis == "fallcent_similar_search_current" and (
        not any(x.get("kind") == "similar_price_notice" for x in blocks)
        or not any(
            "용량·수량·옵션 및 실제 구매가가 다를 수 있습니다."
            in x.get("text", "") for x in blocks
            if x.get("kind") == "similar_price_notice"
        )
    ):
        raise ValueError("NAVER_SIMILAR_PRODUCT_PRICE_DISCLOSURE_REQUIRED")
    labels = [x.get("text", "") for x in blocks if x.get("kind") == "reference"]
    if (len(labels) != 1 or SOURCES[basis][0] not in labels[0]
            or f"{price:,}원" not in labels[0]):
        raise ValueError("NAVER_VERIFIED_PRICE_MISSING_FROM_POST")
    sale_lines = [x.get("text", "") for x in blocks if x.get("kind") == "price"]
    if len(sale_lines) != 1:
        raise ValueError("NAVER_SALE_PRICE_BLOCK_MISSING")
    if basis == "fallcent_similar_search_current":
        from gh_only.default_deal_format import create_default_preview
        expected = create_default_preview(
            caption.get("sale_price_krw"), caption.get("product_name"),
            price, draft.get("source_message_id"),
            reference_source="fallcent_similar_search_current",
        )
        if (discount != expected["approx_discount_vs_reference_pct"]
                or under_one != expected["reference_discount_under_one_pct"]
                or caption.get("similar_reference_price_gap_pct") !=
                   expected["similar_reference_price_gap_pct"]
                or caption.get("comparison_is_similar_product_only") is not True):
            raise ValueError("NAVER_SIMILAR_PRICE_PERCENT_PROOF_MISMATCH")
        phrase = (
            f"[유사 상품가 대비 약 {discount}% 저렴]"
            if type(discount) is int else
            "[유사 상품가 대비 1% 미만 저렴]" if under_one else ""
        )
        if (phrase and phrase not in sale_lines[0]
                or "[약 " in sale_lines[0] and "% 할인]" in sale_lines[0]):
            raise ValueError("NAVER_SIMILAR_PRICE_GAP_MISSING_OR_MISLABELED")
    elif type(discount) is int and 1 <= discount <= 95:
        if f"[약 {discount}% 할인]" not in sale_lines[0]:
            raise ValueError("NAVER_DISCOUNT_MISSING_FROM_POST")
    elif under_one and "1% 미만 저렴" not in sale_lines[0]:
        raise ValueError("NAVER_SUB_ONE_PERCENT_MISSING_FROM_POST")


def add_price_chart_block(blocks: list[dict]) -> bool:
    """Place the optional captured chart immediately below price-source label.

    The chart carries no affiliate URL and does not modify existing pricing,
    copy, photo placement or the final native Naver CTA.
    """
    if any(x.get("kind") == "price_chart" for x in blocks):
        return False
    for index, block in enumerate(blocks):
        if block.get("kind") == "source_basis":
            blocks.insert(index + 1, {"type": "image", "kind": "price_chart"})
            product = next((b["text"] for b in blocks
                            if b.get("kind") == "product"), "")
            if product:
                blocks.insert(index + 2, _block(
                    f"▲ {product} 쿠팡 가격 변동 그래프",
                    kind="chart_caption"))
            return True
    return False


def plain_body(blocks: list[dict]) -> str:
    return "\n\n".join(
        block["text"] for block in blocks if block.get("type") == "text"
    )


def validate_blocks(blocks: list[dict], expected_url: str) -> None:
    if not isinstance(blocks, list) or len(blocks) < 8:
        raise ValueError("NAVER_FORMAT_BLOCKS_MISSING")
    if blocks[0].get("text") != DISCLOSURE or blocks[1].get("type") != "image":
        raise ValueError("NAVER_FORMAT_DISCLOSURE_IMAGE_ORDER")
    image_blocks = [(i, x) for i, x in enumerate(blocks)
                    if x.get("type") == "image"]
    if (len(image_blocks) not in (1, 2)
            or image_blocks[0][1].get("kind") != "hero_photo"):
        raise ValueError("NAVER_FORMAT_IMAGE_COUNT")
    if len(image_blocks) == 2:
        chart_index, chart = image_blocks[1]
        if (chart.get("kind") != "price_chart" or chart_index < 3
                or blocks[chart_index - 1].get("kind") != "source_basis"
                or chart_index >= len(blocks) - 1):
            raise ValueError("NAVER_FORMAT_PRICE_CHART_ORDER")
    link_blocks = [x for x in blocks if x.get("kind") == "affiliate_link"]
    if len(link_blocks) != 1 or blocks[-1] is not link_blocks[0]:
        raise ValueError("NAVER_FORMAT_LINK_COUNT_OR_POSITION")
    if (link_blocks[0].get("link_url") != expected_url
            or link_blocks[0].get("text") != "📦 쿠팡에서 상품정보 더보기"):
        raise ValueError("NAVER_FORMAT_LINK_TARGET_OR_LABEL")
    body = plain_body(blocks)
    if (expected_url in body or "https://link.coupang.com/" in body
            or body.count(link_blocks[0]["text"]) != 1 or len(body) > 9000):
        raise ValueError("NAVER_FORMAT_DUPLICATED_VISIBLE_URL")
    for block in blocks:
        if block.get("type") == "text":
            _block(block["text"], label=block.get("bold_prefix", ""))
