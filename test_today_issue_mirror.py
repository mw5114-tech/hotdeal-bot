"""Synthetic tests: tests never contact Daangn, Naver or GitHub."""
import os
import shutil
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import datetime, timezone

from gh_only import today_issue_mirror as m

class MemoryIssueStore(m.Store):
    def __init__(self, receipts=None):
        self.data={"schema":1,"head":"Head1234","inflight":None,"receipts":receipts or []}
    def read(self):
        import copy
        return copy.deepcopy(self.data),"sha"
    def write(self,state,sha,message):
        m.validate_state(state)
        self.data=state


class CheckpointRecoveryTests(unittest.TestCase):
    URL = "https://blog.naver.com/mw5114/123456789"
    ID = "NewA1234"
    HEAD = "Head1234"

    @staticmethod
    def fail_http(code=409):
        from urllib.error import HTTPError
        return HTTPError("https://api.github.com/example", code, "test", {}, None)

    def claimed_store(self):
        store = MemoryIssueStore()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "12345"}):
            store.claim(self.ID, self.HEAD)
        return store

    def test_claim_retries_conflict_and_lost_response_without_second_claim(self):
        store = MemoryIssueStore()
        original = store.write
        calls = []

        def write(state, sha, message):
            calls.append(message)
            if len(calls) == 1:
                raise self.fail_http()
            original(state, sha, message)
            raise TimeoutError("lost response")

        with patch.dict(os.environ, {"GITHUB_RUN_ID": "12345"}), \
             patch.object(store, "write", side_effect=write), \
             patch.object(m.time, "sleep"):
            claim = store.claim(self.ID, self.HEAD)
        self.assertEqual(store.data["inflight"], claim)
        self.assertEqual(len(calls), 2)

    def test_checkpoint_retries_conflict_and_lost_response_exactly_once(self):
        store = self.claimed_store()
        original = store.write
        calls = []

        def write(state, sha, message):
            calls.append(message)
            if len(calls) == 1:
                raise self.fail_http()
            original(state, sha, message)
            raise TimeoutError("lost response")

        with patch.object(store, "write", side_effect=write), \
             patch.object(m.time, "sleep"):
            store.advance(self.ID, self.HEAD, url=self.URL)
        self.assertEqual(store.data["head"], self.ID)
        self.assertIsNone(store.data["inflight"])
        self.assertEqual(store.data["receipts"], [{"id": self.ID, "status": "PUBLISHED", "url": self.URL}])
        self.assertEqual(len(calls), 2)
        with self.assertRaisesRegex(RuntimeError, "ISSUE_STATE_HEAD_CHANGED"):
            store.advance(self.ID, self.HEAD, url=self.URL + "1")

    def test_checkpoint_does_not_retry_unrelated_state_or_permission_error(self):
        store = self.claimed_store()
        with patch.object(store, "write", side_effect=self.fail_http(401)) as write, \
             patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.error.HTTPError):
                store.advance(self.ID, self.HEAD, url=self.URL)
            write.assert_called_once()
            sleep.assert_not_called()
        self.assertIsNotNone(store.data["inflight"])

    def test_confirmed_receipt_survives_checkpoint_failure_and_recovers_without_publish(self):
        store = MemoryIssueStore()
        original_write = store.write
        attempts = []

        def confirmed_publish(browser, article, claim, **kwargs):
            claim()
            return self.URL

        def write(state, sha, message):
            if "checkpoint today issue" in message:
                attempts.append(message)
                raise self.fail_http(503)
            original_write(state, sha, message)

        with TemporaryDirectory() as folder, \
             patch.dict(os.environ, {"GITHUB_RUN_ID": "12345", "ISSUE_RECEIPT_DIR": folder}), \
             patch.object(m, "publish_article", side_effect=confirmed_publish) as publish, \
             patch.object(m.time, "sleep"):
            with patch.object(store, "write", side_effect=write):
                with self.assertRaises(m.error.HTTPError):
                    m.publish_and_checkpoint(store, None, {"title": "test"}, self.ID, self.HEAD)
            self.assertEqual(len(attempts), len(m.STATE_RETRY_DELAYS))
            publish.assert_called_once()
            self.assertTrue((Path(folder) / (self.ID + ".json")).is_file())
            self.assertIsNotNone(store.data["inflight"])
            self.assertEqual(store.data["receipts"], [])
            # Recover using the confirmed artifact after the transient outage ends.
            self.assertTrue(m.recover_confirmed_receipt(store, store.data, folder))
            publish.assert_called_once()
            self.assertEqual(store.data["head"], self.ID)
            self.assertIsNone(store.data["inflight"])
            self.assertEqual(store.data["receipts"], [{"id": self.ID, "status": "PUBLISHED", "url": self.URL}])
            self.assertFalse(m.recover_confirmed_receipt(store, store.data, folder))

    def test_missing_or_mismatched_receipt_never_clears_claim(self):
        store = self.claimed_store()
        original_state, _ = store.read()
        with TemporaryDirectory() as folder, \
             patch.dict(os.environ, {"ISSUE_RECEIPT_DIR": folder}):
            with self.assertRaisesRegex(RuntimeError, "MANUAL_REVIEW"):
                m.recover_confirmed_receipt(store, store.data, folder)
            m.record_confirmed_receipt({**store.data["inflight"], "run_id": "999"}, self.URL)
            with self.assertRaisesRegex(RuntimeError, "MANUAL_REVIEW"):
                m.recover_confirmed_receipt(store, store.data, folder)
            self.assertEqual(store.data, original_state)

    def test_receipt_run_id_is_read_only(self):
        store = self.claimed_store()
        with TemporaryDirectory() as folder, \
             patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(folder) / "output"),
                                    "GITHUB_RUN_ID": "67890"}), \
             patch.object(store, "write") as write:
            m.receipt_run_id(store)
            self.assertEqual((Path(folder) / "output").read_text(), "run_id=12345\n")
            write.assert_not_called()


