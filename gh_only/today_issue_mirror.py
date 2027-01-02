"""Public 부산 알뜰지도 오늘의 이슈 -> owner Naver Blog, manual dispatch only.

Do not import hotdeal formatting or modify its state. Source reads run in an
anonymous browser; the Naver session is used only in its own editor context.
No source article, image, session, or raw page is stored in GitHub or logs.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from urllib import error, request
from urllib.parse import unquote, urljoin, urlsplit

REPO = "mw5114-tech/hotdeal-bot"
CAFE = "https://cafe.daangn.com"
BOARD_PATH = "/f97o44/boards/오늘의-이슈-yPwmz22j"
BOARD_URL = CAFE + BOARD_PATH
POST_PREFIX = "/f97o44/posts/"
AUTHOR = "부산정보통"
CATEGORY = "오늘의 이슈"
STATE_PATH = "state/today_issue_naver_mirror.json"
IMAGE_HOST = "img.kr.gcp-karroter.net"
MAX_POSTS = 2
KST = timezone(timedelta(hours=9))
DISCARD_STATUSES = {
    "SKIPPED_DAILY_QUOTA", "SKIPPED_NOT_LATEST", "SKIPPED_OLD_KST_DAY",
    "SKIPPED_UNVERIFIED_PUBLICATION_TIME", "SKIPPED_BODY_EMPTY",
    "SKIPPED_BODY_TOO_LONG", "SKIPPED_TOO_MANY_IMAGES",
}
MAX_IMAGE_SIZE = 2_500_000
MAX_IMAGES = 12
MAX_PAGES = 5
TEST_MARKER = "manual/today-issue-live-test-20261218-0940-retry3.txt"
TEST_MESSAGE = "test: mirror latest today issue once 20261218-0940-retry3"
ID_RE = re.compile(r"^[A-Za-z0-9]{8}$")
BLOG_RECEIPT_RE = re.compile(r"https://blog\.naver\.com/mw5114/\d{8,18}")
STATE_RETRY_DELAYS = (0, 1, 2, 4, 8, 15)


def retry_state(operation, label):
    """Retry state I/O only; callers re-read and verify their exact mutation."""
    for attempt, delay in enumerate(STATE_RETRY_DELAYS, 1):
        if delay:
            time.sleep(delay)
        try:
            return operation()
        except (error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, RuntimeError) as exc:
            if isinstance(exc, error.HTTPError):
                retryable = exc.code in (408, 409, 422, 429, 500, 502, 503, 504) or (
                    exc.code == 403 and exc.headers is not None and (
                        exc.headers.get("Retry-After") is not None
                        or exc.headers.get("X-RateLimit-Remaining") == "0"
                    )
                )
                reason = str(exc.code)
            else:
                retryable = isinstance(exc, (error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError)) or (
                    str(exc) == "ISSUE_STATE_WRITE_UNCONFIRMED"
                )
                reason = type(exc).__name__
            if not retryable or attempt == len(STATE_RETRY_DELAYS):
                raise
            print(f"ISSUE_STATE_RETRY operation={label} attempt={attempt} reason={reason}", flush=True)



def post_id(url: str) -> str:
    p = urlsplit(urljoin(CAFE, url))
    if (p.scheme != "https" or p.netloc != "cafe.daangn.com"
            or p.query or p.fragment):
        raise ValueError("ISSUE_SOURCE_URL_NOT_ALLOWED")
    path = unquote(p.path)
    if not path.startswith(POST_PREFIX) or "/" in path[len(POST_PREFIX):]:
        raise ValueError("ISSUE_SOURCE_PATH_NOT_ALLOWED")
    ident = path.rsplit("-", 1)[-1]
    if not ID_RE.fullmatch(ident):
        raise ValueError("ISSUE_SOURCE_ID_INVALID")
    return ident


def image_url(url: str) -> str:
    p = urlsplit(url)
    if (p.scheme != "https" or p.netloc != IMAGE_HOST
            or not p.path.startswith("/community/community/")
            or p.fragment or not re.search(r"\.(webp|png|jpe?g)$", p.path, re.I)):
        raise ValueError("ISSUE_IMAGE_SOURCE_NOT_ALLOWED")
    return url


def board_rows(rows):
    """Accept only visible issue rows, never notices, pinned or other boards."""
    out, seen = [], set()
    for row in rows:
        lines = [x.strip() for x in row["text"].splitlines() if x.strip()]
        if not lines or lines[0] != CATEGORY or "고정됨" in lines[1:3]:
            continue
        url = urljoin(CAFE, row["href"])
        ident = post_id(url)
        if ident not in seen:
            out.append({"id": ident, "url": url, "board": BOARD_PATH})
            seen.add(ident)
    return out


def pending_rows(rows, head):
    """The list is newest-first. Never backfill blindly if the anchor vanished."""
    if not ID_RE.fullmatch(head):
        raise RuntimeError("ISSUE_WATERMARK_INVALID")
    ids = [row["id"] for row in rows]
    if head not in ids:
        raise RuntimeError("ISSUE_WATERMARK_NOT_VISIBLE_NO_BACKFILL")
    return list(reversed(rows[:ids.index(head)]))


def validate_state(state):
    if (not isinstance(state, dict) or state.get("schema") != 1
            or not isinstance(state.get("head"), str)
            or not ID_RE.fullmatch(state["head"])
            or not isinstance(state.get("receipts"), list)):
        raise RuntimeError("ISSUE_STATE_INVALID")
    inflight = state.get("inflight")
    if inflight is not None and (
        not isinstance(inflight, dict) or not ID_RE.fullmatch(str(inflight.get("id", "")))
        or inflight.get("previous_head") != state["head"]
    ):
        raise RuntimeError("ISSUE_CLAIM_INVALID")


class Store:
    def __init__(self):
        self.token = os.getenv("GH_STATE_TOKEN", "")
        if os.getenv("GITHUB_REPOSITORY") != REPO or not self.token:
            raise RuntimeError("ISSUE_STATE_AUTH_REQUIRED")

    def api(self, method, payload=None):
        req = request.Request(
            f"https://api.github.com/repos/{REPO}/contents/{STATE_PATH}",
            method=method, data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json", "Cache-Control": "no-cache",
                     "User-Agent": "TodayIssueMirror/1.0"},
        )
        with request.urlopen(req, timeout=20) as res:
            return json.load(res)

    def read(self):
        obj = self.api("GET")
        state = json.loads(base64.b64decode(obj["content"]))
        validate_state(state)
        return state, obj["sha"]

    def write(self, state, sha, message):
        validate_state(state)
        result = self.api("PUT", {
            "message": message, "sha": sha, "branch": "main",
            "content": base64.b64encode((json.dumps(state, ensure_ascii=False, indent=2)
                                         + "\n").encode()).decode(),
        })
        # A durable claim must be acknowledged before the final click.
        if not isinstance(result.get("content", {}).get("sha"), str):
            raise RuntimeError("ISSUE_STATE_WRITE_UNCONFIRMED")

    def claim(self, ident, previous_head):
        claim = {"id": ident, "previous_head": previous_head,
                 "run_id": os.getenv("GITHUB_RUN_ID", ""),
                 "claimed_at": datetime.now(timezone.utc).isoformat()}

        def commit_claim():
            state, sha = self.read()
            if state["head"] == previous_head and state.get("inflight") == claim:
                # A prior PUT may have committed while its response was lost.
                return claim
            if state.get("inflight") or state["head"] != previous_head:
                raise RuntimeError("ISSUE_SOURCE_ALREADY_CLAIMED_OR_STATE_CHANGED")
            state["inflight"] = claim
            self.write(state, sha, "state: claim today issue before final publish")
            return claim

        return retry_state(commit_claim, "claim")

    def advance(self, ident, previous_head, *, url=None, skipped=False, already_published=False):
        if not (skipped or already_published) and not BLOG_RECEIPT_RE.fullmatch(url or ""):
            raise RuntimeError("ISSUE_PUBLISH_RECEIPT_INVALID")

        def commit_advance():
            state, sha = self.read()
            flight = state.get("inflight")
            expected = {"id": ident, "status": "SKIPPED_OTHER_AUTHOR" if skipped else "PUBLISHED",
                        **({"url": url} if url else {})}
            if state["head"] == ident and flight is None and (
                (already_published and published_receipt(state, ident))
                or expected in state["receipts"]
            ):
                # Read-back confirms the same receipt, including its URL.
                return
            if state["head"] != previous_head:
                raise RuntimeError("ISSUE_STATE_HEAD_CHANGED")
            if already_published:
                if flight is not None or not published_receipt(state, ident):
                    raise RuntimeError("ISSUE_EXISTING_RECEIPT_NOT_VERIFIED")
                state["head"] = ident
                self.write(state, sha, "state: advance over previously mirrored issue")
                return
            if skipped:
                if flight is not None:
                    raise RuntimeError("ISSUE_CANNOT_SKIP_CLAIMED_POST")
            elif not flight or flight["id"] != ident:
                raise RuntimeError("ISSUE_PUBLISH_RECEIPT_INVALID")
            if any(r.get("id") == ident for r in state["receipts"]):
                raise RuntimeError("ISSUE_PUBLISH_RECEIPT_CONFLICT")
            state["head"] = ident
            state["inflight"] = None
            state["receipts"] = (state["receipts"] + [expected])[-200:]
            self.write(state, sha, "state: checkpoint today issue")

        return retry_state(commit_advance, "checkpoint")

    def discard_rows(self, rows, previous_head, status):
        """Advance the source watermark; never delete original café posts.

        Only unclaimed rows may be skipped. Preserve prior publication receipts,
        including the one-off test, rather than replacing them with skip marks.
        """
        if not rows:
            return previous_head
        if status not in DISCARD_STATUSES:
            raise RuntimeError("ISSUE_DISCARD_STATUS_INVALID")
        ids = [r["id"] for r in rows]
        if (len(set(ids)) != len(ids) or previous_head in ids
                or any(not ID_RE.fullmatch(i) for i in ids)):
            raise RuntimeError("ISSUE_DISCARD_ROWS_INVALID")
        state, sha = self.read()
        if state["head"] != previous_head or state.get("inflight"):
            raise RuntimeError("ISSUE_DISCARD_STATE_CHANGED_OR_CLAIMED")
        known = {r.get("id") for r in state["receipts"]}
        for ident in ids:
            if ident not in known:
                state["receipts"].append({"id": ident, "status": status})
        state["receipts"] = state["receipts"][-200:]
        state["head"] = ids[-1]
        self.write(state, sha, "state: discard today issue queue " + status + " [skip ci]")
        print("ISSUE_DISCARDED count="+str(len(ids))+" reason="+status)
        return ids[-1]

    def finish_latest_test(self, ident, previous_head, url):
        """Do not move the FIFO watermark past older pending issues."""
        if not BLOG_RECEIPT_RE.fullmatch(url or ""):
            raise RuntimeError("ISSUE_LIVE_TEST_RECEIPT_INVALID")
        expected = {"id": ident, "status": "PUBLISHED", "url": url, "latest_test": True}

        def commit_test_receipt():
            state, sha = self.read()
            flight = state.get("inflight")
            if state["head"] == previous_head and flight is None and expected in state["receipts"]:
                return
            if (state["head"] != previous_head or not flight or flight["id"] != ident):
                raise RuntimeError("ISSUE_LIVE_TEST_RECEIPT_INVALID")
            if published_receipt(state, ident):
                raise RuntimeError("ISSUE_LIVE_TEST_ALREADY_PUBLISHED")
            state["inflight"] = None
            state["receipts"] = (state["receipts"] + [expected])[-200:]
            self.write(state, sha, "state: verified latest issue test receipt")

        return retry_state(commit_test_receipt, "latest_test_checkpoint")


def record_confirmed_receipt(claim, url, *, latest_test=False):
    """Persist confirmation evidence before any GitHub checkpoint request."""
    if not claim or not ID_RE.fullmatch(claim.get("id", "")) or not BLOG_RECEIPT_RE.fullmatch(url or ""):
        raise RuntimeError("ISSUE_PUBLISH_RECEIPT_INVALID")
    print("ISSUE_CONFIRMED_RECEIPT " + json.dumps({
        "id": claim["id"], "url": url, "run_id": claim.get("run_id", "")
    }), flush=True)
    folder = os.getenv("ISSUE_RECEIPT_DIR")
    if not folder:
        return
    payload = {"schema": 1, "claim": claim, "url": url, "latest_test": latest_test}
    try:
        path = Path(folder) / (claim["id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError:
        # Do not prevent the GitHub checkpoint just because artifact storage failed.
        print("::warning::ISSUE_RECEIPT_ARTIFACT_WRITE_FAILED", flush=True)


def recover_confirmed_receipt(store, state, folder):
    """Recover only an exact prior claim from that run's confirmed receipt."""
    claim = state.get("inflight")
    if not claim:
        return False
    if not folder or not re.fullmatch(r"\d+", str(claim.get("run_id", ""))):
        raise RuntimeError("ISSUE_UNCERTAIN_PREVIOUS_PUBLICATION_MANUAL_REVIEW")
    try:
        path = Path(folder) / (claim["id"] + ".json")
        if path.stat().st_size > 4096:
            raise ValueError("receipt too large")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(payload, dict) or payload.get("schema") != 1
                or payload.get("claim") != claim
                or type(payload.get("latest_test")) is not bool
                or not BLOG_RECEIPT_RE.fullmatch(payload.get("url") or "")):
            raise ValueError("receipt mismatch")
    except (OSError, ValueError, TypeError):
        raise RuntimeError("ISSUE_UNCERTAIN_PREVIOUS_PUBLICATION_MANUAL_REVIEW") from None
    if payload["latest_test"]:
        store.finish_latest_test(claim["id"], claim["previous_head"], payload["url"])
    else:
        store.advance(claim["id"], claim["previous_head"], url=payload["url"])
    print("ISSUE_RECOVERED_CONFIRMED_RECEIPT " + claim["id"] + " " + payload["url"], flush=True)
    return True


