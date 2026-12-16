"""Offline Deal1 trigger, source selection and storefront matching tests."""
import json
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from gh_only.deal1 import match_store, resolve_deal1
from gh_only.default_deal_automation import resolve_source
from gh_only.pipeline import COUPANG_KINDS, enrich_posts, identify_url
from jirum_forward import choose_product_link
from jirum_github_dispatch import coupang_event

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
    def test_visible_and_hidden_dispatch(self):
        self.assertTrue(coupang_event({"id": 2, "text": "특가 바로가기\n" + URL}))
        self.assertTrue(coupang_event({"id": 3, "entities": [{"type": "text_link", "url": URL}]}))

    def test_reject_feed_and_spoofs(self):
        for bad in (FEED, URL + "?x=1", URL.replace(".dev", ".dev.evil"), URL + "/x",
                    URL.replace("https", "http"), BASE + "/c/"):
            self.assertFalse(coupang_event({"id": 4, "text": bad}))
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
