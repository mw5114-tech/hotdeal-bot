"""Offline Deal1 source selection, storefront matching and production queue tests."""
import json
from datetime import datetime, timedelta, timezone
import unittest
import os
import tempfile
from pathlib import Path
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from gh_only.deal1 import match_store, resolve_deal1
from gh_only.default_deal_automation import resolve_source, enrich_deal
from gh_only.pipeline import COUPANG_KINDS, enrich_posts, identify_url
from jirum_forward import choose_product_link

BASE = "https://hotdeal-site.deal1.workers.dev"
URL = BASE + "/c/GJcv6YE"
FEED = BASE + "/?from=tg"
NAME = "코카콜라 제로제로, 350ml, 24개"
ROW = dict(isHighlighted=True, valid=True, isSoldOut=False, productId=7566747125,
           itemId=24967111280, vendorItemId=91892104543, customName="15,800원 " + NAME,
           salesPrice={"currencyCode": "KRW", "units": 20100})


def page(*rows):
    data = '5:' + json.dumps(["$", {"elements": {"list": rows}}]) + "\n"
    return "".join("<script>self.__next_f.push(" + json.dumps([1, chunk]) + ")</script>"
                   for chunk in ("3:T3,abc", data[:37], data[37:]))


def redirect(location):
    return HTTPError(URL, 302, "", {"Location": location}, BytesIO())


