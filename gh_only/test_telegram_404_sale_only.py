import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from gh_only.default_deal_automation import enrich_deal
from gh_only.telegram_source_photo import eligible_404_draft, fetch_404_source_photo
from gh_only.jirum_manual_queue import validate_draft, permanent_lowchart_failure, busan_discount_eligible
from gh_only.naver_blog_format import build_blocks, validate_blocks, validate_price_presentation
from gh_only.test_default_deal_automation import DEAL, IDENTITY

class Telegram404Tests(unittest.TestCase):
    def test_404_sale_only_both_publishers(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"JIRUM_IMAGE_SOURCE":"lowchart","JIRUM_LOWCHART_BUNDLE_ENABLED":"false","JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED":"true","COUPANG_PARTNER_SUBID":"","COUPANG_PARTNER_LPTAG":"AF9668915"}):
            folder=Path(d)
            name=f"jirum_{DEAL['source_message_id']}_telegram_source_photo.jpg"
            (folder/name).write_bytes(b"x"*2000)
            with patch("gh_only.default_deal_automation.lookup_exact_item_photo",return_value={"status":"LOWCHART_ITEM_PAGE_NOT_FOUND","http_status":404}), patch("gh_only.telegram_source_photo.fetch_404_source_photo",return_value={"status":"IMAGE_SAVED","saved_name":name,"image_source":"telegram_attached_photo","source_title":DEAL["title"],"bytes":2000}):
                draft=enrich_deal(DEAL,folder,resolver=lambda _:IDENTITY,history_fetch=lambda *a:{"http_status":404,"reason":"HTTP_ERROR"},owner_tag="AF9668915",fallcent_high_lookup=lambda *a:self.fail("Fallcent called"),fallcent_similar_current_lookup=lambda *a:self.fail("Fallcent called"))
            self.assertTrue(eligible_404_draft(draft))
            self.assertFalse(eligible_404_draft({**draft,"image_http_status":403}))
            self.assertFalse(eligible_404_draft({**draft,"caption":{**draft["caption"],"comparison_reference_price_krw":10000}}))
            self.assertEqual(draft["fallcent_similar_price_lookup"]["status"],"NOT_ATTEMPTED")
            self.assertNotIn("평소 판매가",draft["caption"]["caption"])
            (folder/"drafts.json").write_text(json.dumps({"schema":"github-jirum-default-price-photo-affsdp-draft-v2","drafts":[draft]}))
            self.assertIsNone(permanent_lowchart_failure(folder))
            article=validate_draft(folder,DEAL["source_message_id"])
            self.assertIsNone(article["chart_identity"])
            self.assertFalse(busan_discount_eligible(article))
            self.assertNotIn("평소 판매가",article["body"])
            link="https://link.coupang.com/a/test123"
            blocks=build_blocks(draft,{**article,"candidate_url":link},DEAL)
            validate_blocks(blocks,link)
            validate_price_presentation(blocks,draft)
            self.assertFalse(any(b.get("kind") in ("reference","source_basis","price_chart") for b in blocks))
    def test_403_and_410_never_use_telegram(self):
        for code in (403,410):
            with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"JIRUM_LOWCHART_BUNDLE_ENABLED":"true","JIRUM_LOWCHART_CACHE_FIRST_ENABLED":"false","JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED":"false"}), patch("gh_only.lowchart_shared_bundle.recover_bundle",return_value=None), patch("gh_only.default_deal_automation.lookup_exact_item_photo",return_value={"status":"LOWCHART_IMAGE_PAGE_REQUEST_ERROR" if code==403 else "LOWCHART_ITEM_PAGE_NOT_FOUND","http_status":code}), patch("gh_only.telegram_source_photo.fetch_404_source_photo") as source:
                draft=enrich_deal(DEAL,Path(d),resolver=lambda _:IDENTITY,history_fetch=lambda *a:{"http_status":code},fallcent_high_lookup=lambda *a:{})
                source.assert_not_called()
                self.assertFalse(draft["telegram_404_sale_only"])
    def test_exact_source_link_price_binding(self):
        source={**DEAL,"image_provenance":"telegram_attached_photo","image_url_candidate":"https://cdn4.telesco.pe/file/photo.jpg"}
        with tempfile.TemporaryDirectory() as d, patch("gh_only.jirum_manual_queue.fetch_exact_source_post",return_value={**source,"sale_price_krw":1}), patch("gh_only.telegram_source_photo.download_source_photo") as download:
            self.assertEqual(fetch_404_source_photo(DEAL,Path(d))["status"],"TELEGRAM_SOURCE_MISMATCH")
            download.assert_not_called()
