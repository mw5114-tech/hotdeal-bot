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

    def test_naver_batch_parks_403_then_publishes_next(self):
        from gh_only import naver_blog_jirum as n
        from gh_only.test_naver_blog_jirum import state, deal, ConflictStore
        s=state()
        n.ingest(s,[deal(95496,minutes=1),deal(95497,minutes=1)])
        store=ConflictStore(initial=s,conflicts=0)
        order=[]
        def post(current,*,with_receipt=False):
            row,_=current.read()
            mid=row["pending"][0]["id"]
            order.append(mid)
            if mid==95496:
                raise d.DeferredLowchart(mid,IDENTITY)
            url="https://blog.naver.com/mw5114/224506999999"
            n.claim_before_publish(current,mid)
            n.checkpoint_published(current,mid,url)
            return {"source_id":mid,"url":url}
        with patch.dict("os.environ",{"JIRUM_LOWCHART_DEFERRED_ENABLED":"true","GITHUB_RUN_ID":"offline"}),patch("gh_only.naver_blog_jirum.publish_one",side_effect=post),patch("gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(n.publish_batch(store),0)
        self.assertEqual(order,[95496,95497])
        self.assertEqual(store.current[d.KEY][0]["id"],95496)
        self.assertIn("95497",store.current["published"])
        self.assertIsNone(store.current["in_flight"])
    def test_daangn_drain_parks_403_then_publishes_next_in_both_cafes(self):
        from gh_only import jirum_manual_queue as q
        from gh_only.test_jirum_manual_queue import baseline,deal,FakeStore
        for busan in ("false","true"):
            s,_,_=q.ingest(baseline(),[deal(94744),deal(94745)])
            store=FakeStore(s)
            order=[]
            def build(state):
                mid=state["pending"][0]["id"]
                order.append(mid)
                if mid==94744:
                    raise d.DeferredLowchart(mid,IDENTITY)
                return {"source_id":mid,"title":"상품 [30%할인]","busan_price_evidence":{"display_pct":30,"sale":7000,"reference":10000,"reference_source":"lowchart_public_history"}}
            with patch.dict("os.environ",{"JIRUM_LOWCHART_DEFERRED_ENABLED":"true","GITHUB_RUN_ID":"offline","DAANGN_BUSAN_CAFE_MODE":busan,"JIRUM_REQUIRE_FRESH_POST":"false"}),patch("gh_only.jirum_manual_queue.build_next",side_effect=build),patch("gh_only.jirum_manual_publisher.publish_one",return_value={"status":"POST_PUBLISHED_AND_FORMAT_VERIFIED","post_url":"https://cafe.daangn.com/f97o44/posts/offline","submit_attempted":True,"busan_members_only_verified_before_submit":True}) as publish:
                self.assertEqual(q.publish_pending(store,drain=True,clock=lambda:0),0)
            self.assertEqual(order,[94744,94745])
            self.assertEqual(store.value[d.KEY][0]["id"],94744)
            self.assertIn("94745",store.value["published"])
            self.assertIsNone(store.value["in_flight"])
            publish.assert_called_once()
    def test_initial_403_parks_without_separate_price_query(self):
        from pathlib import Path
        from gh_only.default_deal_automation import enrich_deal
        row={"source_message_id":1,"original_purchase_url":"https://www.coupang.com/vp/products/123456?itemId=654321","sale_price_krw":1000,"title":"테스트"}
        with patch.dict("os.environ",{"JIRUM_LOWCHART_DEFERRED_ENABLED":"true"}),patch("gh_only.default_deal_automation.lookup_exact_item_photo",return_value={"http_status":403,"retry_after_seconds":900}) as photo:
            price=unittest.mock.Mock(side_effect=AssertionError("no duplicate price"))
            with self.assertRaises(d.DeferredLowchart) as raised:
                enrich_deal(row,Path("."),resolver=lambda _:IDENTITY,history_fetch=price)
            self.assertEqual(raised.exception.retry_after,900)
            photo.assert_called_once()
            price.assert_not_called()
