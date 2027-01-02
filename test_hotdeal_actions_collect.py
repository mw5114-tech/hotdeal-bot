import unittest
from datetime import datetime, timezone, timedelta

from gh_only import hotdeal_actions_collect as ac


def draft(sid, age_min, product_id="111"):
    now = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)
    return {"muse_handoff": {
        "status": "MUSE_DRAFT_READY_NO_POST", "source_id": sid,
        "product_id": product_id, "item_id": "222",
        "product_name": "테스트 상품, 1개", "source_sale_price_krw": 9000,
        "affiliate_link": "https://link.coupang.com/a/test",
        "posted_at_utc": (now - timedelta(minutes=age_min)).isoformat()}}


class CollectTest(unittest.TestCase):
    now = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)

    def test_quota_wait_only_at_100_today(self):
        self.assertFalse(ac.quota_wait({"day": "2027-01-02", "used": 99}, "2027-01-02"))
        self.assertTrue(ac.quota_wait({"day": "2027-01-02", "used": 100}, "2027-01-02"))
        self.assertTrue(ac.quota_wait(
            {"day": "2027-01-02", "used": 10, "blocked": True}, "2027-01-02"))
        # Ledger day before today = KST midnight reset: publish.
        self.assertFalse(ac.quota_wait({"day": "2027-01-01", "used": 100}, "2027-01-02"))

    def test_select_pending_expiry_and_dedup(self):
        fifo = {"skipped": {"1": draft(1, 10), "2": draft(2, 61),
                            "3": draft(3, 10), "4": draft(4, 10),
                            "5": draft(5, 10), "6": draft(6, 500)}}
        fresh, expired = ac.select_pending(
            fifo, {"3": {"status": "PUSHED"}}, {"hotdeal-4"},
            {"hotdeal-5"}, self.now)
        self.assertEqual([s for s, _ in fresh], [1])
        self.assertEqual([s for s, _ in expired], [2])

    def test_unpublished_queue_count(self):
        self.assertEqual(
            ac.unpublished_queue_count({"a", "b", "c"}, {"a"}), 2)

    def test_seo_title_product_first_and_cap(self):
        self.assertEqual(ac.seo_title("클릭유 우유, 8개", 38),
                         "클릭유 우유, 8개 쿠팡 핫딜 [38%할인]")
        self.assertTrue(ac.seo_title("가" * 100, 10).endswith("쿠팡 핫딜 [10%할인]"))
        self.assertLessEqual(
            len(ac.seo_title("가" * 100, 10).encode("utf-16-le")) // 2, 88)

    def test_build_package_captions_and_card(self):
        h = draft(1, 10)["muse_handoff"]
        c = {"photo": b"p", "photo_w": 1000, "chart": b"c", "avg": 10000}
        pkg = ac.build_package(h, c, 9000)
        self.assertEqual(pkg["board"], "오늘의 핫딜")
        self.assertEqual(pkg["source_id"], 1)
        captions = [b for b in pkg["blocks"] if b.get("align") == "center"]
        self.assertEqual(len(captions), 2)
        self.assertTrue(all(b["color"] == "#999999" and b["font_size"] == 11
                            for b in captions))
        self.assertEqual(pkg["blocks"][-1]["kind"], "link_card")
        self.assertEqual(pkg["blocks"][1]["kind"], "image")


if __name__ == "__main__":
    unittest.main()