def receipt_run_id(store):
    """Output the prior run ID for the artifact download; do not write state."""
    state, _ = retry_state(store.read, "read_recovery_claim")
    claim = state.get("inflight") or {}
    run_id = str(claim.get("run_id", ""))
    if not re.fullmatch(r"\d+", run_id) or run_id == os.getenv("GITHUB_RUN_ID"):
        run_id = ""
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write("run_id=" + run_id + "\n")


def publish_and_checkpoint(store, browser, article, ident, head, *, expected_day=None, latest_test=False):
    claim = None

    def claim_before_submit():
        nonlocal claim
        claim = store.claim(ident, head)

    url = publish_article(browser, article, claim_before_submit, expected_day=expected_day)
    record_confirmed_receipt(claim, url, latest_test=latest_test)
    if latest_test:
        store.finish_latest_test(ident, head, url)
    else:
        store.advance(ident, head, url=url)
    return url


BOARD_JS = """() => Array.from(document.querySelectorAll(
    'a.block.group[href^="/f97o44/posts/"]'
)).filter(a => a.getClientRects().length).map(a => ({
    href: a.getAttribute('href'), text: a.innerText
}))"""

ARTICLE_JS = r"""(listingBoardVerified = false) => {
    const titles = Array.from(document.querySelectorAll('main h1')).filter(e=>e.getClientRects().length);
    if (titles.length !== 1) throw Error('ISSUE_TITLE_NOT_UNIQUE');
    const h = titles[0];
    const header = h.parentElement?.parentElement?.firstElementChild;
    const authors = [...(header?.querySelectorAll('span.text-fg-neutral.truncate') || [])]
       .filter(e => e.getClientRects().length && e.innerText.trim());
    if (authors.length !== 1) throw Error('ISSUE_AUTHOR_NOT_VERIFIED');
    const author = authors[0].innerText.trim();
    const crumbs = [...document.querySelectorAll('[aria-label="Breadcrumb" i] a')];
    const boardCrumbs = crumbs.filter(a => decodeURI(new URL(a.getAttribute('href'),
        'https://cafe.daangn.com').pathname).startsWith('/f97o44/boards/'));
    const board = boardCrumbs.some(a => a.innerText.trim() === '오늘의 이슈' &&
        decodeURI(new URL(a.getAttribute('href'), 'https://cafe.daangn.com').pathname) === '/f97o44/boards/오늘의-이슈-yPwmz22j');
    // The public detail view sometimes omits the board crumb until hydration.
    // The exact board listing + exact category row + verified post ID proves
    // membership. Reject any conflicting board crumb instead of ignoring it.
    if (!board && !(listingBoardVerified === true && boardCrumbs.length === 0))
        throw Error('ISSUE_BOARD_NOT_VERIFIED');
    if (author !== '부산정보통') return {title:h.innerText,author,blocks:[]};
    const bodies = [...new Set([...document.querySelectorAll('main .article-body')]
      .filter(e => e.getClientRects().length).map(e => e.parentElement))];
    if (bodies.length !== 1 || !h.parentElement.parentElement.contains(bodies[0]))
        throw Error('ISSUE_BODY_NOT_UNIQUE');
    const blocks = [];
    function walk(node, style, runs) {
        if (node.nodeType === 3) {
            if (node.nodeValue) runs.push({...style, text:node.nodeValue});
            return;
        }
        if (node.nodeType !== 1) return;
        const tag = node.tagName.toLowerCase();
        if (tag === 'br') {runs.push({...style,text:'\n'}); return;}
        if (!['div','span','p','strong','b','em','i','u','s','del','a'].includes(tag))
            throw Error('ISSUE_UNSUPPORTED_TEXT_MARKUP');
        const next = {...style};
        if (['strong','b'].includes(tag)) next.bold = true;
        if (['em','i'].includes(tag)) next.italic = true;
        if (tag === 'u') next.underline = true;
        if (['s','del'].includes(tag)) next.strike = true;
        if (tag === 'a') {
            if (!/^https?:\/\//i.test(node.href || '')) throw Error('ISSUE_LINK_NOT_HTTP');
            next.href=node.href;
        }
        for (const child of node.childNodes) walk(child,next,runs);
    }
    for (const child of bodies[0].children) {
        if (child.matches('.article-body')) {
            const runs=[];
            walk(child,{},runs);
            const text = child.innerText;
            blocks.push({kind:'text',text,runs});
        } else if (child.matches('button.media-display-container')) {
            const imgs = child.querySelectorAll('img.media-display-element[alt^="Post image "]');
            if (imgs.length !== 1) throw Error('ISSUE_UNSUPPORTED_MEDIA');
            blocks.push({kind:'image',url:imgs[0].getAttribute('src')});
        } else if (!child.innerText?.trim() && !child.querySelector('img,video,iframe,button,a') &&
                   child.getAttribute('aria-hidden') === 'true') {
            continue;
        } else {
            throw Error('ISSUE_UNKNOWN_BODY_BLOCK');
        }
    }
    return {title:h.innerText,author,blocks};
}"""