class LogicTests(unittest.TestCase):
    def test_kst_publication_freshness(self):
        now=datetime(2026,12,18,9,30,tzinfo=timezone.utc)
        self.assertEqual(m.publication_day_verdict({"exact":["2026-12-18T01:00:00+09:00"]},now),"today")
        self.assertEqual(m.publication_day_verdict({"exact":["2026-12-17T23:59:59+09:00"]},now),"older")
        self.assertEqual(m.publication_day_verdict({"labels":["사직동","인증 31회","11분 전"]},now),"today")
        self.assertEqual(m.publication_day_verdict({"labels":["1일 전"]},now),"older")
        self.assertEqual(m.publication_day_verdict({"labels":["2026.12.17."]},now),"older")
        self.assertEqual(m.publication_day_verdict({"labels":["작성자"]},now),"unknown")
        after_midnight=datetime(2026,12,18,15,0,20,tzinfo=timezone.utc)
        self.assertEqual(m.publication_day_verdict({"labels":["방금 전"]},after_midnight),"unknown")
        self.assertEqual(m.publication_day_verdict({"exact":["2026-12-18T14:59:59Z"]},after_midnight),"older")
        self.assertEqual(m.publication_day_verdict({"exact":["2026-12-18T15:00:10Z"]},after_midnight),"today")
        self.assertEqual(m.publication_day_verdict({"labels":["10초 전"]},after_midnight),"today")
        self.assertEqual(m.publication_day_verdict({"labels":["1분 전"]},after_midnight),"older")

    def test_latest_window_discards_older_and_respects_remaining_slot(self):
        queue=[{"id":i} for i in ["OldA1234","OldB1234","NewA1234","NewB1234"]]
        store=MemoryIssueStore()
        discarded,selected=m.split_latest(queue,store.data,2)
        self.assertEqual([r["id"] for r in discarded],["OldA1234","OldB1234"])
        self.assertEqual([r["id"] for r in selected],["NewA1234","NewB1234"])
        discarded,selected=m.split_latest(queue,store.data,1)
        self.assertEqual([r["id"] for r in selected],["NewB1234"])

    def test_full_quota_discards_every_pending_without_editor(self):
        queue=[{"id":"NewA1234"},{"id":"NewB1234"}]
        store=MemoryIssueStore()
        with patch.object(m,"remaining_quota_slots",return_value=0), \
             patch.object(m,"read_article") as read,patch.object(m,"publish_article") as publish:
            m.run_newest_issues(store,None,None,queue,store.data)
        read.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(store.data["head"],"NewB1234")
        self.assertEqual([r["status"] for r in store.data["receipts"]],
                         ["SKIPPED_DAILY_QUOTA","SKIPPED_DAILY_QUOTA"])
        self.assertIsNone(store.data["inflight"])

    def test_normal_run_only_latest_two_and_never_restore_old_prefix(self):
        store=MemoryIssueStore()
        queue=[{"id":i} for i in ["OldA1234","OldB1234","NewA1234","NewB1234"]]
        def simulate_publish(browser,article,claim,**kw):
            claim()
            return "https://blog.naver.com/mw5114/123456789"
        with patch.object(m,"remaining_quota_slots",return_value=3), \
             patch.object(m,"read_article",return_value={"title":"test"}) as read, \
             patch.object(m,"download_images"), \
             patch.object(m,"publish_article",side_effect=simulate_publish) as publish:
            m.run_newest_issues(store,None,None,queue,store.data)
        self.assertEqual(publish.call_count,2)
        self.assertEqual([c.args[1]["id"] for c in read.call_args_list],["NewA1234","NewB1234"])
        self.assertEqual(store.data["head"],"NewB1234")
        self.assertEqual([r["status"] for r in store.data["receipts"]],
                         ["SKIPPED_NOT_LATEST","SKIPPED_NOT_LATEST","PUBLISHED","PUBLISHED"])

    def test_prior_day_and_unconfirmed_date_are_dropped_without_publication(self):
        store=MemoryIssueStore()
        queue=[{"id":"NewA1234"},{"id":"NewB1234"}]
        with patch.object(m,"remaining_quota_slots",return_value=2), \
             patch.object(m,"read_article",side_effect=[m.IssueDiscard("SKIPPED_OLD_KST_DAY"),
                    m.IssueDiscard("SKIPPED_UNVERIFIED_PUBLICATION_TIME")]), \
             patch.object(m,"publish_article") as publish:
            m.run_newest_issues(store,None,None,queue,store.data)
        publish.assert_not_called()
        self.assertEqual(store.data["head"],"NewB1234")
        self.assertEqual([r["status"] for r in store.data["receipts"]],
                         ["SKIPPED_OLD_KST_DAY","SKIPPED_UNVERIFIED_PUBLICATION_TIME"])

    def test_body_limits_classify_exact_reason_and_keep_inclusive_boundaries(self):
        def text_block(n):
            return {"kind":"text","text":"x"*n,"runs":[{"text":"x"*n}]}
        img={"kind":"image","url":"https://img.kr.gcp-karroter.net/community/community/x.webp"}
        for blocks,status in (
            ([img],"SKIPPED_BODY_EMPTY"),
            ([text_block(15001)],"SKIPPED_BODY_TOO_LONG"),
            ([text_block(1)]+[img]*13,"SKIPPED_TOO_MANY_IMAGES"),
        ):
            with self.subTest(status=status):
                with self.assertRaises(m.IssueDiscard) as caught:
                    m.validate_article({"title":"test","blocks":blocks})
                self.assertEqual(caught.exception.status,status)
        article={"title":"test","blocks":[text_block(15000)]+[img]*12}
        self.assertIs(m.validate_article(article),article)

    def test_body_limit_discards_only_invalid_row_without_retry(self):
        invalid={"title":"test","blocks":[{"kind":"text","text":"x"*15001,
                                          "runs":[{"text":"x"*15001}]}]}
        valid={"title":"test","blocks":[{"kind":"text","text":"ok","runs":[{"text":"ok"}]}]}
        queue=[{"id":"NewA1234"},{"id":"NewB1234"}]
        for invalid_index in (0,1):
            with self.subTest(invalid_index=invalid_index):
                store=MemoryIssueStore()
                invalid_id=queue[invalid_index]["id"]
                def read_source(page,row,**kw):
                    return m.validate_article(invalid if row["id"]==invalid_id else valid)
                def simulate_publish(browser,article,claim,**kw):
                    claim()
                    return "https://blog.naver.com/mw5114/123456789"
                with patch.object(m,"remaining_quota_slots",return_value=2), \
                     patch.object(m,"read_article",side_effect=read_source) as read, \
                     patch.object(m,"download_images") as download, \
                     patch.object(m,"publish_article",side_effect=simulate_publish) as publish:
                    m.run_newest_issues(store,None,None,queue,store.data)
                self.assertEqual(read.call_count,2)
                self.assertEqual(download.call_count,1)
                self.assertEqual(publish.call_count,1)
                self.assertEqual(store.data["head"],"NewB1234")
                self.assertIsNone(store.data["inflight"])
                self.assertEqual({r["id"]:r["status"] for r in store.data["receipts"]},
                                 {r["id"]:("SKIPPED_BODY_TOO_LONG" if r["id"]==invalid_id
                                           else "PUBLISHED") for r in queue})
                self.assertEqual(m.pending_rows(list(reversed(queue)),store.data["head"]),[])

    def test_non_limit_source_error_is_still_a_failure(self):
        store=MemoryIssueStore()
        with patch.object(m,"remaining_quota_slots",return_value=2), \
             patch.object(m,"read_article",side_effect=RuntimeError("ISSUE_SOURCE_TEXT_MISMATCH")), \
             patch.object(m,"publish_article") as publish:
            with self.assertRaisesRegex(RuntimeError,"ISSUE_SOURCE_TEXT_MISMATCH"):
                m.run_newest_issues(store,None,None,[{"id":"NewA1234"}],store.data)
        publish.assert_not_called()
        self.assertEqual(store.data["head"],"Head1234")
        self.assertEqual(store.data["receipts"],[])

    def test_discard_does_not_clear_uncertain_publication_or_receipt(self):
        receipt={"id":"NewA1234","status":"PUBLISHED","url":"https://blog.naver.com/mw5114/123456789"}
        store=MemoryIssueStore([receipt])
        store.discard_rows([{"id":"NewA1234"},{"id":"NewB1234"}],"Head1234","SKIPPED_DAILY_QUOTA")
        self.assertEqual(store.data["receipts"][0],receipt)
        store.claim("NewC1234","NewB1234")
        with self.assertRaisesRegex(RuntimeError,"CLAIMED"):
            store.discard_rows([{"id":"NewC1234"}],"NewB1234","SKIPPED_DAILY_QUOTA")

    def test_board_filters_and_oldest_first(self):
        rows = m.board_rows([
            {"href":"/f97o44/posts/old-pinned-Abcd1234","text":"오늘의 이슈\n·\n고정됨\n고정글"},
            {"href":"/f97o44/posts/newest-Efgh5678","text":"오늘의 이슈\n새글"},
            {"href":"/f97o44/posts/new-Ijkl9012","text":"오늘의 이슈\n새글"},
            {"href":"/f97o44/posts/head-Mnop3456","text":"오늘의 이슈\n기준"},
            {"href":"/f97o44/posts/hotdeal-Qrst7890","text":"🔥 오늘의 핫딜\n딜"},
        ])
        self.assertEqual([r["id"] for r in m.pending_rows(rows,"Mnop3456")],
                         ["Ijkl9012","Efgh5678"])
        self.assertEqual(m.pending_rows(rows,"Efgh5678"),[])
        with self.assertRaisesRegex(RuntimeError,"NO_BACKFILL"):
            m.pending_rows(rows,"Gone1234")

    def test_latest_test_one_shot_guard(self):
        import json
        with TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            marker = Path(directory) / "marker.txt"
            event.write_text(json.dumps({"head_commit":{"message":m.TEST_MESSAGE,"id":"fixed-sha"}}))
            marker.write_text(m.TEST_MESSAGE)
            env={"GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"push",
                 "GITHUB_REF":"refs/heads/main","GITHUB_RUN_ATTEMPT":"1",
                 "GITHUB_EVENT_PATH":str(event),"GITHUB_SHA":"fixed-sha"}
            with patch.dict(os.environ,env,clear=True),patch.object(m,"TEST_MARKER",str(marker)):
                self.assertTrue(m.authorized_latest_test())
                with patch.dict(os.environ,{"GITHUB_RUN_ATTEMPT":"2"}):
                    self.assertFalse(m.authorized_latest_test())
                marker.write_text("other")
                self.assertFalse(m.authorized_latest_test())

    def test_test_receipt_preserves_watermark_and_normal_skip(self):
        class MemoryStore(m.Store):
            def __init__(self):
                self.data={"schema":1,"head":"Abcd1234","inflight":None,"receipts":[]}
            def read(self):
                import copy
                return copy.deepcopy(self.data),"sha"
            def write(self,state,sha,message):
                m.validate_state(state)
                self.data=state
        store=MemoryStore()
        store.claim("Efgh5678","Abcd1234")
        store.finish_latest_test("Efgh5678","Abcd1234","https://blog.naver.com/mw5114/123456789")
        self.assertEqual(store.data["head"],"Abcd1234")
        self.assertTrue(m.published_receipt(store.data,"Efgh5678"))
        store.advance("Efgh5678","Abcd1234",already_published=True)
        self.assertEqual(store.data["head"],"Efgh5678")
        self.assertEqual(len(store.data["receipts"]),1)

    def test_url_allowlists(self):
        for url in ("https://evil.example/f97o44/posts/name-Abcd1234",
                    "https://cafe.daangn.com/elsewhere/posts/name-Abcd1234",
                    "https://cafe.daangn.com/f97o44/posts/name-Abcd1234?token=x"):
            with self.assertRaises(ValueError): m.post_id(url)
        self.assertEqual(m.post_id("/f97o44/posts/제목-Abcd1234"),"Abcd1234")
        for url in ("https://evil.example/x.webp",
                    "https://img.kr.gcp-karroter.net/other/x.png",
                    "http://img.kr.gcp-karroter.net/community/community/x.png"):
            with self.assertRaises(ValueError): m.image_url(url)

    def test_state_claim_fails_closed(self):
        s={"schema":1,"head":"Abcd1234","inflight":None,"receipts":[]}
        m.validate_state(s)
        s["inflight"]={"id":"Efgh5678","previous_head":"Wrong123"}
        with self.assertRaisesRegex(RuntimeError,"CLAIM"):
            m.validate_state(s)

    def test_exact_layout_and_rich_copy(self):
        article={"title":"제목","author":m.AUTHOR,"blocks":[
            {"kind":"text","text":"첫 문단 강조","runs":[{"text":"첫 문단 "},{"text":"강조","bold":True}]},
            {"kind":"image","url":"https://img.kr.gcp-karroter.net/community/community/abc.webp"},
            {"kind":"text","text":"다음 문단","runs":[{"text":"다음 문단"}]},
        ]}
        m.validate_article(article)
        self.assertEqual(m.rich_html(article["blocks"][0]),"<p>첫 문단 <strong>강조</strong></p>")
        caption={"kind":"text","text":"▲ 상품 사진","runs":[
            {"text":"▲ 상품 사진","font_size":11,"color":"#999999",
             "align":"center"}]}
        self.assertEqual(
            m.rich_html(caption),
            '<p style="text-align:center"><span style="font-size:11px;'
            'color:#999999">▲ 상품 사진</span></p>')
        # Non-allowlisted style values are dropped, never emitted raw.
        evil={"kind":"text","text":"x","runs":[
            {"text":"x","font_size":38,"color":"red;position:fixed"}]}
        self.assertEqual(m.rich_html(evil),"<p>x</p>")
        good=[{"kind":"text","text":"첫 문단 강조","bold":["강조"]},
              {"kind":"image","text":""},{"kind":"text","text":"다음 문단"}]
        m.verify_layout(article,good)
        with self.assertRaisesRegex(RuntimeError,"ORDER"):
            m.verify_layout(article,[good[1],good[0],good[2]])
        with self.assertRaisesRegex(RuntimeError,"ORDER"):
            m.verify_layout(article,[good[0],good[2]])
        with self.assertRaisesRegex(RuntimeError,"BOLD"):
            m.verify_layout(article,[{"kind":"text","text":"첫 문단 강조"},good[1],good[2]])
        article["blocks"][0]["runs"][0]["text"]="다른 글"
        with self.assertRaisesRegex(RuntimeError,"SOURCE_TEXT"):
            m.validate_article(article)

class BrowserFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.p=sync_playwright().start()
        kw={}
        if os.getenv("LOCAL_SYSTEM_CHROMIUM"):
            kw["executable_path"]=shutil.which("chromium")
        cls.browser=cls.p.chromium.launch(headless=True,**kw)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.p.stop()

    def setUp(self):
        self.page=self.browser.new_page()
        self.page.route("**/*",lambda route: route.abort())

    def tearDown(self):
        self.page.close()

    def test_observed_public_article_dom(self):
        self.page.set_content("""
        <nav aria-label="Breadcrumb"><a href="/f97o44/boards/오늘의-이슈-yPwmz22j">오늘의 이슈</a></nav>
        <main><div><div><span class="t4-bold text-fg-neutral truncate">부산정보통</span></div>
        <div><h1>이슈 테스트 제목</h1><div></div><div>
        <div class="article-body"><span>첫 문단 </span><span><strong>강조</strong></span></div>
        <button class="media-display-container"><img alt="Post image 1" class="media-display-element"
        src="https://img.kr.gcp-karroter.net/community/community/example.webp"></button>
        <div class="article-body"><span>다음 문단</span></div></div></div>
        <div>댓글은 가져오면 안 됨</div></div></main>""")
        article=self.page.evaluate(m.ARTICLE_JS)
        m.validate_article(article)
        self.assertEqual(article["author"],m.AUTHOR)
        self.assertEqual([b["kind"] for b in article["blocks"]],["text","image","text"])
        self.assertEqual(article["blocks"][0]["text"],"첫 문단 강조")
        self.assertTrue(article["blocks"][0]["runs"][1]["bold"])

    def test_publication_timestamp_dom_scope(self):
        self.page.set_content("""
        <meta property="article:published_time" content="2026-12-18T09:01:00+09:00">
        <main><div><div><span>부산정보통</span><span>11분 전</span></div>
        <div><h1>테스트</h1><div class="article-body">본문</div></div>
        <div><time datetime="2025-01-01">댓글 날짜</time></div>
        </div></main>""")
        proof=self.page.evaluate(m.PUBLICATION_TIME_JS)
        self.assertEqual(proof["exact"],["2026-12-18T09:01:00+09:00"])
        self.assertIn("11분 전",proof["labels"])
        self.assertNotIn("댓글 날짜",proof["labels"])

    def test_publish_category_and_public_gate(self):
        self.page.set_content("""
        <div><span>카테고리</span><button id="selector">핫딜</button></div>
        <div id="options" hidden><button id="issue">오늘의 이슈</button></div>
        <label><input type="radio" name="scope">전체 공개</label>
        <label><input type="radio" name="scope" checked>비공개</label>
        <script>
        document.querySelector('#selector').onclick=()=>document.querySelector('#options').hidden=false;
        document.querySelector('#issue').onclick=()=>{document.querySelector('#selector').textContent='오늘의 이슈';document.querySelector('#options').hidden=true;};
        </script>""")
        m.pick_exact_category(self.page,self.page)
        m.require_public_visibility(self.page)
        self.assertEqual(self.page.locator("#selector").inner_text(),m.CATEGORY)
        self.assertTrue(self.page.get_by_role("radio",name="전체 공개").is_checked())

    def test_category_missing_fails_closed(self):
        self.page.set_content('<div><span>카테고리</span><button>핫딜</button></div>')
        with self.assertRaisesRegex(RuntimeError,"OPTION_NOT_UNIQUE"):
            m.pick_exact_category(self.page,self.page)

    def test_editor_layout_detects_reordered_images(self):
        self.page.set_content("""
        <div class="se-component se-documentTitle">제목</div>
        <div class="se-component se-text"><p class="se-text-paragraph">첫 문단 <strong>강조</strong></p></div>
        <div class="se-component se-image"><div class="se-section-image"></div></div>
        <div class="se-component se-text"><p class="se-text-paragraph">다음 문단</p></div>""")
        observed=self.page.evaluate(m.EDITOR_JS)
        self.assertEqual([b["kind"] for b in observed],["text","image","text"])
        self.assertEqual(observed[0]["text"],"첫 문단 강조")
        self.assertIn("강조",observed[0]["bold"])

