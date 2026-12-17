"""Offline Deal1 source selection, storefront matching and production queue tests."""
import json
from datetime import datetime, timedelta, timezone
import unittest
import os
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from gh_only.deal1 import match_store, resolve_deal1
from gh_only.default_deal_automation import resolve_source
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

    def test_ambiguous_or_unavailable(self):
        for html in (page(), page(ROW, ROW), page(dict(ROW, isHighlighted=False)),
                     page(dict(ROW, isSoldOut=True)), page(dict(ROW, vendorItemId=None)),
                     page(dict(ROW, valid=False)), page(dict(ROW, customName="15,900원 " + NAME))):
            self.assertNotIn("product_id", match_store(html, NAME, 15800))

    def test_different_name_or_option(self):
        for title in (NAME.replace("350", "500"), NAME.replace("24개", "12개"),
                      NAME.replace("제로제로", "제로"), "코카콜라 제로제로"):
            self.assertNotIn("product_id", match_store(page(ROW), title, 15800))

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