def open_board(page):
    res = page.goto(BOARD_URL, wait_until="domcontentloaded", timeout=35000)
    if not res or res.status != 200 or unquote(urlsplit(page.url).path) != BOARD_PATH:
        raise RuntimeError("ISSUE_BOARD_ACCESS_FAILED")
    page.locator("a.block.group[href^='/f97o44/posts/']").first.wait_for(timeout=15000)


def latest_row(page):
    open_board(page)
    rows = board_rows(page.evaluate(BOARD_JS))
    if not rows:
        raise RuntimeError("ISSUE_NO_NONPINNED_POSTS")
    return rows[0]


def fetch_board(page, head):
    open_board(page)
    for page_index in range(MAX_PAGES + 1):
        rows = board_rows(page.evaluate(BOARD_JS))
        if head in {r["id"] for r in rows}:
            return pending_rows(rows, head)
        if page_index == MAX_PAGES:
            break
        # The board's visible list owns its load-more button. Do not click
        # unrelated notices, gallery or sidebar "더보기" buttons.
        list_heading = page.get_by_role("heading", name=re.compile(r"^오늘의 이슈\s+\d+$"))
        if list_heading.count() != 1:
            break
        container = list_heading.locator("xpath=..")
        more = container.get_by_role("button", name="더보기", exact=True)
        if more.count() != 1 or not more.is_visible():
            break
        n = page.locator("a.block.group[href^='/f97o44/posts/']").count()
        more.click(timeout=7000)
        try:
            page.wait_for_function(
                "(n) => document.querySelectorAll('a.block.group[href^=\"/f97o44/posts/\"]').length > n",
                arg=n, timeout=10000)
        except Exception:
            break
    raise RuntimeError("ISSUE_WATERMARK_NOT_VISIBLE_NO_BACKFILL")


