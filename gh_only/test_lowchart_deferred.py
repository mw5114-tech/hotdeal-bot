import copy, unittest
from unittest.mock import patch
from gh_only import lowchart_deferred as d

IDENTITY={"status":"EXACT_ITEM_IDENTIFIED","url_kind":"coupang_product","product_id":"123456","item_id":"654321"}
class Store:
    def __init__(self):
        self.s={"last_scanned_id":3,"pending":[{"id":1,"posted_at_utc":"2026-12-07T00:00:00+00:00"},{"id":2}],"in_flight":None,"published":{}}
    def read(self): return copy.deepcopy(self.s),"sha"
    def write(self,s,sha,msg):
        d.validate(s)
        self.s=copy.deepcopy(s)
class DeferredTests(unittest.TestCase):
    def test_newer_head_unblocked_and_only_one_direct_retry(self):
        s=Store()
        d.park_head(s,d.DeferredLowchart(1,IDENTITY),now=1000,sleeper=lambda _:None)
        self.assertEqual([r["id"] for r in s.s["pending"]],[2])
        self.assertEqual(s.s[d.KEY][0][d.MARK]["not_before"],1300)
        fresh=lambda r:True
        expire=lambda state,row:self.fail("unexpected expiry")
        self.assertFalse(d.promote(s.s,fresh=fresh,expire_row=expire,max_pending=40,now=1299,probe=lambda _:False))
        self.assertTrue(d.promote(s.s,fresh=fresh,expire_row=expire,max_pending=40,now=1300,probe=lambda _:False))
        previous=d.reserve_retry(s,s.s,now=1300,sleeper=lambda _:None)
        self.assertEqual(previous["pending"][0][d.MARK]["phase"],"retry")
        self.assertEqual(s.s["pending"][0][d.MARK]["phase"],"cache")
        d.park_head(s,d.DeferredLowchart(1,IDENTITY),now=1350,sleeper=lambda _:None)
        self.assertFalse(d.promote(s.s,fresh=fresh,expire_row=expire,max_pending=40,now=1900,probe=lambda _:False))
        self.assertTrue(d.promote(s.s,fresh=fresh,expire_row=expire,max_pending=40,now=1900,probe=lambda _:True))
        self.assertEqual(s.s["pending"][0][d.MARK]["phase"],"cache")
    def test_retry_after_and_expiry(self):
        s=Store()
        d.park_head(s,d.DeferredLowchart(1,IDENTITY,600),now=1000,sleeper=lambda _:None)
        self.assertEqual(s.s[d.KEY][0][d.MARK]["not_before"],1600)
        self.assertTrue(d.promote(s.s,fresh=lambda _:False,expire_row=lambda state,row:state.setdefault("skipped",{}).update({str(row["id"]):{}}),max_pending=40,now=1600,probe=lambda _:self.fail("stale must not probe")))
        self.assertIn("1",s.s["skipped"])
        self.assertEqual(s.s[d.KEY],[])
    def test_cache_only_never_calls_direct_provider(self):
        from pathlib import Path
        from gh_only.default_deal_automation import enrich_deal
        row={"source_message_id":1,"lowchart_retry":{"phase":"cache","identity":IDENTITY},"sale_price_krw":1000}
        with patch.dict("os.environ",{"JIRUM_LOWCHART_DEFERRED_ENABLED":"true"}),patch("gh_only.default_deal_automation.lookup_exact_item_photo") as lookup:
            with self.assertRaises(d.DeferredLowchart):
                enrich_deal(row,Path("."))
            lookup.assert_not_called()
    def test_duplicate_park_rejected(self):
        s=Store()
        d.park_head(s,d.DeferredLowchart(1,IDENTITY),now=1000,sleeper=lambda _:None)
        with self.assertRaises(RuntimeError):
            d.park_head(s,d.DeferredLowchart(1,IDENTITY),now=1000,sleeper=lambda _:None)
    def test_timer_only_first_phase(self):
        s=Store()
        with patch.dict("os.environ",{"GITHUB_RUN_ID":"abc"}):
            d.park_head(s,d.DeferredLowchart(1,IDENTITY),now=1796601700,sleeper=lambda _:None)
        # Explicit absolute timestamp for deterministic wakeup test.
        s.s[d.KEY][0]["posted_at_utc"]="2030-01-01T00:00:00+00:00"
        self.assertEqual(d.wakeups(s.s,"abc"),[1796602000])
        self.assertEqual(d.wakeups(s.s,"other"),[])
        s.s[d.KEY][0][d.MARK]["phase"]="cache"
        self.assertEqual(d.wakeups(s.s,"abc"),[])
