"""Offline exact-payload, target isolation, and no-replay tests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from gh_only import sageonsag_mirror as m
from gh_only.jirum_manual_publisher import target_for_cafe, restored_board_label, restored_live_gate

LINK = "https://link.coupang.com/a/AbcDEf1234"
POST = "https://cafe.daangn.com/kupang-teuggaye/posts/%EC%BF%A0%ED%8C%A1-abc123?from=write"
NEW = "https://cafe.daangn.com/busan-sageonsag/posts/%EC%BF%A0%ED%8C%A1-def456?from=write"


def fixture(folder, *, chart=True):
    hero = folder / "photo.jpg"
    hero.write_bytes(b"original photo file")
    graph = folder / "graph.png"
    graph.write_bytes(b"original chart file")
    a = {"source_id": 103166, "title": "원래 제목 [25%할인]",
         "body": "[25%할인] 상품\n\n💸 가격 : 20,000원\n🔥 특가 : 15,000원\n🛒 쿠팡에서 상품정보 더보기 : " + LINK + "\n\n" + m.DISCLOSURE,
         "candidate_url": LINK, "image": hero, "chart_image": graph if chart else None,
         "product_id":"123456789", "item_id":"12345678901", "vendor_item_id":"98765432109",
         "posted_at_utc": m.now().isoformat()}
    a["official_link_receipt"] = {"issued_by":"COUPANG_PARTNERS_API",
        "status":"LINK_READY", "subid_requested":None, "partners_link": LINK,
        "telegram_message_id":a["source_id"], "product_id":a["product_id"], "item_id":a["item_id"]}
    outcome = {"status":m.VERIFIED, "submit_attempted":True, "post_url":POST,
               "published_title":"실제 발행 제목 [25%할인]"}
    return a, outcome


class SageonsagTests(unittest.TestCase):
    def test_verified_payload_exact_title_body_receipt_and_image_bytes(self):
        for chart in (True, False):
            with self.subTest(chart=chart), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                article, outcome = fixture(folder, chart=chart)
                outbox = folder / "outbox"
                m.export_verified(article,outcome,"123",root=outbox)
                saved = outbox / str(article["source_id"])
                manifest = json.loads((saved/"manifest.json").read_text("utf-8"))
                copied = m.validate_payload(manifest,saved)
                self.assertEqual(copied["title"],outcome["published_title"])
                self.assertEqual(copied["body"],article["body"])
                self.assertEqual(copied["candidate_url"],article["candidate_url"])
                self.assertEqual(copied["official_link_receipt"],article["official_link_receipt"])
                self.assertEqual(copied["image"].read_bytes(),article["image"].read_bytes())
                if chart:
                    self.assertEqual(copied["chart_image"].read_bytes(),article["chart_image"].read_bytes())
                else:
                    self.assertIsNone(copied["chart_image"])
                copied["image"].write_bytes(b"wrong image")
                with self.assertRaisesRegex(ValueError,"HASH_MISMATCH"):
                    m.validate_payload(manifest,saved)

    def test_unverified_original_never_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            a,o=fixture(Path(tmp))
            with self.assertRaisesRegex(ValueError,"ORIGINAL_NOT_VERIFIED"):
                m.export_verified(a,{**o,"status":"PUBLISH_UNCERTAIN_DO_NOT_RETRY"},"123",root=Path(tmp)/"out")

    def test_durable_original_receipt_required_and_prior_claim_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            a,o=fixture(folder)
            m.export_verified(a,o,"123",root=folder/"out")
            manifest=json.loads((folder/"out"/str(a["source_id"])/"manifest.json").read_text())
            a=m.validate_payload(manifest,folder/"out"/str(a["source_id"]))
            store,ledger,publish=Mock(),Mock(),Mock()
            store.read.return_value=({"published":{}}, "sha")
            self.assertEqual(m.mirror_one(manifest,a,store,ledger,"456",publish),"SKIPPED_STALE_OR_UNVERIFIED")
            ledger.claim.assert_not_called()
            receipt={"status":"PUBLISHED_VERIFIED","post_url":POST,"run_id":"123",
                "posted_at_utc":a["posted_at_utc"],"product_id":a["product_id"],"item_id":a["item_id"]}
            store.read.return_value=({"published":{str(a["source_id"]):receipt}},"sha")
            ledger.claim.return_value=None
            self.assertEqual(m.mirror_one(manifest,a,store,ledger,"456",publish),"SKIPPED_ALREADY_CLAIMED")
            publish.assert_not_called()
            ledger.claim.return_value={"status":"CLAIMED"}
            publish.return_value={"status":m.VERIFIED,"post_url":NEW}
            ledger.finish.return_value="PUBLISHED_VERIFIED"
            self.assertEqual(m.mirror_one(manifest,a,store,ledger,"456",publish),"PUBLISHED_VERIFIED")
            publish.assert_called_once_with(a)
            ledger.finish.assert_called_once()

    def test_new_cafe_target_and_board_isolated(self):
        base = {"DAANGN_CAFE_RESTORED":"true","DAANGN_CAFE_PUBLISH_ENABLED":"true",
            "DAANGN_CAFE_PARTNERS_PERMISSION_CONFIRMED":"true","DAANGN_PUBLISH_PAUSED":"false",
            "DAANGN_OFFICIAL_API_LINK_ENABLED":"true","COUPANG_PARTNER_SUBID":"",
            "DAANGN_SAGEONSAG_MIRROR_MODE":"true","DAANGN_SAGEONSAG_OWNER_PERMISSION":"true",
            "DAANGN_CAFE_TARGET_URL":m.SAGEONSAG_CAFE,"DAANGN_CAFE_BOARD_LABEL":"오늘의 핫딜"}
        with patch.dict(os.environ,base,clear=True):
            self.assertFalse(restored_live_gate())  # Owner-requested pause overrides all live flags.
            self.assertEqual(target_for_cafe(m.SAGEONSAG_CAFE),(m.SAGEONSAG_CAFE+"/posts/new","/busan-sageonsag/posts/"))
            self.assertEqual(restored_board_label(),"오늘의 핫딜")
            with self.assertRaisesRegex(RuntimeError,"TARGET_NOT_APPROVED"):
                target_for_cafe(m.RESTORED_CAFE)
        with patch.dict(os.environ,{**base,"DAANGN_BUSAN_CAFE_MODE":"true"},clear=True):
            self.assertFalse(restored_live_gate())
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaisesRegex(RuntimeError,"TARGET_NOT_APPROVED"):
                target_for_cafe(m.SAGEONSAG_CAFE)

    def test_owner_pause_blocks_main_before_any_state_access(self):
        with patch.object(m, "GithubState") as state:
            self.assertEqual(m.main(), 0)
            state.assert_not_called()

    def test_pause_does_not_close_general_cafe_gate(self):
        base = {"DAANGN_CAFE_RESTORED":"true","DAANGN_CAFE_PUBLISH_ENABLED":"true",
            "DAANGN_CAFE_PARTNERS_PERMISSION_CONFIRMED":"true","DAANGN_PUBLISH_PAUSED":"false",
            "DAANGN_OFFICIAL_API_LINK_ENABLED":"true","COUPANG_PARTNER_SUBID":"",
            "DAANGN_CAFE_TARGET_URL":m.RESTORED_CAFE,"DAANGN_CAFE_BOARD_LABEL":"🔥 오늘의핫딜"}
        with patch.dict(os.environ,base,clear=True):
            self.assertTrue(restored_live_gate())

    def test_post_urls_accept_real_slug_and_reject_wrong_cafe(self):
        self.assertTrue(m.valid_post_url(POST,m.RESTORED_CAFE))
        self.assertTrue(m.valid_post_url(NEW,m.SAGEONSAG_CAFE))
        self.assertFalse(m.valid_post_url(POST,m.SAGEONSAG_CAFE))
        self.assertFalse(m.valid_post_url(m.SAGEONSAG_CAFE+"/posts/new",m.SAGEONSAG_CAFE))
        self.assertFalse(m.valid_post_url(NEW+"&redirect=evil",m.SAGEONSAG_CAFE))


if __name__ == "__main__":
    unittest.main()