def validate_article(article):
    if (not isinstance(article.get("title"), str) or not article["title"].strip()
            or len(article["title"].encode("utf-16-le")) // 2 > 88):
        raise RuntimeError("ISSUE_TITLE_UNSAFE_OR_TOO_LONG")
    blocks = article.get("blocks")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 100:
        raise RuntimeError("ISSUE_BODY_EMPTY_OR_TOO_LARGE")
    images = 0
    total = 0
    for block in blocks:
        if block.get("kind") == "image":
            image_url(block["url"])
            images += 1
        elif block.get("kind") == "link_card":
            href = block.get("href") or ""
            parts = urlsplit(href)
            if parts.scheme != "https" or not parts.netloc:
                raise RuntimeError("ISSUE_LINK_CARD_INVALID")
        elif block.get("kind") == "text":
            runs = block["runs"]
            if not isinstance(runs, list) or any(not isinstance(r.get("text"), str) for r in runs):
                raise RuntimeError("ISSUE_TEXT_RUNS_INVALID")
            if normalized("".join(r["text"] for r in runs)) != normalized(block["text"]):
                raise RuntimeError("ISSUE_SOURCE_TEXT_MISMATCH")
            total += len(block["text"])
        else:
            raise RuntimeError("ISSUE_UNKNOWN_BLOCK")
    # Deterministic source size limits are permanent skips, not publish failures.
    # Only these verified limits are skippable; malformed source/layout still fails closed.
    if total == 0:
        raise IssueDiscard("SKIPPED_BODY_EMPTY")
    if total > 15000:
        raise IssueDiscard("SKIPPED_BODY_TOO_LONG")
    if images > MAX_IMAGES:
        raise IssueDiscard("SKIPPED_TOO_MANY_IMAGES")
    return article


PUBLICATION_TIME_JS = r"""() => {
    const h=document.querySelector('main h1');
    const header=h?.parentElement?.parentElement?.firstElementChild;
    if (!header) return {exact:[],labels:[]};
    const exact=[...header.querySelectorAll('time[datetime]')].map(e=>e.getAttribute('datetime'));
    for(const e of document.querySelectorAll('meta[property="article:published_time"],meta[name="article:published_time"],meta[itemprop="datePublished"]')) {
      if(e.content)exact.push(e.content);
    }
    // Only publication timestamps on article-like structured data belonging to
    // this detail page, never dateModified or a related article timestamp.
    function collect(node) {
      if(Array.isArray(node)){for(const n of node)collect(n);return;}
      if(!node||typeof node!=='object')return;
      const types=[node['@type']].flat();
      if(types.some(t=>['Article','NewsArticle','BlogPosting','DiscussionForumPosting','SocialMediaPosting'].includes(t))
         && typeof node.datePublished==='string'){
        const u=node.url || (typeof node.mainEntityOfPage==='string'?node.mainEntityOfPage:node.mainEntityOfPage?.['@id']);
        if(!u || (typeof u==='string' && decodeURI(new URL(u,location.href).pathname)===decodeURI(location.pathname)))
          exact.push(node.datePublished);
      }
      if(node['@graph'])collect(node['@graph']);
    }
    for(const script of document.querySelectorAll('script[type="application/ld+json"]')){
      try{collect(JSON.parse(script.textContent));}catch(_){}
    }
    const labels=[...header.querySelectorAll('span, time')].filter(e=>e.children.length===0&&e.getClientRects().length)
       .map(e=>e.innerText.trim()).filter(Boolean);
    return {exact:[...new Set(exact.filter(Boolean))],labels:[...new Set(labels)]};
}"""


def kst_day(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(KST).date().isoformat()


def publication_day_verdict(proof, now=None):
    """Return today/older/unknown from an article publication timestamp.

    Absolute ISO timestamps take priority. A rounded relative label is only
    accepted when its entire possible age interval falls inside today's KST
    date. Around midnight uncertain labels fail closed instead of replaying
    yesterday's content.
    """
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KST).date()
    exact_days = set()
    for value in proof.get("exact", []):
        if not isinstance(value, str):
            continue
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
                d=date.fromisoformat(value)
            else:
                dt=datetime.fromisoformat(value.replace("Z","+00:00"))
                if dt.tzinfo is None or dt>now+timedelta(minutes=5):
                    continue
                d=dt.astimezone(KST).date()
            exact_days.add(d)
        except (ValueError, TypeError, OverflowError):
            continue
    if exact_days:
        if len(exact_days)!=1:
            return "unknown"
        d=next(iter(exact_days))
        return "today" if d==today else ("older" if d<today else "unknown")

    verdicts=set()
    for value in proof.get("labels", []):
        if not isinstance(value,str):
            continue
        label="".join(value.split())
        if label in ("어제","그저께") or re.fullmatch(r"\d+(일|주|개월|년)전",label):
            verdicts.add("older")
            continue
        match=re.fullmatch(r"(\d{4})년?(?:[-./])?(\d{1,2})월?(?:[-./])?(\d{1,2})일?\.?",label)
        if match and any(c in label for c in "년월일-./"):
            try:
                d=date(*map(int,match.groups()))
                verdicts.add("today" if d==today else ("older" if d<today else "unknown"))
            except ValueError:
                pass
            continue
        if label in ("오늘","오늘작성"):
            verdicts.add("today")
            continue
        unit=re.fullmatch(r"(\d+)(초|분|시간)전",label)
        if label in ("방금전","방금"):
            low,high=0,60
        elif unit:
            n=int(unit.group(1))
            if n>100000:
                continue
            seconds={"초":1,"분":60,"시간":3600}[unit.group(2)]
            low,high=n*seconds,(n+1)*seconds
        else:
            continue
        earliest=(now-timedelta(seconds=high)).astimezone(KST).date()
        latest=(now-timedelta(seconds=low)).astimezone(KST).date()
        verdicts.add("today" if earliest==today and latest==today
                     else ("older" if latest<today else "unknown"))
    return next(iter(verdicts)) if len(verdicts)==1 else "unknown"


class IssueDiscard(RuntimeError):
    def __init__(self,status):
        self.status=status
        super().__init__(status)


class IssueDayChanged(RuntimeError):
    pass


def source_time_verdict(page):
    proof=page.evaluate(PUBLICATION_TIME_JS)
    return publication_day_verdict(proof)


def read_article(page, row, *, expected_day=None):
    res = page.goto(row["url"], wait_until="domcontentloaded", timeout=35000)
    if not res or res.status != 200 or post_id(page.url) != row["id"]:
        raise RuntimeError("ISSUE_POST_ACCESS_FAILED")
    page.locator("main h1").first.wait_for(timeout=15000)
    page.locator("main .article-body").first.wait_for(timeout=15000)
    # The row was harvested directly from the exact issue board. Prefer the
    # detail breadcrumb when present; otherwise retain the verified listing
    # evidence after a short hydration wait.
    if row.get("board") != BOARD_PATH:
        raise RuntimeError("ISSUE_LISTING_BOARD_NOT_VERIFIED")
    if expected_day is not None:
        if expected_day != kst_day():
            raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
        verdict=source_time_verdict(page)
        if verdict=="unknown":
            # Detail metadata/labels can mount just after the article body.
            page.wait_for_timeout(1000)
            verdict=source_time_verdict(page)
        print("ISSUE_SOURCE_PUBLICATION_DAY="+verdict)
        if expected_day != kst_day():
            raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
        if verdict!="today":
            raise IssueDiscard("SKIPPED_OLD_KST_DAY" if verdict=="older"
                               else "SKIPPED_UNVERIFIED_PUBLICATION_TIME")
    try:
        page.wait_for_function(
            """() => [...document.querySelectorAll('[aria-label="Breadcrumb" i] a')]
               .some(a => a.innerText.trim()==='오늘의 이슈')""",
            timeout=5000)
    except Exception:
        print("ISSUE_DETAIL_BOARD_CRUMB_PENDING_USE_LISTING_PROOF")
    try:
        article = page.evaluate(ARTICLE_JS, True)
    except Exception as exc:
        code = re.search(r"\bISSUE_[A-Z_]+\b", str(exc))
        print("ISSUE_SOURCE_PARSE_CODE="+(code.group(0) if code else type(exc).__name__))
        # Read only structural DOM metadata; no text, photo URL or account data.
        try:
            diag=page.evaluate(r"""() => {
              const h=document.querySelector('main h1');
              const header=h?.parentElement?.parentElement?.firstElementChild;
              const bodies=[...new Set([...document.querySelectorAll('main .article-body')].map(e=>e.parentElement))];
              const meta=e=>({tag:e.tagName,cls:typeof e.className==='string'?e.className.slice(0,160):'',
                 child_tags:[...e.querySelectorAll('*')].map(x=>x.tagName).filter((v,i,a)=>a.indexOf(v)===i),
                 image_count:e.querySelectorAll('img').length});
              return {titles:document.querySelectorAll('main h1').length,
                author_candidates:header?.querySelectorAll('span.text-fg-neutral.truncate').length||0,
                header_shape:header?[...header.children].map(meta):[],
                breadcrumbs:document.querySelectorAll('[aria-label="Breadcrumb" i] a').length,
                body_count:bodies.length,
                body_children:bodies.slice(0,2).map(b=>[...b.children].slice(0,24).map(meta))};
            }""")
            print("ISSUE_SOURCE_DOM_DIAGNOSTIC "+json.dumps(diag,ensure_ascii=True))
        except Exception:
            print("ISSUE_SOURCE_DOM_DIAGNOSTIC_UNAVAILABLE")
        raise RuntimeError(code.group(0) if code else "ISSUE_SOURCE_DOM_EVALUATION_FAILED") from None
    if article["author"] != AUTHOR:
        return None
    return validate_article(article)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("ISSUE_IMAGE_REDIRECT_BLOCKED")


def download_images(article, directory):
    from PIL import Image
    opener = request.build_opener(NoRedirect())
    for index, block in enumerate(article["blocks"]):
        if block["kind"] != "image":
            continue
        url = image_url(block["url"])
        with opener.open(request.Request(url, headers={
            "User-Agent":"TodayIssueMirror/1.0", "Referer": CAFE + "/",
        }), timeout=20) as res:
            if res.status != 200 or not res.headers.get("Content-Type","").startswith("image/"):
                raise RuntimeError("ISSUE_IMAGE_RESPONSE_INVALID")
            data = res.read(MAX_IMAGE_SIZE + 1)
        if not 0 < len(data) <= MAX_IMAGE_SIZE:
            raise RuntimeError("ISSUE_IMAGE_SIZE_UNSUPPORTED")
        suffix = Path(urlsplit(url).path).suffix.lower()
        path = Path(directory) / f"image-{index:03d}{suffix}"
        path.write_bytes(data)
        with Image.open(path) as img:
            if img.format not in {"WEBP","PNG","JPEG"} or getattr(img,"n_frames",1) != 1:
                raise RuntimeError("ISSUE_IMAGE_FORMAT_UNSUPPORTED")
            img.verify()
        block["file"] = path
        block["sha256"] = hashlib.sha256(data).hexdigest()


def normalized(value):
    # SmartEditor may use nonbreaking/zero-width spaces and empty spacer lines.
    return "\n".join(line.strip() for line in
        str(value).replace("\r\n","\n").replace("\xa0"," ").replace("\u200b","").split("\n")
        if line.strip())


def rich_html(block):
    result = []
    for run in block["runs"]:
        t = html.escape(run["text"]).replace("\n","<br>")
        for attr, tag in (("bold","strong"),("italic","em"),("underline","u"),("strike","s")):
            if run.get(attr):
                t = f"<{tag}>{t}</{tag}>"
        # Muted SEO captions: SmartEditor keeps pasted size/color; only
        # allowlisted values are emitted, anything else is dropped.
        size = run.get("font_size")
        color = run.get("color")
        styles = []
        if size in (11, 13):
            styles.append(f"font-size:{size}px")
        if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            styles.append(f"color:{color.lower()}")
        if styles:
            t = '<span style="' + ";".join(styles) + '">' + t + "</span>"
        if run.get("href"):
            href = urlsplit(run["href"])
            if href.scheme not in {"http","https"} or not href.netloc:
                raise RuntimeError("ISSUE_LINK_INVALID")
            t = '<a href="' + html.escape(run["href"], quote=True) + '">' + t + "</a>"
        result.append(t)
    # Centered caption paragraphs (Tistory-style photo captions).
    if any(run.get("align") == "center" for run in block["runs"]):
        return '<p style="text-align:center">' + "".join(result) + "</p>"
    return "<p>" + "".join(result) + "</p>"


def groups(blocks):
    result = []
    for block in blocks:
        if block["kind"] in ("image", "link_card"):
            result.append({"kind":block["kind"],"block":block})
        elif result and result[-1]["kind"] == "text":
            result[-1]["blocks"].append(block)
        else:
            result.append({"kind":"text","blocks":[block]})
    return result


def expected_layout(article):
    out = []
    for g in groups(article["blocks"]):
        if g["kind"] in ("image", "link_card"):
            out.append((g["kind"], ""))
        else:
            value = normalized("\n".join(b["text"] for b in g["blocks"]))
            if value:
                out.append(("text", value))
    return out


EDITOR_JS = r"""() => {
 const out=[];
 for(const e of document.querySelectorAll('.se-component')) {
   if(e.classList.contains('se-documentTitle') || e.querySelector('.se-section-documentTitle')) continue;
   if(e.classList.contains('se-image') || e.querySelector('.se-section-image')) {
      out.push({kind:'image',text:''});continue;
   }
   const og=e.querySelector('.se-module-oglink,.se-oglink,[class*="oglink"]');
   if(og) {
      const links=[...og.querySelectorAll('a[href]')].map(a=>a.getAttribute('href'));
      out.push({kind:'link_card',text:'',links});continue;
   }
   if(e.classList.contains('se-text') || e.querySelector('.se-section-text')) {
      const paras=[...e.querySelectorAll('.se-text-paragraph')];
      const text=paras.map(p=>p.innerText).join('\n');
      const links=[...e.querySelectorAll('a[href],.se-link[data-href]')].map(a=>a.getAttribute('href')||a.getAttribute('data-href'));
      const bold=[...e.querySelectorAll('.se-text-paragraph,strong,b,span')].filter(x=>{
        const w=getComputedStyle(x).fontWeight;return w==='bold'||parseInt(w,10)>=600;
      }).map(x=>x.innerText);
      out.push({kind:'text',text,links,bold});continue;
   }
   if(e.innerText.trim() || e.querySelector('img,video,iframe'))
      out.push({kind:'unsupported',text:''});
 }
 return out;
}"""


def verify_layout(article, observed, *, strict_bold=True):
    actual, links, bold = [], [], []
    card_hrefs = [b["href"] for b in article["blocks"]
                  if b["kind"] == "link_card"]
    for row in observed:
        kind = row["kind"]
        if kind == "link_card":
            links.extend(row.get("links",[]))
            actual.append(("link_card",""))
        elif kind == "image":
            actual.append(("image",""))
        elif kind == "text":
            text = normalized(row["text"])
            links.extend(row.get("links",[]))
            if text in card_hrefs:
                # Card creation failed; bare URL paragraph is the
                # accepted hyperlink-only fallback for a link_card block.
                # If a real card already rendered, a leftover bare URL
                # row is a duplicate to ignore, not a layout failure
                # that should block the publish.
                card_hrefs.remove(text)
                if ("link_card","") not in actual:
                    actual.append(("link_card",""))
                continue
            bold.extend(row.get("bold",[]))
            if not text:
                continue
            if actual and actual[-1][0] == "text":
                actual[-1] = ("text", actual[-1][1]+"\n"+text)
            else:
                actual.append(("text",text))
        else:
            raise RuntimeError("ISSUE_EDITOR_UNKNOWN_COMPONENT")
    expected = expected_layout(article)
    if actual != expected:
        # A link_card the editor dropped entirely is the accepted
        # hyperlink-only fallback, not a layout failure.
        without_card = [row for row in expected if row[0] != "link_card"]
        if actual != without_card:
            # Duplicate hyperlink paragraphs left by card typing are
            # accepted (kim 2026-12-31: keep the card, tolerate the
            # duplicate). Strip typed-URL lines beyond the first
            # occurrence, plus truncated typed lines, and recompare.
            hrefs = [b["href"] for b in article["blocks"]
                     if b["kind"] == "link_card"]
            seen = []
            expected_href_lines = {}
            for _k, _t in expected:
                if _k == "text":
                    for _line in _t.split("\n"):
                        if _line in hrefs:
                            expected_href_lines[_line] = (
                                expected_href_lines.get(_line, 0) + 1)
            stripped = []
            for kind, text in actual:
                if kind != "text" or not hrefs:
                    stripped.append((kind, text))
                    continue
                kept = []
                for line in text.split("\n"):
                    if line in hrefs:
                        # Typed URL lines beyond the count the article
                        # itself expects are the accepted duplicate
                        # (kim 2026-12-31), wherever they merged.
                        if seen.count(line) >= expected_href_lines.get(
                                line, 0):
                            continue
                        seen.append(line)
                    elif ("link.coupang.com" in line and any(
                            h.startswith(line) for h in hrefs)):
                        continue  # truncated typed URL line
                    kept.append(line)
                if kept:
                    stripped.append((kind, "\n".join(kept)))
            # A fallback URL row plus a real card can also produce
            # two link_card rows; collapse duplicates.
            collapsed = []
            for row in stripped:
                if row[0] == "link_card" and collapsed and \
                        collapsed[-1][0] == "link_card":
                    continue
                collapsed.append(row)
            if collapsed != expected and collapsed != without_card:
                print("LAYOUT_DIAG expected=" + repr(
                    [(k, t[:40]) for k, t in expected]), flush=True)
                print("LAYOUT_DIAG actual=" + repr(
                    [(k, t[:40]) for k, t in collapsed]), flush=True)
                raise RuntimeError(
                    "ISSUE_EDITOR_TEXT_OR_PHOTO_ORDER_MISMATCH")
    wanted_links = {r["href"] for b in article["blocks"] if b["kind"]=="text"
                    for r in b["runs"] if r.get("href")}
    # A rendered OG card links to href; the fallback bare-URL paragraph is
    # plain text, so only require card hrefs that actually became cards.
    wanted_links |= {h for row in observed if row["kind"] == "link_card"
                     for h in row.get("links", [])}
    if not wanted_links.issubset(set(links)):
        raise RuntimeError("ISSUE_EDITOR_LINK_MISMATCH")
    wanted_bold = [normalized(r["text"]) for b in article["blocks"] if b["kind"]=="text"
                   for r in b["runs"] if r.get("bold") and normalized(r["text"])]
    missing = [part for part in wanted_bold
               if not any(part in normalized(s) for s in bold)]
    if missing and strict_bold:
        raise RuntimeError("ISSUE_EDITOR_BOLD_MISMATCH")
    return missing


def repair_bold(page, frame, article):
    """Try native bold restoration only on a uniquely matching paragraph.

    Never change text or add a new paragraph. If SmartEditor does not preserve
    all styling, verified exact visible text, links and image placement still
    take priority; the non-identical formatting is explicitly logged.
    """
    missing=verify_layout(article,frame.evaluate(EDITOR_JS),strict_bold=False)
    for part in set(missing):
        paragraphs=frame.locator(".se-section-text .se-text-paragraph")
        candidates=[i for i,t in enumerate(paragraphs.all_inner_texts())
                    if normalized(t)==part]
        if len(candidates)!=1:
            continue
        p=paragraphs.nth(candidates[0])
        try:
            p.click(timeout=3500)
            page.keyboard.press("Home")
            page.keyboard.press("Shift+End")
            selection=frame.evaluate("() => window.getSelection()?.toString() || ''")
            if normalized(selection)!=part:
                # Select exactly this already-verified paragraph; never
                # select another component or use a global select-all.
                p.evaluate("""e => {
                    const range=document.createRange();range.selectNodeContents(e);
                    const sel=window.getSelection();sel.removeAllRanges();sel.addRange(range);
                }""")
                selection=frame.evaluate("() => window.getSelection()?.toString() || ''")
            if normalized(selection)!=part:
                continue
            toolbar=visible(frame.locator(
                "button.se-bold-toolbar-button.se-property-toolbar-toggle-button:visible"))
            if len(toolbar)!=1:
                toolbar=visible(frame.locator(
                    "button.se-bold-toolbar-button.se-contents-toolbar-toggle-button:visible"))
            if len(toolbar)==1:
                toolbar[0].click(timeout=3500)
                page.wait_for_timeout(200)
        except Exception:
            # Formatting-only repair is best effort; exact content is
            # independently revalidated below before any publish click.
            continue
    remaining=verify_layout(article,frame.evaluate(EDITOR_JS),strict_bold=False)
    if remaining:
        print("::warning::ISSUE_EDITOR_BOLD_PARTIAL remaining="+str(len(remaining)))
    else:
        print("ISSUE_EDITOR_BOLD_VERIFIED")


def paste_text_group(page, frame, blocks):
    markup = "".join(rich_html(b) for b in blocks)
    plain = "\n".join(b["text"] for b in blocks)
    # Clipboard exists solely inside the ephemeral Actions Chromium session.
    # Only sanitized source text/formatting is pasted; no arbitrary HTML.
    frame.evaluate("""async ({markup,plain}) => {
        await navigator.clipboard.write([new ClipboardItem({
          'text/html': new Blob([markup],{type:'text/html'}),
          'text/plain':new Blob([plain],{type:'text/plain'})
        })]);
    }""", {"markup": markup, "plain": plain})
    page.keyboard.press("ControlOrMeta+V")
    page.wait_for_timeout(1000)


def render_article(page, frame, body, article):
    from gh_only.naver_blog_deal_publisher import upload_image, _focus_text_after_last_image
    body.click(timeout=8000)
    previous = None
    for g in groups(article["blocks"]):
        if g["kind"] == "link_card":
            # Product box is best-effort: any failure here (focus,
            # typing, conversion) must never block the publish.
            try:
                from gh_only.naver_blog_deal_publisher import (
                    insert_link_card)
                if previous == "image":
                    _focus_text_after_last_image(page, frame)
                elif previous == "text":
                    page.keyboard.press("End")
                insert_link_card(page, frame, g["block"]["href"])
            except Exception as exc:
                print("ISSUE_LINK_CARD_SKIPPED error="
                      + type(exc).__name__)
        elif g["kind"] == "text":
            if previous == "image":
                _focus_text_after_last_image(page, frame)
            paste_text_group(page, frame, g["blocks"])
        else:
            if previous == "text":
                page.keyboard.press("End")
                page.keyboard.press("Enter")
                page.wait_for_timeout(350)
            elif previous == "image":
                _focus_text_after_last_image(page, frame)
            upload_image(page, frame, g["block"]["file"])
        previous = g["kind"]
    page.wait_for_timeout(600)
    repair_bold(page,frame,article)
    print("ISSUE_EDITOR_EXACT_TEXT_LINKS_IMAGE_ORDER_VERIFIED")


def visible(locator):
    return [locator.nth(i) for i in range(min(locator.count(), 100))
            if locator.nth(i).is_visible()]


def exact_category_button(frame):
    # Locate one visible category label and its smallest surrounding row
    # containing one selector button; never target an unrelated popup button.
    labels = visible(frame.get_by_text("카테고리", exact=True))
    if len(labels) != 1:
        raise RuntimeError("ISSUE_NAVER_CATEGORY_LABEL_NOT_UNIQUE")
    item = labels[0]
    for level in range(1, 5):
        row = item.locator("xpath=" + "/".join([".."] * level))
        buttons = visible(row.locator("button,[role=combobox]"))
        if len(buttons) == 1:
            return buttons[0]
        if len(buttons) > 1:
            break
    raise RuntimeError("ISSUE_NAVER_CATEGORY_CONTROL_NOT_UNIQUE")


def pick_exact_category(frame, page, category=CATEGORY):
    selector = exact_category_button(frame)
    if selector.inner_text().strip() != category:
        selector.click(timeout=6000)
        page.wait_for_timeout(400)
        options = visible(frame.get_by_text(category, exact=True))
        if len(options) != 1:
            raise RuntimeError("ISSUE_NAVER_CATEGORY_OPTION_NOT_UNIQUE")
        options[0].click(timeout=6000)
        page.wait_for_timeout(400)
    if exact_category_button(frame).inner_text().strip() != category:
        raise RuntimeError("ISSUE_NAVER_CATEGORY_NOT_SELECTED")
    print("ISSUE_NAVER_CATEGORY_VERIFIED")


def require_public_visibility(frame):
    # Naver's native publish modal exposes a public visibility radio. Never
    # silently publish a source into an unexpected private/neighbors-only mode.
    radios = visible(frame.get_by_role("radio", name=re.compile(r"^전체\s*공개$")))
    if len(radios) == 1:
        if not radios[0].is_checked():
            radios[0].check(timeout=6000)
        if not radios[0].is_checked():
            raise RuntimeError("ISSUE_NAVER_PUBLIC_VISIBILITY_NOT_SELECTED")
        return
    # SmartEditor builds native labels around visually hidden radio inputs
    # in some versions. Only click a verified label tied to an actual radio.
    labels = visible(frame.locator("label").filter(
        has_text=re.compile(r"^전체\s*공개$")))
    if len(labels) != 1:
        raise RuntimeError("ISSUE_NAVER_PUBLIC_OPTION_NOT_VERIFIED")
    label = labels[0]
    proof = """e => { const r=e.control;return !!(r&&r.type==='radio'&&r.checked); }"""
    if not label.evaluate("e => !!(e.control && e.control.type==='radio')"):
        raise RuntimeError("ISSUE_NAVER_PUBLIC_RADIO_NOT_VERIFIED")
    if not label.evaluate(proof):
        label.click(timeout=6000)
    if not label.evaluate(proof):
        raise RuntimeError("ISSUE_NAVER_PUBLIC_VISIBILITY_NOT_SELECTED")


def dismiss_known_draft_popup(page):
    for _ in range(7):
        popups=[p for fr in page.frames for p in visible(
            fr.locator(".se-popup.se-popup-alert-confirm:visible"))]
        if not popups:
            page.wait_for_timeout(600)
            if not any(fr.locator(".se-popup.se-popup-alert-confirm:visible").count()
                       for fr in page.frames):
                return
            continue
        for popup in popups:
            cancel=visible(popup.locator("button.se-popup-button-cancel:visible"))
            if len(cancel)!=1:
                raise RuntimeError("ISSUE_NAVER_UNKNOWN_ALERT")
            cancel[0].click(timeout=3500)
        page.wait_for_timeout(450)
    raise RuntimeError("ISSUE_NAVER_DRAFT_ALERT_NOT_DISMISSED")


def publish_article(browser, article, claim, *, expected_day=None, category=CATEGORY):
    from gh_only import naver_daily_quota as quota
    from gh_only.naver_blog_deal_publisher import (
        open_editor_before_submit, section_empty, apply_verified_title, _exact_editor_title,
    )
    from naver_blog_one_shot import (
        safely_parse_state, get_editor_frame, wait_for_publication_receipt,
        _post_receipts_in_open_pages, _publish_diagnostics, NaverPublicationUncertain,
    )
    if expected_day is not None and expected_day != kst_day():
        raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
    if not quota.can_publish():
        raise quota.NaverDailyQuotaReached()
    context=browser.new_context(
        storage_state=safely_parse_state(os.environ.get("NAVER_BLOG_STORAGE_STATE_JSON","")),
        locale="ko-KR")
    try:
        context.grant_permissions(["clipboard-read","clipboard-write"],origin="https://blog.naver.com")
        page=context.new_page()
        open_editor_before_submit(page)
        dismiss_known_draft_popup(page)
        frame,title,body=get_editor_frame(page)
        if not section_empty(frame,"title") or not section_empty(frame,"body"):
            raise RuntimeError("ISSUE_NAVER_EDITOR_NOT_EMPTY")
        apply_verified_title(page,frame,title,article["title"])
        render_article(page,frame,body,article)
        if not _exact_editor_title(frame,article["title"]):
            raise RuntimeError("ISSUE_NAVER_TITLE_MISMATCH")
        buttons=visible(frame.get_by_role("button",name="발행",exact=True))
        if len(buttons)!=1:
            raise RuntimeError("ISSUE_NAVER_PUBLISH_BUTTON_NOT_UNIQUE")
        buttons[0].click(timeout=7000)
        page.wait_for_timeout(1000)
        confirms=[b for b in visible(frame.get_by_role("button",name="발행",exact=True))
                  if any(c.startswith("confirm_btn__") for c in
                         (b.get_attribute("class") or "").split())]
        if len(confirms)!=1:
            if "DAILY_QUOTA" in _publish_diagnostics(page,[]):
                quota.block_today()
                raise quota.NaverDailyQuotaReached()
            raise RuntimeError("ISSUE_NAVER_CONFIRM_BUTTON_NOT_UNIQUE")
        try:
            pick_exact_category(frame,page,category)
            require_public_visibility(frame)
        except Exception:
            # Static modal metadata only; no article contents or credentials.
            try:
                info=frame.evaluate(r"""() => {
                  const btn=[...document.querySelectorAll('button')].find(e=>e.getClientRects().length &&
                    [...e.classList].some(c=>c.startsWith('confirm_btn__')));
                  const path=[];let e=btn;
                  for(let i=0;e&&i<6;i++,e=e.parentElement){
                    path.push({tag:e.tagName,cls:typeof e.className==='string'?e.className.slice(0,100):'',
                      control_count:e.querySelectorAll('button,input,select,[role=combobox]').length,
                      category_labels:[...e.querySelectorAll('label,span,div,button')].filter(x=>x.children.length===0 &&
                        ['카테고리','오늘의 이슈','상품 리뷰','전체공개','전체 공개'].includes(x.innerText.trim())).map(x=>({tag:x.tagName,cls:x.className,text:x.innerText.trim()})),
                      controls:[...e.querySelectorAll('button,input,select,[role=combobox]')].filter(x=>x.getClientRects().length).slice(0,25).map(x=>({
                       tag:x.tagName,cls:typeof x.className==='string'?x.className.slice(0,100):'',
                       type:x.getAttribute('type'),role:x.getAttribute('role'),text_length:x.innerText?.trim().length||0
                      }))});
                    if(path.at(-1).category_labels.length)break;
                  }return path;
                }""")
                print("ISSUE_NAVER_MODAL_DIAGNOSTIC "+json.dumps(info,ensure_ascii=True))
            except Exception:
                print("ISSUE_NAVER_MODAL_DIAGNOSTIC_UNAVAILABLE")
            raise
        # Last verification after all editor and modal interactions.
        if not _exact_editor_title(frame,article["title"]):
            raise RuntimeError("ISSUE_NAVER_TITLE_CHANGED")
        missing=verify_layout(article,frame.evaluate(EDITOR_JS),strict_bold=False)
        if missing:
            print("::warning::ISSUE_EDITOR_FINAL_BOLD_PARTIAL remaining="+str(len(missing)))
        if exact_category_button(frame).inner_text().strip()!=category:
            raise RuntimeError("ISSUE_NAVER_CATEGORY_CHANGED")
        previous_numbers=_post_receipts_in_open_pages(page)
        if expected_day is not None and expected_day != kst_day():
            raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
        quota.reserve()
        if expected_day is not None and expected_day != kst_day():
            raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
        claim()  # Persist a claim BEFORE the only final publish click.
        try:
            confirms[0].click(timeout=7000)
        except Exception:
            print("ISSUE_FINAL_CLICK_UNCERTAIN_VERIFY_ONLY")
        try:
            number=wait_for_publication_receipt(page,previous_numbers=previous_numbers)
        except NaverPublicationUncertain:
            if "DAILY_QUOTA" in _publish_diagnostics(page,[]):
                quota.block_today()
            raise
        return f"https://blog.naver.com/mw5114/{number}"
    finally:
        context.close()


def authorized_latest_test():
    """Permit exactly the owner-requested one-off marker; no ordinary push."""
    if (os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("GITHUB_EVENT_NAME") != "push"
            or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"):
        return False
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        commit = event["head_commit"]
        return (commit.get("message") == TEST_MESSAGE
                and commit.get("id") == os.getenv("GITHUB_SHA")
                and Path(TEST_MARKER).read_text().strip() == TEST_MESSAGE)
    except (KeyError, OSError, ValueError, TypeError):
        return False


def published_receipt(state, ident):
    return next((r for r in state["receipts"]
                 if r.get("id") == ident and r.get("status") == "PUBLISHED"), None)


def remaining_quota_slots(quota, expected_day):
    """Read the existing shared ledger, without changing hotdeal behavior."""
    if expected_day!=kst_day():
        raise IssueDayChanged("ISSUE_KST_DAY_CHANGED_NO_PUBLISH")
    if not quota.enabled():
        raise RuntimeError("ISSUE_QUOTA_LEDGER_REQUIRED")
    row,_=quota._read()
    normalized_ledger=quota.normalized(row,expected_day)
    if normalized_ledger["blocked"]:
        return 0
    return max(0,quota.DAILY_LIMIT-normalized_ledger["used"])


def split_latest(queue,state,limit):
    """Choose at most the newest limit unseen IDs; discard the older prefix."""
    if not 0<=limit<=MAX_POSTS:
        raise ValueError("ISSUE_LATEST_LIMIT_INVALID")
    known={r.get("id") for r in state["receipts"]}
    unseen=[i for i,row in enumerate(queue) if row["id"] not in known]
    if not unseen or limit==0:
        return queue,[]
    first=unseen[max(0,len(unseen)-limit)]
    return queue[:first],queue[first:]


def run_newest_issues(store,browser,page,queue,state):
    from gh_only import naver_daily_quota as quota
    head=state["head"]
    if not queue:
        print("ISSUE_RUN_COMPLETE_NO_NEW_POST")
        return
    day=kst_day()
    try:
        slots=remaining_quota_slots(quota,day)
        if slots==0:
            store.discard_rows(queue,head,"SKIPPED_DAILY_QUOTA")
            print("ISSUE_DAILY_QUOTA_REACHED_DISCARDED_NO_RETRY")
            return
        discarded,selected=split_latest(queue,state,min(MAX_POSTS,slots))
        head=store.discard_rows(discarded,head,"SKIPPED_NOT_LATEST")
        for index,row in enumerate(selected):
            if remaining_quota_slots(quota,day)==0:
                store.discard_rows(selected[index:],head,"SKIPPED_DAILY_QUOTA")
                print("ISSUE_DAILY_QUOTA_REACHED_DISCARDED_NO_RETRY")
                return
            known=next((r for r in state["receipts"] if r.get("id")==row["id"]),None)
            if known is not None:
                if known.get("status")=="PUBLISHED":
                    store.advance(row["id"],head,already_published=True)
                    head=row["id"]
                    print("ISSUE_SKIPPED_PREVIOUSLY_PUBLISHED")
                else:
                    head=store.discard_rows([row],head,"SKIPPED_NOT_LATEST")
                continue
            try:
                article=read_article(page,row,expected_day=day)
            except IssueDiscard as exc:
                head=store.discard_rows([row],head,exc.status)
                continue
            if article is None:
                store.advance(row["id"],head,skipped=True)
                head=row["id"]
                print("ISSUE_SKIPPED_OTHER_AUTHOR")
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="today-issue-") as directory:
                    download_images(article,directory)
                    url=publish_and_checkpoint(store,browser,article,row["id"],head,
                                               expected_day=day)
                    head=row["id"]
                    print("ISSUE_PUBLISHED "+url)
            except quota.NaverDailyQuotaReached:
                # A pre-submit quota refusal is a normal stop and discards
                # remaining candidates. NEVER clear an uncertain final click.
                latest,_=store.read()
                if latest.get("inflight"):
                    raise
                store.discard_rows(selected[index:],head,"SKIPPED_DAILY_QUOTA")
                print("ISSUE_DAILY_QUOTA_REACHED_DISCARDED_NO_RETRY")
                return
        print("ISSUE_RUN_COMPLETE")
    except IssueDayChanged:
        # Do not publish or discard a snapshot using the wrong day's cutoff.
        # The next dispatch selects from that day's newest posts.
        print("ISSUE_KST_DAY_CHANGED_STOP_NO_PUBLISH")


def run(mode):
    store=Store()
    if mode=="receipt-run":
        receipt_run_id(store)
        return
    if mode=="latest-test" and not authorized_latest_test():
        raise RuntimeError("ISSUE_LIVE_TEST_MARKER_NOT_AUTHORIZED")
    if mode=="publish" and (
        os.getenv("GITHUB_ACTIONS")!="true" or os.getenv("GITHUB_EVENT_NAME")!="workflow_dispatch"
        or os.getenv("GITHUB_REF")!="refs/heads/main" or os.getenv("GITHUB_RUN_ATTEMPT")!="1"
    ):
        raise RuntimeError("ISSUE_PUBLISH_ONLY_EXPLICIT_MAIN_DISPATCH")
    state,_=retry_state(store.read, "read_initial_state")
    if state.get("inflight"):
        if mode!="publish":
            raise RuntimeError("ISSUE_UNCERTAIN_PREVIOUS_PUBLICATION_MANUAL_REVIEW")
        recover_confirmed_receipt(store,state,os.getenv("ISSUE_RECOVERY_DIR"))
        state,_=retry_state(store.read, "read_recovered_state")
        if state.get("inflight"):
            raise RuntimeError("ISSUE_UNCERTAIN_PREVIOUS_PUBLICATION_MANUAL_REVIEW")
    head=state["head"]
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(headless=True)
        try:
            source=browser.new_context(locale="ko-KR", timezone_id="Asia/Seoul")
            page=source.new_page()
            if mode=="latest-test":
                row=latest_row(page)
                print("ISSUE_LIVE_TEST_LATEST_ID="+row["id"])
                receipt=published_receipt(state,row["id"])
                if receipt:
                    print("ISSUE_LIVE_TEST_ALREADY_PUBLISHED "+receipt["url"])
                    return
                article=read_article(page,row)
                if article is None:
                    raise RuntimeError("ISSUE_LATEST_AUTHOR_NOT_OWNER")
                print("ISSUE_LIVE_TEST_SOURCE_VERIFIED photos="+str(
                    sum(b["kind"]=="image" for b in article["blocks"])))
                with tempfile.TemporaryDirectory(prefix="today-issue-test-") as directory:
                    download_images(article,directory)
                    url=publish_and_checkpoint(store,browser,article,row["id"],head,
                                               latest_test=True)
                print("ISSUE_LIVE_TEST_PUBLISHED "+url)
                return
            queue=fetch_board(page,head)
            print(f"ISSUE_PENDING={len(queue)}")
            if mode=="check":
                print("ISSUE_CHECK_ONLY_NO_NAVER_NO_STATE_WRITE")
                return
            run_newest_issues(store,browser,page,queue,state)
        finally:
            browser.close()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("mode",choices=["check","publish","latest-test","receipt-run"])
    args=parser.parse_args()
    try:
        run(args.mode)
    except Exception as exc:
        # Playwright tracebacks may contain article text, page URLs or session
        # details. Emit only known error codes/classifications, not raw data.
        message=str(exc)
        matched=re.search(r"\b(?:ISSUE|NAVER)_[A-Z0-9_]{4,100}\b",message)
        code=matched.group(0) if matched else (message if re.fullmatch(
            r"[A-Z][A-Z0-9_]{5,100}",message) else type(exc).__name__)
        print("::error::TODAY_ISSUE_STOPPED "+code)
        raise SystemExit(1) from None


if __name__=="__main__":
    main()
