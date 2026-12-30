"""Offline tests for Lowchart request pacing and exact-item page reuse."""
import os
import unittest
from unittest import mock

from gh_only import lowchart_pacing as pacing


class PacingTests(unittest.TestCase):
    def setUp(self):
        pacing.reset_for_tests()
        self.env = mock.patch.dict(os.environ, {
            "JIRUM_LOWCHART_MIN_GAP_SECONDS": "1.2",
            "JIRUM_LOWCHART_GAP_JITTER_SECONDS": "0.8",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        pacing.reset_for_tests()

    def test_first_request_never_waits(self):
        slept = []
        delay = pacing.wait_for_slot(sleeper=slept.append,
                                     clock=lambda: 100.0,
                                     rand=lambda a, b: b)
        self.assertEqual(delay, 0.0)
        self.assertEqual(slept, [])

    def test_consecutive_requests_keep_gap_with_jitter(self):
        now = [100.0]
        slept = []
        pacing.wait_for_slot(sleeper=slept.append, clock=lambda: now[0],
                             rand=lambda a, b: 0.5)
        now[0] = 100.4  # only 0.4s later: must wait 1.2+0.5-0.4 = 1.3s
        delay = pacing.wait_for_slot(sleeper=slept.append,
                                     clock=lambda: now[0],
                                     rand=lambda a, b: 0.5)
        self.assertAlmostEqual(delay, 1.3)
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 1.3)

    def test_no_wait_after_long_idle(self):
        now = [100.0]
        pacing.wait_for_slot(sleeper=lambda s: None, clock=lambda: now[0],
                             rand=lambda a, b: b)
        now[0] = 500.0
        delay = pacing.wait_for_slot(sleeper=lambda s: None,
                                     clock=lambda: now[0],
                                     rand=lambda a, b: b)
        self.assertEqual(delay, 0.0)

    def test_page_cache_roundtrip_and_expiry(self):
        now = [1000.0]
        pacing.store_page("11111", "22222", "<html>x</html>",
                          clock=lambda: now[0])
        self.assertEqual(
            pacing.cached_page("11111", "22222", clock=lambda: now[0] + 60),
            "<html>x</html>")
        self.assertIsNone(
            pacing.cached_page("11111", "22222", clock=lambda: now[0] + 181))
        self.assertIsNone(pacing.cached_page("99999", "22222",
                                             clock=lambda: now[0]))

    def test_price_reader_reuses_shared_page_without_request(self):
        from gh_only.lowchart_price_reference import fetch_one
        html = ("<html><head><title>테스트 상품 100g, 1개 - 9,000원 - 로우차트</title>"
                "</head><body>11111 22222 테스트 상품 100g, 1개의 쿠팡 현재가는 "
                "9,000원이며, 로우차트가 관측한 역대 최저가는 8,000원, "
                "최고가는 12,000원입니다. 최근 3주 평균 10,000원보다 "
                "10% 저렴합니다.</body></html>")
        pacing.store_page("11111", "22222", html)
        with mock.patch("gh_only.lowchart_price_reference.request.urlopen",
                        side_effect=AssertionError("must not request")):
            result = fetch_one("11111", "22222", ("테스트",), 9000)
        self.assertEqual(result["http_status"], 200)
        self.assertTrue(result["read_from_shared_page_cache"])
        self.assertEqual(result["observed_average_krw"], 10000)


if __name__ == "__main__":
    unittest.main()
