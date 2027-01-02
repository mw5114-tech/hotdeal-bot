"""Offline tests for truthful price labels, spacing and picture order."""
import unittest
from pathlib import Path
from gh_only.naver_blog_format import (
    build_blocks, plain_body, validate_blocks, validate_price_presentation,
)
from gh_only.naver_blog_jirum import DISCLOSURE

URL = "https://link.coupang.com/a/AbcDEf1234"

def row(source="lowchart_public_history", reference=19900, discount=25):
    draft = {
        "caption": {
            "product_name": "샘플 상품 10개",
            "sale_price_krw": 14530,
            "comparison_reference_price_krw": reference,
            "comparison_reference_source": source,
            "approx_discount_vs_reference_pct": discount,
        },
        "image_source": "lowchart_exact_item_public_page",
    }
    verified = {"candidate_url": URL, "image": Path("jirum_123_lowchart_photo.png"),
                "official_link_receipt": {
                    "issued_by": "COUPANG_PARTNERS_API", "partners_link": URL,
                    "subid_requested": "naverblog", "status": "LINK_READY"}}
    source_row = {"source_post_url": "https://t.me/jirum/123"}
    return draft, verified, source_row

class FormattingTests(unittest.TestCase):
    def format(self, *a, **kw):
        blocks = build_blocks(*row(*a, **kw))
        validate_blocks(blocks, URL)
        return blocks, plain_body(blocks)

    def test_verified_price_and_discount_must_survive_smarteditor_layout(self):
        draft, verified, source = row(
            "lowchart_public_history", reference=8857, discount=25
        )
        draft["caption"]["sale_price_krw"] = 6470
        blocks = build_blocks(draft, verified, source)
        validate_price_presentation(blocks, draft)
        broken = [dict(x) for x in blocks]
        for block in broken:
            if block.get("kind") == "reference":
                block["text"] = "💸 평소 판매가 : 확인되지 않음"
        with self.assertRaisesRegex(ValueError,
                                    "NAVER_VERIFIED_PRICE_MISSING_FROM_POST"):
            validate_price_presentation(broken, draft)
        no_pct = [dict(x) for x in blocks]
        for block in no_pct:
            if block.get("kind") == "price":
                block["text"] = "🔥 오늘 특가 : 약 6,470원"
        with self.assertRaisesRegex(ValueError,
                                    "NAVER_DISCOUNT_MISSING_FROM_POST"):
            validate_price_presentation(no_pct, draft)

    def test_first_disclosure_second_hero_image(self):
        blocks, body = self.format()
        self.assertEqual(blocks[0]["text"], DISCLOSURE)
        self.assertEqual(blocks[1]["kind"], "hero_photo")
        self.assertEqual(body.count(URL), 0)
        self.assertNotIn("https://link.coupang.com/", body)
        self.assertEqual(body.count("📦 쿠팡에서 상품정보 더보기"), 1)
        self.assertEqual(blocks[-1]["link_url"], URL)
        self.assertTrue(body.startswith(DISCLOSURE + "\n\n"))
        self.assertGreaterEqual(body.count("\n\n"), 7)

    def test_lowchart_average_clearly_labeled(self):
        blocks, body = self.format()
        self.assertIn("쿠팡 평소 판매가(로우차트 관측 평균)", body)
        self.assertIn("14,530원", body)
        self.assertIn("19,900원", body)
        self.assertIn("[약 25% 할인]", body)
        self.assertTrue(any(x.get("bold_prefix") == "🔥 오늘 특가" for x in blocks))

    def test_user_requested_real_time_order_and_adjacent_notice(self):
        blocks, body = self.format()
        items = [x for x in blocks if x.get("type") == "text"]
        kinds = [x.get("kind") for x in items]
        self.assertIn("🛍️ 실시간 쿠팡 핫딜", body)
        self.assertNotIn("🛍️ 오늘의 쿠팡 핫딜", body)
        ref = kinds.index("reference")
        self.assertEqual(kinds[ref + 1], "price")
        self.assertEqual(kinds[ref + 2], "note")
        self.assertEqual(items[ref + 1]["text"],
                         "🔥 오늘 특가 : 약 14,530원 [약 25% 할인]")
        self.assertEqual(items[ref + 2]["text"],
                         "※ 실시간 핫딜 특성상 준비된 재고가 소진되면 가격이 원래대로 인상되거나 품절될 수 있습니다.")
        self.assertEqual(kinds.count("note"), 1)
        self.assertEqual(kinds.count("discount"), 0)

    def test_deal1_legacy_source_notice_removed_with_or_without_price_difference(self):
        draft, verified, source = row()
        draft["caption"]["source_price_notice"] = (
            "※ 뽐질 표기 특가 기준이며 실제 구매가·쿠폰 조건은 상세페이지에서 확인해 주세요.")
        for store_price in (14530, None, 20100):
            with self.subTest(store_price=store_price):
                draft["product_identity"] = {"url_kind": "deal1_product",
                    "status": "EXACT_ITEM_IDENTIFIED", "store_price_krw": store_price}
                blocks = build_blocks(draft, verified, source)
                body = plain_body(blocks)
                self.assertNotIn("뽐질", body)
                self.assertIn("14,530원", body)
                self.assertIn(DISCLOSURE, body)
                self.assertEqual("링크 조회 당시 쿠팡 표시가 20,100원" in body,
                                 store_price == 20100)
                validate_price_presentation(blocks, draft)

    def test_missing_comparison_never_invents_discount_badge(self):
        blocks, _ = self.format(None, reference=None, discount=65)
        sale = next(x["text"] for x in blocks if x.get("kind") == "price")
        self.assertNotIn("%", sale)
        self.assertIn("평소 판매가 : 확인되지 않음", plain_body(blocks))

    def test_fallcent_observed_average_shows_usual_price_and_sale_discount(self):
        _, body = self.format("fallcent_observed_average")
        self.assertIn(
            "💸 쿠팡 평소 판매가(폴센트 관측 평균) : 약 19,900원", body
        )
        self.assertIn("🔥 오늘 특가 : 약 14,530원 [약 25% 할인]", body)
        self.assertIn("가격 비교 기준 : 폴센트 관측 평균", body)
        self.assertNotIn("폴센트 관측 현재가", body)

    def test_fallcent_max_not_mislabeled_typical(self):
        _, body = self.format("fallcent_observed_high")
        self.assertIn("폴센트 관측 최고가", body)
        self.assertNotIn("쿠팡 평소 판매가", body)
        self.assertIn("가격 비교 기준 : 폴센트 관측 최고가", body)
        self.assertIn("[약 25% 할인]", body)

    def test_lowchart_visible_high_not_mislabeled_as_average(self):
        _, body = self.format("lowchart_observed_high")
        self.assertIn("로우차트 관측 최고가 : 약 19,900원", body)
        self.assertNotIn("쿠팡 평소 판매가", body)
        self.assertIn("가격 비교 기준 : 로우차트 관측 최고가", body)
        self.assertIn("[약 25% 할인]", body)

    def test_fallcent_midpoint_is_explicitly_not_typical_price(self):
        _, body = self.format("fallcent_high_low_midpoint")
        self.assertIn("폴센트 최고·최저 중간값 : 약 19,900원", body)
        self.assertIn("가격 비교 기준 : 폴센트 최고·최저 중간값", body)
        self.assertNotIn("쿠팡 평소 판매가", body)

    def test_fallcent_current_and_low_references_are_accurately_labeled(self):
        for source, label in (
            ("fallcent_observed_current", "폴센트 관측 현재가"),
            ("fallcent_observed_low", "폴센트 관측 최저가"),
        ):
            with self.subTest(source=source):
                _, body = self.format(source)
                self.assertIn(f"{label} : 약 19,900원", body)
                self.assertIn(f"가격 비교 기준 : {label}", body)
                self.assertNotIn("쿠팡 평소 판매가", body)

    def test_naver_search_reference_is_rejected_even_in_legacy_draft(self):
        with self.assertRaisesRegex(ValueError, "NAVER_PRICE_REFERENCE_DISABLED"):
            self.format("naver_general_search_first_shopping_card")

    def test_unknown_reference_has_no_fabricated_percent(self):
        _, body = self.format(None, reference=None, discount=None)
        self.assertIn("평소 판매가 : 확인되지 않음", body)
        self.assertNotIn("약 25%", body)

    def test_user_requested_disclaimer_replaces_old_note_and_source(self):
        blocks, body = self.format()
        self.assertIn("※ 실시간 핫딜 특성상 준비된 재고가 소진되면 가격이 원래대로 인상되거나 품절될 수 있습니다.", body)
        self.assertNotIn("핫딜 정보는 텔레그램 게시 시점 기준입니다", body)
        self.assertNotIn("원문 출처", body)
        self.assertNotIn("https://t.me/jirum", body)
        self.assertEqual(blocks[-1]["kind"], "affiliate_link")

    def test_affiliate_url_is_only_a_hidden_native_link_target(self):
        blocks, body = self.format()
        self.assertEqual(blocks[-1]["kind"], "affiliate_link")
        self.assertEqual(blocks[-1]["text"], "📦 쿠팡에서 상품정보 더보기")
        self.assertEqual(blocks[-1]["link_url"], URL)
        self.assertEqual(body.count("📦 쿠팡에서 상품정보 더보기"), 1)
        self.assertNotIn("AFFSDP", body)
        self.assertNotIn("subid=naverblog", body)
        broken = [dict(x) for x in blocks]
        broken[-1]["link_url"] = "https://link.coupang.com/a/OtherLink999"
        with self.assertRaisesRegex(ValueError, "LINK_TARGET"):
            validate_blocks(broken, URL)

    def test_seo_caption_intro_and_closing_repeat_product_name(self):
        blocks, body = self.format()
        kinds = [x.get("kind") for x in blocks]
        self.assertEqual(blocks[2]["kind"], "photo_caption")
        self.assertIn("▲ 샘플 상품 10개 상품 사진", body)
        self.assertIn(
            "샘플 상품 10개 쿠팡 핫딜 특가 정보입니다. "
            "비교 기준가와 오늘 특가를 비교하면 약 25% 할인된 가격입니다.", body)
        self.assertIn(
            "샘플 상품 10개 구매 전 쿠팡 상세페이지에서 최종 가격과 옵션, "
            "배송 조건을 확인해 주세요.", body)
        self.assertLess(kinds.index("seo_intro"), kinds.index("reference"))
        self.assertEqual(kinds[-2], "seo_closing")
        from gh_only.naver_blog_format import add_price_chart_block
        self.assertTrue(add_price_chart_block(blocks))
        validate_blocks(blocks, URL)
        chart = next(i for i, x in enumerate(blocks)
                     if x.get("kind") == "price_chart")
        self.assertEqual(blocks[chart + 1]["kind"], "chart_caption")
        self.assertIn("▲ 샘플 상품 10개 쿠팡 가격 변동 그래프",
                      blocks[chart + 1]["text"])
        # Captions render muted (kim 2027-01-02): 11px gray, while the
        # search text itself stays in the plain body.
        for caption in (blocks[2], blocks[chart + 1]):
            self.assertEqual(caption["font_size"], 11)
            self.assertEqual(caption["color"], "#999999")
            self.assertEqual(caption["align"], "center")
        self.assertNotIn("font_size", blocks[3])

    def test_manual_test_notice(self):
        d,v,s = row()
        blocks = build_blocks(d,v,s,manual_test_replay=True)
        self.assertIn("서식 테스트", plain_body(blocks))

if __name__ == "__main__":
    unittest.main()
