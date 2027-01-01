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
            ],
        })
        ident, article = q.load_package(path)
        self.assertEqual(ident, "2026-12-24-test")
        self.assertEqual(article["blocks"][1]["runs"], [{"text": "본문입니다."}])
        self.assertTrue(article["blocks"][2]["runs"][0]["bold"])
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


if __name__ == "__main__":
    unittest.main()
