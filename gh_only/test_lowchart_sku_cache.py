import copy, os, unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from io import BytesIO
from hashlib import sha1
from gh_only.lowchart_shared_bundle import publish_bundle,recover_bundle
from gh_only.lowchart_sku_cache import recover_sku_bundle,observation_notice
from gh_only.test_lowchart_shared_bundle import (IDENTITY, PID,IID, TITLE, CDN,
    exact_history, photo_bytes, chart_bytes, SOURCE_ID)
from gh_only.default_deal_automation import enrich_deal
from gh_only.test_default_deal_automation import DEAL
from gh_only.lowchart_shared_reference import create_record
from gh_only.lowchart_denial_diagnostics import diagnose_denial
from gh_only.lowchart_product_photo import lookup_exact_item_photo

class SKUCacheTests(unittest.TestCase):
    def test_cross_source_original_media_and_ttl(self):
        blobs, manifests={},{}
        def writer(data,token):
            key=sha1(data).hexdigest()
            blobs[key]=data
            return key
        def record(sid,obj,token):
            manifests[sid]=copy.deepcopy(obj)
            return True
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            p=root/"original.jpg"; p.write_bytes(photo_bytes())
            c=root/"chart.png"; c.write_bytes(chart_bytes())
            self.assertTrue(publish_bundle(SOURCE_ID,IDENTITY,exact_history(),TITLE,CDN,p,c,
                token="fake",blob_writer=writer,manifest_writer=record))
            observed=(datetime.now(timezone.utc)-timedelta(hours=3)).isoformat()
            manifests[SOURCE_ID]["price_record"]["observed_at_utc"]=observed
            pointer={"schema":"lowchart-sku-index-v1","source_id":SOURCE_ID,
                     "product_id":PID,"item_id":IID,"observed_at_utc":observed}
            def read_bundle(*args,**kwargs):
                return recover_bundle(*args,**kwargs,reader=lambda sid,t:manifests.get(sid),
                    blob_reader=lambda meta,t:blobs.get(meta["git_blob_sha"]))
            kw=dict(token="fake",index_reader=lambda *a:(pointer,"sha"),bundle_reader=read_bundle)
            sid=SOURCE_ID+1
            self.assertIsNone(recover_sku_bundle(sid,IDENTITY,root,**kw))
            result=recover_sku_bundle(sid,IDENTITY,root,after_403=True,**kw)
            self.assertEqual(result["photo_path"].read_bytes(),p.read_bytes())
            self.assertEqual(result["chart_path"].read_bytes(),c.read_bytes())
            self.assertEqual(result["history"]["sku_cache_observed_at_utc"],observed)
            self.assertIsNone(result["history"]["reference_discount_vs_average_pct"])
            self.assertIsNone(create_record(sid,result["history"],TITLE))
            self.assertIn("로우차트 관측 자료",observation_notice(result))
            self.assertIsNone(recover_sku_bundle(sid,IDENTITY,root,after_403=True,
                now=datetime.now(timezone.utc)+timedelta(hours=4),**kw))
            self.assertIsNone(recover_sku_bundle(sid,{**IDENTITY,"item_id":"123456789"},root,after_403=True,**kw))
            with patch.dict(os.environ,{"JIRUM_LOWCHART_BUNDLE_ENABLED":"true","JIRUM_LOWCHART_CACHE_FIRST_ENABLED":"true","JIRUM_LOWCHART_SKU_CACHE_ENABLED":"true"}), \
                 patch("gh_only.lowchart_shared_bundle.recover_bundle",return_value=None), \
                 patch("gh_only.lowchart_sku_cache.recover_sku_bundle",side_effect=lambda *a,after_403=False:result if after_403 else None), \
                 patch("gh_only.default_deal_automation.lookup_exact_item_photo",return_value={"http_status":403,"status":"LOWCHART_IMAGE_PAGE_REQUEST_ERROR","retry_exhausted":True}), \
                 patch("gh_only.lowchart_price_reference._fetch_one_once") as price:
                row=enrich_deal({**DEAL,"source_message_id":sid,"sale_price_krw":20000},root,resolver=lambda _:IDENTITY,owner_tag="AF9668915")
                price.assert_not_called()
                self.assertEqual(row["caption"]["observed_average_krw"],34575)
                self.assertEqual(row["caption"]["approx_discount_vs_reference_pct"],40)
                self.assertFalse(row["observed_low_verified_for_deal"])
                self.assertIn("로우차트 관측 자료",observation_notice(row))

    def test_denial_diagnostic_and_retry_after(self):
        import gh_only.lowchart_denial_diagnostics as d
        e=HTTPError("https://www.lowchart.com/test",403,"Forbidden",
                    {"Retry-After":"120","Server":"test","Set-Cookie":"secret"},BytesIO(b"Access Denied"))
        with patch.object(d,"_cooldown_until",0), patch("builtins.print") as log:
            result=diagnose_denial(e,"photo")
            self.assertEqual(result["retry_after_seconds"],120)
            self.assertEqual(result["denial_category"],"access denied")
            self.assertNotIn("secret",str(log.call_args))
            self.assertGreater(d.cooldown_remaining(),0)
        with patch.dict(os.environ,{"JIRUM_LOWCHART_403_RETRY_ENABLED":"true"}), \
             patch("gh_only.lowchart_product_photo._lookup_exact_item_photo_once",return_value={"http_status":403,"retry_after_seconds":120}) as once:
            lookup_exact_item_photo(IDENTITY,TITLE,sleeper=lambda _:self.fail("must not retry before server deadline"))
            once.assert_called_once()

    def test_no_duplicate_price_after_exhausted_same_page(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"JIRUM_LOWCHART_BUNDLE_ENABLED":"true","JIRUM_LOWCHART_CACHE_FIRST_ENABLED":"true","JIRUM_LOWCHART_SKU_CACHE_ENABLED":"true","JIRUM_FALLCENT_SIMILAR_CURRENT_ENABLED":"false"}), \
             patch("gh_only.lowchart_shared_bundle.recover_bundle",return_value=None), \
             patch("gh_only.lowchart_sku_cache.recover_sku_bundle",return_value=None), \
             patch("gh_only.default_deal_automation.lookup_exact_item_photo",return_value={"http_status":403,"status":"LOWCHART_IMAGE_PAGE_REQUEST_ERROR","retry_exhausted":True}), \
             patch("gh_only.lowchart_price_reference._fetch_one_once") as price, \
             patch("gh_only.lowchart_shared_reference.maybe_share_or_recover",return_value=None):
            row=enrich_deal(DEAL,Path(tmp),resolver=lambda _:IDENTITY,fallcent_high_lookup=lambda *a:{})
            price.assert_not_called()
            self.assertEqual(row["image_http_status"],403)
            self.assertTrue(row["history"]["same_page_denial_reused"])
            self.assertFalse(row["telegram_404_sale_only"])
