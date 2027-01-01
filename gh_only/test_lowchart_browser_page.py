"""Offline tests for the Playwright Lowchart page fallback. No network."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from gh_only import lowchart_browser_page as browser_page
from gh_only.lowchart_price_reference import fetch_one
from gh_only.lowchart_product_photo import lookup_exact_item_photo

PID = "8178921473"
IID = "23378986290"
NAME = "유에이지 맥세이프 그립톡 스마트링 거치대, 블랙 + 실버, 1개"
IMG = ("https://thumbnail7.coupangcdn.com/thumbnails/remote/492x492ex/"
       "image/abcdef1234.jpg")
PRODUCT_HTML = (
    "<html><head><title>" + NAME + " - 9,900원 - 로우차트</title></head>"
    "<body>product " + PID + " item " + IID +
    '<img src="' + IMG + '" alt="' + NAME + '">'
    "<p>" + NAME + "의 쿠팡 현재가는 9,900원이며, 로우차트가 관측한 "
    "역대 최저가는 8,000원, 최고가는 15,000원입니다. "
    "최근 3주 평균 12,000원보다 18% 저렴합니다.</p>"
    "</body></html>"
)
CHALLENGE_HTML = (
    "<html><head><title>Just a moment...</title></head>"
    "<body>cdn-cgi/challenge-platform</body></html>"
)
ITEM = {"status": "EXACT_ITEM_IDENTIFIED", "product_id": PID, "item_id": IID}


class FakeResponse:
    def __init__(self, url, status=403, body=b""):
        self.url = url
        self.status = status
        self.headers = {}
        self._body = body

    def body(self):
        return self._body


class FakePage:
    def __init__(self, contents, clock_state, chart_png=b""):
        self.contents = list(contents)
        self.clock_state = clock_state
        self.chart_png = chart_png
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def goto(self, url, wait_until=None, timeout=None):
        if self.chart_png and "response" in self.handlers:
            self.handlers["response"](FakeResponse(
                f"https://chart.lowchart.com/{PID}-{IID}.png",
                status=200, body=self.chart_png))
        return FakeResponse(url, status=403)

    def title(self):
        return "Just a moment..." if len(self.contents) > 1 else NAME

    def content(self):
        if len(self.contents) > 1:
            return self.contents.pop(0)
        return self.contents[0]

    def wait_for_timeout(self, ms):
        self.clock_state[0] += ms / 1000.0

    def evaluate(self, script):
        return None


class FakeContext:
    def __init__(self, page):
        self.page = page

    def new_page(self):
        return self.page


class FakeBrowser:
    def __init__(self, page):
        self.page = page

    def new_context(self, **kwargs):
        return FakeContext(self.page)

    def close(self):
        pass


class FakePlaywright:
    def __init__(self, page):
        self.chromium = self
        self.page = page

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def launch(self, headless=True):
        return FakeBrowser(self.page)


def factory_for(contents, clock_state, chart_png=b""):
    page = FakePage(contents, clock_state, chart_png)
    return lambda: FakePlaywright(page)


def opener_403(req, timeout=None):
    raise HTTPError(req.full_url, 403, "Forbidden", {}, None)


class BrowserPageTests(unittest.TestCase):
    def setUp(self):
        browser_page.reset_for_tests()
        self.clock_state = [0.0]

    def tearDown(self):
        browser_page.reset_for_tests()

    def test_challenge_clearing_in_browser_returns_product_html(self):
        html = browser_page.fetch_page_html(
            PID, IID,
            playwright_factory=factory_for(
                [CHALLENGE_HTML, PRODUCT_HTML], self.clock_state),
            clock=lambda: self.clock_state[0])
        self.assertEqual(html, PRODUCT_HTML)

    def test_persistent_challenge_returns_none_within_cap(self):
        html = browser_page.fetch_page_html(
            PID, IID,
            playwright_factory=factory_for(
                [CHALLENGE_HTML, CHALLENGE_HTML], self.clock_state),
            clock=lambda: self.clock_state[0])
        self.assertIsNone(html)
        self.assertLessEqual(self.clock_state[0], 30.0)

    def test_challenge_failure_trips_breaker_for_this_process(self):
        first = browser_page.fetch_page_html(
            PID, IID,
            playwright_factory=factory_for(
                [CHALLENGE_HTML, CHALLENGE_HTML], self.clock_state),
            clock=lambda: self.clock_state[0])
        self.assertIsNone(first)
        # Second product in the same run must not pay the wait again.
        second = browser_page.fetch_page_html(
            PID, IID,
            playwright_factory=factory_for(
                [PRODUCT_HTML], self.clock_state),
            clock=lambda: self.clock_state[0])
        self.assertIsNone(second)

    def test_kill_switch_disables_browser(self):
        with patch.dict(os.environ,
                        {"JIRUM_LOWCHART_BROWSER_PAGE_ENABLED": "false"}):
            self.assertIsNone(browser_page.fetch_page_html(PID, IID))

    def test_chart_png_kept_from_browser_page_load(self):
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 100
        html = browser_page.fetch_page_html(
            PID, IID,
            playwright_factory=factory_for(
                [PRODUCT_HTML], self.clock_state, chart_png=png),
            clock=lambda: self.clock_state[0])
        self.assertEqual(html, PRODUCT_HTML)
        self.assertEqual(browser_page.cached_chart_png(PID, IID), png)

    def test_photo_403_falls_back_to_browser_html(self):
        result = lookup_exact_item_photo(
            ITEM, NAME, opener=opener_403,
            browser_fetcher=lambda p, i: PRODUCT_HTML)
        self.assertEqual(result["status"], "LOWCHART_EXACT_ITEM_IMAGE")
        self.assertEqual(result["og_image"], IMG)
        self.assertTrue(result["read_via_browser_fallback"])

    def test_photo_403_browser_failure_keeps_original_error(self):
        result = lookup_exact_item_photo(
            ITEM, NAME, opener=opener_403,
            browser_fetcher=lambda p, i: None)
        self.assertEqual(result["status"],
                         "LOWCHART_IMAGE_PAGE_REQUEST_ERROR")
        self.assertEqual(result["http_status"], 403)

    def test_price_403_falls_back_to_browser_html(self):
        result = fetch_one(
            PID, IID, ("유에이지", "그립톡"), 9900, opener=opener_403,
            browser_fetcher=lambda p, i: PRODUCT_HTML)
        self.assertEqual(result["http_status"], 200)
        self.assertTrue(result["usable_historical_reference"])
        self.assertEqual(result["observed_average_krw"], 12000)

    def test_chart_capture_reuses_browser_cached_png(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow unavailable")
        import io
        import random
        image = Image.new("RGB", (1200, 400), "white")
        draw = ImageDraw.Draw(image)
        rng = random.Random(7)
        for x in range(0, 1200, 4):
            y = rng.randint(40, 360)
            draw.line([(x, 380), (x, y)], fill="black", width=3)
        for _ in range(20000):
            x, y = rng.randint(0, 1199), rng.randint(0, 399)
            shade = rng.randint(0, 255)
            draw.point((x, y), fill=(shade, shade, shade))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        png = buffer.getvalue()
        self.assertGreaterEqual(len(png), 18000)
        browser_page._store_chart_png(PID, IID, png)
        from gh_only.lowchart_chart_capture import capture_chart_image
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ,
                {"JIRUM_LOWCHART_CHART_IMAGE_ENABLED": "true"}):
            path = capture_chart_image(
                browser=None,
                identity={"product_id": PID, "item_id": IID},
                folder=Path(tmp), source_id=12345)
            self.assertIsNotNone(path)
            self.assertEqual(path.read_bytes(), png)


if __name__ == "__main__":
    unittest.main()
