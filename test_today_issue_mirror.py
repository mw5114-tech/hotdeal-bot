"""Synthetic tests: tests never contact Daangn, Naver or GitHub."""
import os
import shutil
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from gh_only import today_issue_mirror as m

class LogicTests(unittest.TestCase):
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
