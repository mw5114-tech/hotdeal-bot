import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gh_only import naver_queue_publisher as q


class QueuePublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "queue" / "assets").mkdir(parents=True)
        self._cwd = Path.cwd()
        import os
        os.chdir(self.root)

    def tearDown(self):
        import os
        q.QUEUE_DIR = Path("queue")
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def write_pkg(self, name, pkg):
        path = self.root / "queue" / name
        path.write_text(json.dumps(pkg, ensure_ascii=False), encoding="utf-8")
        return path

    def make_image(self, name="a-1.jpg"):
        from PIL import Image
        path = self.root / "queue" / "assets" / name
        Image.new("RGB", (8, 8), "red").save(path, "JPEG")
        return path

    def test_text_and_image_package(self):
        self.make_image()
        path = self.write_pkg("2026-12-24-test.json", {
            "title": "테스트 제목",
            "blocks": [
                {"kind": "image", "file": "queue/assets/a-1.jpg"},
                {"kind": "text", "text": "본문입니다."},
                {"kind": "text", "text": "굵게", "bold": True},
                {"kind": "text", "text": "▲ 상품 사진",
                 "font_size": 11, "color": "#999999", "align": "center"},
            ],
        })
        ident, article = q.load_package(path)
        self.assertEqual(ident, "2026-12-24-test")
        self.assertEqual(article["blocks"][1]["runs"], [{"text": "본문입니다."}])
        self.assertTrue(article["blocks"][2]["runs"][0]["bold"])
        self.assertEqual(article["blocks"][3]["runs"][0]["font_size"], 11)
        self.assertEqual(article["blocks"][3]["runs"][0]["color"], "#999999")
        self.assertEqual(article["blocks"][3]["runs"][0]["align"], "center")
        for bad_style in ({"font_size": 38}, {"font_size": "11px"},
                          {"color": "red"}, {"color": "#99999"},
                          {"color": "#999999;position:fixed"},
                          {"align": "right"}, {"align": "center;position:fixed"}):
            bad = self.write_pkg("badstyle.json", {
                "title": "제목",
                "blocks": [{"kind": "text", "text": "본문", **bad_style}],
            })
            with self.assertRaises(RuntimeError):
                q.load_package(bad)
        q.attach_image_hashes(article)
        self.assertEqual(len(article["blocks"][0]["sha256"]), 64)

    def test_base64_image_package(self):
        import base64, io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(buf, "JPEG")
        path = self.write_pkg("b64.json", {
            "title": "제목",
            "blocks": [
                {"kind": "image",
                 "data_base64": base64.b64encode(buf.getvalue()).decode()},
                {"kind": "text", "text": "본문"},
            ],
        })
        ident, article = q.load_package(path)
        self.assertTrue(article["blocks"][0]["file"].is_file())
        q.attach_image_hashes(article)
        self.assertEqual(len(article["blocks"][0]["sha256"]), 64)

    def test_rejects_invalid_base64_image(self):
        for bad in ("!!!not-base64!!!", "aGVsbG8="):
            path = self.write_pkg("badb64.json", {
                "title": "제목",
                "blocks": [{"kind": "image", "data_base64": bad},
                           {"kind": "text", "text": "본문"}],
            })
            with self.assertRaises(RuntimeError):
                q.load_package(path)

    def test_rejects_url_and_traversal_images(self):
        for bad in ("https://example.com/a.jpg", "queue/assets/../a.jpg",
                    "queue/a.jpg", "/tmp/a.jpg"):
            path = self.write_pkg("bad.json", {
                "title": "제목",
                "blocks": [{"kind": "image", "file": bad},
                           {"kind": "text", "text": "본문"}],
            })
            with self.assertRaises(RuntimeError):
                q.load_package(path)

    def test_rejects_empty_and_unknown_blocks(self):
        for blocks in ([], [{"kind": "video"}], [{"kind": "text", "text": "  "}]):
            path = self.write_pkg("bad2.json", {"title": "제목", "blocks": blocks})
            with self.assertRaises(RuntimeError):
                q.load_package(path)

    def test_link_card_block(self):
        path = self.write_pkg("card.json", {
            "title": "핫딜", "board": "오늘의 핫딜",
            "blocks": [
                {"kind": "text", "text": "본문"},
                {"kind": "link_card",
                 "href": "https://link.coupang.com/a/abc123"},
            ]})
        _, article = q.load_package(path)
        self.assertEqual(article["blocks"][1],
                         {"kind": "link_card",
                          "href": "https://link.coupang.com/a/abc123"})
        bad = self.write_pkg("card2.json", {
            "title": "핫딜",
            "blocks": [{"kind": "text", "text": "본문"},
                       {"kind": "link_card", "href": "http://x.example"}]})
        with self.assertRaises(RuntimeError):
            q.load_package(bad)

    def test_hotdeal_thumbnail_validation(self):
        # Normal: disclosure text, then product photo.
        q.validate_hotdeal_thumbnail({"board": "오늘의 핫딜", "blocks": [
            {"kind": "text"}, {"kind": "image"}, {"kind": "image"}]})
        # Photo-only (no chart) is fine.
        q.validate_hotdeal_thumbnail({"board": "오늘의 핫딜", "blocks": [
            {"kind": "text"}, {"kind": "image"}]})
        # Chart-only late image (107190/107191 style) is rejected.
        with self.assertRaises(RuntimeError):
            q.validate_hotdeal_thumbnail({"board": "오늘의 핫딜", "blocks": [
                {"kind": "text"}, {"kind": "text"}, {"kind": "text"},
                {"kind": "image"}]})
        # Other boards are unaffected.
        q.validate_hotdeal_thumbnail({"board": "오늘의 이슈", "blocks": [
            {"kind": "text"}]})


    def test_state_validation(self):
        q.validate_queue_state({"schema": 1, "inflight": None, "receipts": []})
        q.validate_queue_state({"schema": 1, "inflight": {"id": "a-1"},
                                "receipts": [{"id": "b-1", "status": "PUBLISHED",
                                              "url": "https://blog.naver.com/mw5114/224529342938"}]})
        with self.assertRaises(RuntimeError):
            q.validate_queue_state({"schema": 1, "inflight": None,
                                    "receipts": [{"id": "b-1", "status": "PUBLISHED",
                                                  "url": "https://example.com/1"}]})

    def test_review_queue_check_mode(self):
        (self.root / "review-queue").mkdir()
        (self.root / "review-queue" / "jagarico.json").write_text(
            json.dumps({"title": "자가리코 리뷰",
                        "blocks": [{"kind": "text", "text": "본문"}]},
                       ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(q, "QueueStore", side_effect=AssertionError):
            q.run("check", "review-queue", "state/naver_review_queue.json",
                  "상품 리뷰")
        self.assertEqual(q.QUEUE_DIR.name, "review-queue")

    def test_board_field(self):
        path = self.write_pkg("review1.json", {
            "title": "리뷰", "board": "상품 리뷰",
            "blocks": [{"kind": "text", "text": "본문"}]})
        _, article = q.load_package(path)
        self.assertEqual(article["board"], "상품 리뷰")
        bad = self.write_pkg("review2.json", {
            "title": "리뷰", "board": "없는게시판",
            "blocks": [{"kind": "text", "text": "본문"}]})
        with self.assertRaises(RuntimeError):
            q.load_package(bad)

    def test_source_key_dedup(self):
        self.assertEqual(q.source_key("hotdeal-106966-1231"),
                         q.source_key("hotdeal-106966-0101"))
        self.assertNotEqual(q.source_key("hotdeal-106966-1231"),
                            q.source_key("hotdeal-106967-1231"))
        self.assertEqual(q.source_key("jisung-mbc-daesang-1231"),
                         "jisung-mbc-daesang-1231")

    def test_check_mode_no_state(self):
        self.write_pkg("only.json", {"title": "제목",
                                     "blocks": [{"kind": "text", "text": "본문"}]})
        with mock.patch.object(q, "QueueStore", side_effect=AssertionError):
            q.run("check")

    # --- publish_pending: one run drains the whole backlog (2027-01-02) ---
    class FakeStore:
        def __init__(self):
            self.claimed = []
            self.finished = []
        def claim(self, ident):
            self.claimed.append(ident)
            return {"id": ident}
        def finish(self, ident, url):
            self.finished.append((ident, url))
        def read(self):
            return {"schema": 1, "inflight": None, "receipts": []}, "sha"

    def test_publish_pending_drains_all_in_order(self):
        paths = []
        for name in ("hotdeal-1", "hotdeal-2", "hotdeal-3"):
            paths.append(self.write_pkg(name + ".json", {
                "title": name,
                "blocks": [{"kind": "text", "text": "본문"}]}))
        store = self.FakeStore()
        urls = iter(["https://blog.naver.com/mw5114/224540000001",
                     "https://blog.naver.com/mw5114/224540000002",
                     "https://blog.naver.com/mw5114/224540000003"])
        def fake_publish(browser, article, claim, category=None):
            claim()
            return next(urls)
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.publish_pending(
                object(), paths, store, None, RuntimeError)
        self.assertEqual(published, ["hotdeal-1", "hotdeal-2", "hotdeal-3"])
        self.assertEqual(remaining, 0)
        self.assertEqual(store.claimed, published)
        self.assertEqual([i for i, _ in store.finished], published)

    def test_publish_pending_skips_same_source_duplicate(self):
        paths = []
        for name in ("hotdeal-7", "hotdeal-7-retrigger"):
            paths.append(self.write_pkg(name + ".json", {
                "title": name,
                "blocks": [{"kind": "text", "text": "본문"}]}))
        store = self.FakeStore()
        def fake_publish(browser, article, claim, category=None):
            claim()
            return "https://blog.naver.com/mw5114/224540000007"
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.publish_pending(
                object(), paths, store, None, RuntimeError)
        self.assertEqual(published, ["hotdeal-7"])
        self.assertEqual(remaining, 0)

    def test_publish_pending_quota_stops_cleanly(self):
        class QuotaReached(Exception):
            pass
        paths = []
        for name in ("hotdeal-8", "hotdeal-9"):
            paths.append(self.write_pkg(name + ".json", {
                "title": name,
                "blocks": [{"kind": "text", "text": "본문"}]}))
        store = self.FakeStore()
        calls = []
        def fake_publish(browser, article, claim, category=None):
            calls.append(article["title"])
            if len(calls) == 1:
                claim()
                return "https://blog.naver.com/mw5114/224540000008"
            raise QuotaReached()
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.publish_pending(
                object(), paths, store, None, QuotaReached)
        self.assertEqual(published, ["hotdeal-8"])
        self.assertEqual(remaining, 1)

    def test_publish_pending_time_budget(self):
        paths = []
        for name in ("hotdeal-10", "hotdeal-11", "hotdeal-12"):
            paths.append(self.write_pkg(name + ".json", {
                "title": name,
                "blocks": [{"kind": "text", "text": "본문"}]}))
        store = self.FakeStore()
        ticks = iter([0, 1000])  # start, then budget already exceeded
        def fake_publish(browser, article, claim, category=None):
            claim()
            return "https://blog.naver.com/mw5114/224540000010"
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.publish_pending(
                object(), paths, store, None, RuntimeError,
                max_seconds=480, clock=lambda: next(ticks))
        self.assertEqual(published, ["hotdeal-10"])
        self.assertEqual(remaining, 2)

    # --- drain_with_remote: mid-run pushes join the same run (2027-01-02) ---
    def test_drain_adopts_midrun_packages(self):
        first = [self.write_pkg("hotdeal-20.json", {
            "title": "hotdeal-20", "blocks": [{"kind": "text", "text": "본문"}]})]
        second = [self.write_pkg("hotdeal-21.json", {
            "title": "hotdeal-21", "blocks": [{"kind": "text", "text": "본문"}]})]
        store = self.FakeStore()
        batches = iter([second, []])
        urls = iter(["https://blog.naver.com/mw5114/224540000020",
                     "https://blog.naver.com/mw5114/224540000021"])
        def fake_publish(browser, article, claim, category=None):
            claim()
            return next(urls)
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.drain_with_remote(
                object(), first, store, None, RuntimeError,
                fetch_new=lambda store, known, done: next(batches))
        self.assertEqual(published, ["hotdeal-20", "hotdeal-21"])
        self.assertEqual(remaining, 0)

    def test_drain_remote_fetch_failure_keeps_result(self):
        first = [self.write_pkg("hotdeal-22.json", {
            "title": "hotdeal-22", "blocks": [{"kind": "text", "text": "본문"}]})]
        store = self.FakeStore()
        def fake_publish(browser, article, claim, category=None):
            claim()
            return "https://blog.naver.com/mw5114/224540000022"
        def boom(store, known, done):
            raise RuntimeError("api down")
        with mock.patch.object(q, "publish_article", fake_publish):
            published, remaining = q.drain_with_remote(
                object(), first, store, None, RuntimeError, fetch_new=boom)
        self.assertEqual(published, ["hotdeal-22"])
        self.assertEqual(remaining, 0)

    def test_fetch_remote_new_packages_filters_known_and_done(self):
        class FakeApiStore:
            def api_path(self, path, method="GET", payload=None, raw=False):
                if path == "queue?ref=main":
                    return [
                        {"name": "hotdeal-30.json", "type": "file"},
                        {"name": "hotdeal-31.json", "type": "file"},
                        {"name": "hotdeal-32.json", "type": "file"},
                        {"name": "README.md", "type": "file"},
                        {"name": "assets", "type": "dir"},
                    ]
                return json.dumps({"title": "새 글", "blocks": [
                    {"kind": "text", "text": "본문"}]},
                    ensure_ascii=False).encode()
        fresh = q.fetch_remote_new_packages(
            FakeApiStore(), known_stems={"hotdeal-30"}, done={"hotdeal-31"})
        self.assertEqual([p.stem for p in fresh], ["hotdeal-32"])
        self.assertTrue(fresh[0].is_file())


if __name__ == "__main__":
    unittest.main()