if __name__=="__main__":
    unittest.main()


class LinkCardPublishSafetyTests(unittest.TestCase):
    HREF = "https://link.coupang.com/a/abc123"

    def article(self):
        return {"title": "핫딜", "author": m.AUTHOR, "blocks": [
            {"kind": "text", "text": "본문",
             "runs": [{"text": "본문"}]},
            {"kind": "text", "text": self.HREF,
             "runs": [{"text": self.HREF, "href": self.HREF}]},
            {"kind": "link_card", "href": self.HREF},
        ]}

    def test_duplicate_typed_url_tolerated(self):
        # Card rendered + typed URL paragraph left behind (duplicate
        # accepted per kim 2026-12-31) must not block the publish.
        observed = [
            {"kind": "text", "text": "본문\n" + self.HREF,
             "links": [self.HREF], "bold": []},
            {"kind": "text", "text": self.HREF,
             "links": [self.HREF], "bold": []},
            {"kind": "link_card", "text": "", "links": [self.HREF]},
        ]
        m.verify_layout(self.article(), observed)

    def test_truncated_typed_url_tolerated(self):
        observed = [
            {"kind": "text",
             "text": "본문\n" + self.HREF + "\n" + self.HREF[:-1],
             "links": [self.HREF], "bold": []},
            {"kind": "link_card", "text": "", "links": [self.HREF]},
        ]
        m.verify_layout(self.article(), observed)

    def test_card_dropped_tolerated(self):
        observed = [
            {"kind": "text", "text": "본문\n" + self.HREF,
             "links": [self.HREF], "bold": []},
        ]
        m.verify_layout(self.article(), observed)

    def test_insert_link_card_never_raises(self):
        try:
            from gh_only.naver_blog_deal_publisher import (
                insert_link_card)
        except ModuleNotFoundError:
            self.skipTest("publisher deps unavailable locally")

        class Boom:
            def press(self, *a, **k):
                raise RuntimeError("keyboard gone")

            def type(self, *a, **k):
                raise RuntimeError("keyboard gone")

        class Page:
            keyboard = Boom()

            def wait_for_timeout(self, ms):
                pass

        class Locator:
            def all_inner_texts(self):
                return [LinkCardPublishSafetyTests.HREF]

            @property
            def last(self):
                return self

            def count(self):
                return 1

            def inner_text(self):
                return ""

        class Frame:
            def locator(self, sel):
                return Locator()

            def evaluate(self, js, arg=None):
                if "se-oglink" in js or "oglink" in js:
                    return {"cards": 0, "hrefs": []}
                return [0, 1]

        self.assertFalse(
            insert_link_card(Page(), Frame(), self.HREF))