class Deal1Tests(unittest.TestCase):
    def test_visible_and_hidden_product_links(self):
        self.assertEqual(choose_product_link(URL, [(URL, URL)]), URL)
        self.assertEqual(choose_product_link("특가 바로가기", [(URL, "구매")]), URL)

    def test_reject_feed_and_spoofs(self):
        for bad in (FEED, URL + "?x=1", URL.replace(".dev", ".dev.evil"), URL + "/x",
                    URL.replace("https", "http"), BASE + "/c/"):
            self.assertNotIn(identify_url(bad)["url_kind"], COUPANG_KINDS)

    def test_two_products_or_hidden_conflict(self):
        for other in (BASE + "/c/8CkiZYa", "https://link.coupang.com/a/abcde"):
            self.assertIsNone(choose_product_link(URL, [(other, URL)]))

    def test_source_to_sku(self):
        html = f'''<div class="tgme_widget_message" data-post="jirum/101878">
        <div class="tgme_widget_message_text">15,800원 (아카라이브)<br>{NAME}<br>
        📦 특가 바로가기<br><a href="{URL}">{URL}</a><br>
        📋 실시간 핫딜<br><a href="{FEED}">{FEED}</a></div></div>'''
        deal, = enrich_posts(html)
        self.assertIn(deal["url_kind"], COUPANG_KINDS)
        self.assertEqual(deal["original_purchase_url"], URL)
        response = BytesIO(page(dict(ROW, isHighlighted=False, itemId=111111), ROW).encode())
        response.status = 200
        with patch("gh_only.deal1.request.build_opener") as op:
            op.return_value.open.side_effect = [
                redirect("https://influencers.coupang.com/s/besthotdeal?track=test"), response]
            ids = resolve_source(deal)
        self.assertEqual(ids["status"], "EXACT_ITEM_IDENTIFIED")
        self.assertEqual(ids["item_id"], "24967111280")
        self.assertEqual(ids["source_price_krw"], 15800)
        self.assertEqual(ids["store_price_krw"], 20100)
        self.assertFalse(ids["price_matches"])

    def test_untrusted_redirect_stops(self):
        get = Mock(side_effect=redirect("https://influencers.coupang.com.evil/s/besthotdeal?track=x"))
        self.assertEqual(resolve_deal1(URL, NAME, 15800, opener=get)["status"],
                         "DEAL1_UNEXPECTED_DESTINATION")
        get.assert_called_once()

    def test_external_merchant_redirect_is_terminal_and_never_followed(self):
        for target, host in (
            ("https://itempage3.auction.co.kr/DetailView.aspx?itemno=123", "itempage3.auction.co.kr"),
            ("https://toss.shopping/m/abc", "toss.shopping"),
            ("https://influencers.coupang.com.evil/s/besthotdeal?track=x", "influencers.coupang.com.evil"),
        ):
            with self.subTest(target=target):
                get = Mock(side_effect=redirect(target))
                result = resolve_deal1(URL, NAME, 15800, opener=get)
                self.assertEqual(result["status"], "DEAL1_UNEXPECTED_DESTINATION")
                self.assertIs(result["terminal_non_coupang"], True)
                self.assertEqual(result["destination_host"], host)
                get.assert_called_once()

    def test_uncertain_redirect_or_http_failure_stays_retryable(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        for target in ("", "/c/Another", BASE + "/c/Another",
                       "https://influencers.coupang.com/s/besthotdeal",
                       "https://www.coupang.com/vp/products/123",
                       "https://link.coupa.ng/a/abc",
                       "https://user@other.com/path",
                       "https://other.com:bad/path"):
            with self.subTest(target=target):
                get = Mock(side_effect=redirect(target))
                identity = resolve_deal1(URL, NAME, 15800, opener=get)
                self.assertNotIn("terminal_non_coupang", identity)
                self.assertEqual(UnresolvedSourceIdentity(101878, identity).reason,
                                 "SOURCE_EXACT_ITEM_UNRESOLVED")
                get.assert_called_once()
        get = Mock(side_effect=HTTPError(URL, 403, "", {}, BytesIO()))
        self.assertNotIn("terminal_non_coupang", resolve_deal1(URL, NAME, 15800, opener=get))

    def test_external_merchant_enrichment_does_not_query_lowchart(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        get = Mock(side_effect=redirect("https://itempage3.auction.co.kr/DetailView.aspx?itemno=123"))
        history = Mock()
        with tempfile.TemporaryDirectory() as tmp, patch(
                "gh_only.deal1.request.build_opener") as opener, patch(
                "gh_only.default_deal_automation.lookup_exact_item_photo") as photo:
            opener.return_value.open = get
            draft = enrich_deal({
                "source_message_id": 102248, "original_purchase_url": URL,
                "source_text": "12,990원\n[옥션]참맛나 참기름",
                "title": "[옥션]참맛나 참기름", "sale_price_krw": 12990,
            }, Path(tmp), history_fetch=history)
        get.assert_called_once()
        photo.assert_not_called()
        history.assert_not_called()
        self.assertEqual(UnresolvedSourceIdentity(102248, draft["product_identity"]).reason,
                         "SOURCE_NON_COUPANG_DESTINATION")

    def test_ambiguous_or_unavailable(self):
        for html in (page(), page(ROW, ROW), page(dict(ROW, isHighlighted=False)),
                     page(dict(ROW, isSoldOut=True)), page(dict(ROW, vendorItemId=None)),
                     page(dict(ROW, valid=False)), page(dict(ROW, customName="", title=None))):
            self.assertNotIn("product_id", match_store(html, NAME, 15800))

    def test_different_name_or_option_is_diagnostic_not_gate(self):
        for title in (NAME.replace("350", "500"), NAME.replace("24개", "12개"),
                      NAME.replace("제로제로", "제로"), "코카콜라 제로제로", None, ""):
            got = match_store(page(ROW), title, 15800)
            self.assertEqual(got["status"], "EXACT_ITEM_IDENTIFIED")
            self.assertEqual(got["item_id"], "24967111280")
            self.assertEqual(got["link_product_title"], NAME)
            self.assertEqual(got["source_price_krw"], 15800)
            self.assertIn(got["source_title_matches"], (False, None))

    def test_label_price_change_does_not_replace_telegram_price(self):
        got = match_store(page(dict(ROW, customName="15,900원 " + NAME)), "wrong", 15800)
        self.assertEqual(got["status"], "EXACT_ITEM_IDENTIFIED")
        self.assertEqual(got["source_price_krw"], 15800)
        self.assertEqual(got["store_label_price_krw"], 15900)
        self.assertFalse(got["label_price_matches"])
        self.assertFalse(got["price_matches"])

    def test_link_title_fallback_and_price_only_source(self):
        got = match_store(page(dict(ROW, customName="", title="15,800원 " + NAME)), None, 15800)
        self.assertEqual(got["link_product_title"], NAME)
        get = Mock(side_effect=HTTPError(URL, 403, "", {}, BytesIO()))
        self.assertEqual(resolve_deal1(URL, None, 15800, opener=get)["http"], 403)
        for sale in (None, 0, -1, True):
            self.assertEqual(resolve_deal1(URL, NAME, sale, opener=get)["status"],
                             "DEAL1_INCOMPLETE_SOURCE")

    def test_enrichment_uses_link_ids_and_lowchart_name_not_source_name(self):
        from gh_only.lowchart_price_reference import build_url, parse_reference
        link_ids = match_store(page(ROW), "다른 상품 12개", 15800)
        low_name = "코카콜라 제로제로, 350ml, 24개입"
        pid, iid = link_ids["product_id"], link_ids["item_id"]
        low_url = build_url(pid, iid)
        meta = {"status": "LOWCHART_EXACT_ITEM_IMAGE", "og_title": low_name,
                "og_url": low_url, "lowchart_title_verified": True,
                "image_source": "lowchart_exact_item_public_page",
                "og_image": "https://thumbnail.coupangcdn.com/example.jpg"}
        hist = f"""<html><head><title>{low_name} - 20,100원 - 로우차트</title></head>
        <body>product {pid} item {iid} 현재가 20,100원 관측 최저가 14,000원
        관측 최고가 32,000원 관측 평균가 25,000원 최근 변동일 2026-12-16</body></html>"""
        history = Mock(side_effect=lambda p, i, tokens, sale:
                       parse_reference(hist, build_url(p, i), p, i, tokens, sale))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "JIRUM_LOWCHART_BUNDLE_ENABLED": "false",
            "JIRUM_LOWCHART_DEFERRED_ENABLED": "false",
            "JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED": "false",
        }), patch("gh_only.default_deal_automation.lookup_exact_item_photo", return_value=meta) as lookup:
            draft = enrich_deal({
                "source_message_id": 101878, "original_purchase_url": URL,
                "source_text": "15,800원\n완전히 다른 상품 12개", "title": "다른 상품 12개",
                "sale_price_krw": 15800,
            }, Path(tmp), resolver=lambda _: link_ids,
               history_fetch=history, photo_downloader=lambda *a: {
                   "status": "IMAGE_SAVED", "saved_name": "photo.jpg"},
               owner_tag="AF9668915")
        lookup.assert_called_once_with(link_ids, NAME)
        self.assertEqual(history.call_args.args[:2], (pid, iid))
        self.assertEqual(history.call_args.args[-1], 15800)
        self.assertEqual(draft["caption"]["sale_price_krw"], 15800)
        self.assertEqual(draft["caption"]["product_name"], low_name)
        self.assertEqual(draft["product_name_source"], "lowchart_exact_item_page")
        self.assertEqual(draft["caption"]["comparison_reference_price_krw"], 25000)
        from gh_only.default_deal_format import deal1_price_difference_notice
        notice = deal1_price_difference_notice(link_ids, 15800)
        self.assertIn("20,100원", notice)
        self.assertIn(notice, draft["caption"]["caption"])
        self.assertNotIn("뽐질", draft["caption"]["caption"])
        self.assertNotIn("source_price_notice", draft["caption"])
        self.assertNotIn("다른 상품", draft["caption"]["caption"])
        from gh_only.naver_blog_format import build_blocks, plain_body
        blocks = build_blocks(draft, {"candidate_url": "https://link.coupang.com/a/AbcDEf1234",
                                     "image": Path("photo.jpg")},
                              {"source_post_url": "https://t.me/jirum/101878"})
        self.assertIn(low_name, plain_body(blocks))
        self.assertIn("15,800원", plain_body(blocks))
        self.assertIn(notice, plain_body(blocks))
        self.assertNotIn("뽐질", plain_body(blocks))

    def test_deal1_404_never_uses_wrong_telegram_image_or_name(self):
        link_ids = match_store(page(ROW), "틀린 상품", 15800)
        missing = {"http_status": 404, "reason": "HTTP_ERROR"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "JIRUM_LOWCHART_BUNDLE_ENABLED": "false",
            "JIRUM_LOWCHART_DEFERRED_ENABLED": "false",
            "JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED": "false",
        }), patch("gh_only.default_deal_automation.lookup_exact_item_photo", return_value=missing), patch(
            "gh_only.telegram_source_photo.fetch_404_source_photo") as source_photo:
            draft = enrich_deal({
                "source_message_id": 101878, "original_purchase_url": URL,
                "source_text": "15,800원\n틀린 상품", "sale_price_krw": 15800,
            }, Path(tmp), resolver=lambda _: link_ids,
               history_fetch=lambda *a: missing, fallcent_high_lookup=lambda *a: {})
        source_photo.assert_not_called()
        self.assertFalse(draft["telegram_404_sale_only"])
        self.assertEqual(draft["caption"]["product_name"], NAME)
        self.assertNotEqual(draft["photo"]["status"], "IMAGE_SAVED")

    def test_403_is_not_an_item(self):
        get = Mock(side_effect=HTTPError(URL, 403, "", {}, BytesIO()))
        self.assertEqual(resolve_deal1(URL, NAME, 15800, opener=get)["http"], 403)
        get.assert_called_once()

    def test_all_three_production_queues_accept_only_exact_product_links(self):
        from gh_only import jirum_manual_queue as cafe, naver_blog_jirum as naver
        from gh_only.test_jirum_manual_queue import baseline
        from gh_only.test_naver_blog_jirum import state
        ref = datetime.now(timezone.utc)
        html = "".join(f'''<div class="tgme_widget_message" data-post="jirum/{mid}">
        <div class="tgme_widget_message_text">15,800원 (아카라이브)<br>{NAME}<br>
        📦 특가 바로가기<br><a href="{url}">{url}</a></div></div>'''
                       for mid, url in ((101878, URL), (101879, FEED),
                                        (101880, "https://link.coupang.com/a/sample")))
        rows = enrich_posts(html)
        for row in rows:
            row["posted_at_utc"] = (ref - timedelta(minutes=1)).isoformat()
        naver_state = state()
        naver.ingest(naver_state, rows, reference=ref)
        self.assertEqual([r["id"] for r in naver_state["pending"]], [101878, 101880])
        self.assertEqual(naver_state["pending"][0]["original_purchase_url"], URL)
        naver.ingest(naver_state, rows, reference=ref)
        self.assertEqual([r["id"] for r in naver_state["pending"]], [101878, 101880])
        for busan in ("false", "true"):
            with self.subTest(busan=busan), patch.dict(os.environ, {"DAANGN_BUSAN_CAFE_MODE": busan}):
                result, added, ignored = cafe.ingest(baseline(), rows)
                self.assertEqual((added, ignored), (2, 1))
                self.assertEqual([r["id"] for r in result["pending"]], [101878, 101880])
                self.assertEqual(result["pending"][0]["original_purchase_url"], URL)
                again, added, _ = cafe.ingest(result, rows)
                self.assertEqual(added, 0)
                self.assertEqual([r["id"] for r in again["pending"]], [101878, 101880])
