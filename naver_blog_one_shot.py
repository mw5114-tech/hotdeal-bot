"""One-shot Naver Blog editor test using an owner-supplied session.

No password handling, account-creation, stealth, CAPTCHA or 2FA bypass.
NEVER schedule this. The only external write is the explicit test post.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from html.parser import HTMLParser
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

BLOG_ID = "mw5114"
TEST_TITLE = "[자동화 테스트] 네이버 블로그 글쓰기 연결 확인"
TEST_BODY = (
    "네이버 블로그와 기존 GitHub 자동화의 글쓰기 연결을 확인하는 테스트 게시글입니다.\n\n"
    "현재는 시험 단계이며, 이 글에는 상품 홍보나 쿠팡 파트너스 링크가 포함되어 있지 않습니다.\n\n"
    "테스트 확인 후 삭제할 수 있습니다."
)
TITLE_SELECTORS = (
    ".se-section-documentTitle [contenteditable='true']",
    ".se-title-text [contenteditable='true']",
    ".se-section-documentTitle .se-text-paragraph",
)
BODY_SELECTORS = (
    ".se-section-text [contenteditable='true']",
    ".se-section-text .se-text-paragraph[contenteditable='true']",
    ".se-component-content [contenteditable='true']",
    ".se-section-text .se-text-paragraph",
)


def safely_parse_state(serialized: str) -> dict:
    """Accept only Naver login cookies and storage; never print their values."""
    if not serialized.strip():
        raise ValueError("AUTH_SESSION_MISSING")
    try:
        data = json.loads(serialized)
    except json.JSONDecodeError as exc:
        raise ValueError("AUTH_SESSION_INVALID_JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("cookies"), list):
        raise ValueError("AUTH_SESSION_INVALID_STRUCTURE")
    def owned(host):
        host = str(host or "").lower().lstrip(".")
        return host == "naver.com" or host.endswith(".naver.com")
    cookies = [v for v in data["cookies"] if isinstance(v, dict) and owned(v.get("domain"))]
    origins = [v for v in data.get("origins", []) if isinstance(v, dict) and
               urlsplit(str(v.get("origin", ""))).scheme == "https" and
               owned(urlsplit(str(v.get("origin", ""))).hostname)]
    if not cookies:
        raise ValueError("AUTH_SESSION_NO_NAVER_COOKIES")
    return {"cookies": cookies, "origins": origins}


def find_unique(frame, selectors):
    for css in selectors:
        locator = frame.locator(css)
        try:
            if locator.count() == 1 and locator.is_visible():
                return locator
        except Exception:
            pass
    return None


def get_editor_frame(page):
    for frame in page.frames:
        if "nid.naver.com" in (frame.url or "").lower():
            raise RuntimeError("AUTH_REQUIRED_OR_EXPIRED")
    for frame in page.frames:
        title = find_unique(frame, TITLE_SELECTORS)
        body = find_unique(frame, BODY_SELECTORS)
        if title is not None and body is not None:
            return frame, title, body
    # Inspect only sanitized frame topology and editor-element counts.
    # Never expose URLs with query strings, cookies, page text, or HTML.
    for i, frame in enumerate(page.frames[:8]):
        parsed = urlsplit(frame.url)
        domain = parsed.hostname or "unknown"
        known_path = parsed.path[:72]
        try:
            editables = frame.locator("[contenteditable=true]").count()
            inputs = frame.locator("input").count()
            title_class = frame.locator(".se-section-documentTitle").count()
            body_class = frame.locator(".se-section-text").count()
            login_field = frame.locator("input[type=password]").count()
        except Exception:
            editables = inputs = title_class = body_class = login_field = -1
        print(f"EDITOR_FRAME_{i}: DOMAIN={domain}; PATH={known_path}; "
              f"EDITABLES={editables}; INPUTS={inputs}; "
              f"TITLE_SECTIONS={title_class}; BODY_SECTIONS={body_class}; "
              f"PASSWORD_FIELDS={login_field}")
        try:
            for area in ("TITLE", "BODY"):
                sel = ".se-section-documentTitle" if area == "TITLE" else ".se-section-text"
                section = frame.locator(sel)
                if section.count() == 1:
                    meta = section.first.evaluate("""e => ({
                        tag: e.tagName,
                        className: (e.className || '').slice(0,90),
                        child: Array.from(e.querySelectorAll('p,div,[contenteditable]')).slice(0,8).map(x => ({
                            tag: x.tagName,
                            classes: (x.className || '').slice(0,90),
                            editable: x.getAttribute('contenteditable')
                        }))
                    })""")
                    print(f"SECTION_{i}_{area}={json.dumps(meta,ensure_ascii=True)}")
            edit_meta = frame.locator("[contenteditable]").evaluate_all("""els => els.slice(0,5).map(e => ({
                tag: e.tagName, classes: (e.className || '').slice(0,90),
                editable: e.getAttribute('contenteditable'),
                parent: (e.parentElement && e.parentElement.className || '').slice(0,90)
            }))""")
            print(f"EDITABLES_{i}={json.dumps(edit_meta,ensure_ascii=True)}")
        except Exception:
            print(f"SECTION_METADATA_UNAVAILABLE_{i}")
        for group, selectors in (("TITLE", TITLE_SELECTORS), ("BODY", BODY_SELECTORS)):
            for j, css in enumerate(selectors):
                try:
                    loc = frame.locator(css)
                    count = loc.count()
                    visible = loc.first.is_visible() if count else False
                    tag = loc.first.evaluate("(e) => e.tagName") if count else "-"
                    editable = loc.first.get_attribute("contenteditable") if count else "-"
                    print(f"SELECTOR_{i}_{group}{j}: N={count} V={visible} TAG={tag} CE={editable}")
                except Exception:
                    print(f"SELECTOR_{i}_{group}{j}: UNAVAILABLE")
    raise RuntimeError("EDITOR_CONTROLS_NOT_VERIFIED")


def publication_log_number(url: str) -> str | None:
    """Accept only an HTTPS view URL for *our* blog, never a foreign logNo."""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https"
                or parsed.hostname not in ("blog.naver.com", "m.blog.naver.com")
                or parsed.username or parsed.password
                or parsed.port not in (None, 443)):
            return None
    except (TypeError, ValueError):
        return None
    if parsed.path.rstrip("/") == "/PostView.naver":
        params = parse_qs(parsed.query)
        if params.get("blogId") != [BLOG_ID]:
            return None
        numbers = params.get("logNo")
        number = numbers[0] if numbers and len(numbers) == 1 else None
    else:
        match = re.fullmatch(rf"/{re.escape(BLOG_ID)}/(\d{{8,18}})/?", parsed.path)
        number = match.group(1) if match else None
    return number if number and re.fullmatch(r"\d{8,18}", number) else None


def _post_receipts_in_open_pages(page) -> set[str]:
    """Inspect URLs only, including a new tab opened by SmartEditor."""
    try:
        pages = list(page.context.pages)
    except Exception:
        pages = [page]
    if page not in pages:
        pages.insert(0, page)
    receipts = set()
    for tab in pages:
        try:
            if tab.is_closed():
                continue
            candidates = [tab.url] + [frame.url for frame in tab.frames]
        except Exception:
            continue
        for target in candidates:
            receipt = publication_log_number(target)
            if receipt:
                receipts.add(receipt)
    return receipts


class NaverPublicationUncertain(RuntimeError):
    """Final confirmation was clicked, but no unique post was verified."""


def _public_receipt_get(url: str) -> bytes:
    # Public, read-only requests: never send the authenticated editor session.
    request = Request(url, headers={"User-Agent": "Mozilla/5.0",
                                    "Cache-Control": "no-cache"})
    with urlopen(request, timeout=5) as response:
        if response.status != 200:
            raise RuntimeError("NAVER_PUBLIC_RECEIPT_HTTP_ERROR")
        data = response.read(2_000_001)
    if len(data) > 2_000_000:
        raise RuntimeError("NAVER_PUBLIC_RECEIPT_TOO_LARGE")
    return data


def _recent_public_posts():
    """Return a bounded snapshot of our own public RSS post IDs and metadata."""
    root = ElementTree.fromstring(_public_receipt_get(
        f"https://rss.blog.naver.com/{BLOG_ID}.xml"))
    channel = root.find("channel")
    if channel is None or not channel.findall("item"):
        raise ValueError("NAVER_RECEIPT_FEED_EMPTY")
    posts = {}
    for item in channel.findall("item")[:40]:
        number = publication_log_number((item.findtext("link") or "").strip())
        if number:
            posts[number] = (item.findtext("title") or "",
                             item.findtext("pubDate") or "")
    if not posts:
        raise ValueError("NAVER_RECEIPT_FEED_NO_OWN_POSTS")
    return posts


class _ReceiptLinkParser(HTMLParser):
    def __init__(self, expected_link):
        super().__init__(convert_charrefs=True)
        self.expected_link = expected_link
        self.matched = False

    def handle_starttag(self, tag, attrs):
        if tag == "a" and any(key == "href" and val == self.expected_link
                              for key, val in attrs):
            self.matched = True

    def handle_data(self, data):
        if data.strip() == self.expected_link:
            self.matched = True


def _recover_public_receipt(baseline, expected_title, expected_link, started):
    """Require a new, recent, unique exact title AND exact affiliate link."""
    if baseline is None or not expected_title or not expected_link:
        return None
    try:
        candidates = []
        for number, (title, date) in _recent_public_posts().items():
            if number in baseline or title != expected_title:
                continue
            try:
                published = parsedate_to_datetime(date)
                if published.tzinfo is None:
                    continue
                age = (published - started).total_seconds()
                if not -120 <= age <= 300:
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            candidates.append(number)
        if len(candidates) != 1:
            return None
        number = candidates[0]
        parser = _ReceiptLinkParser(expected_link)
        parser.feed(_public_receipt_get(
            f"https://m.blog.naver.com/{BLOG_ID}/{number}").decode("utf-8"))
        if parser.matched:
            print("NAVER_PUBLISH_RECEIPT_CONFIRMED_PUBLIC_LIST")
            return number
    except Exception:
        # Public read failures are not evidence of either success or failure.
        print("NAVER_PUBLIC_RECEIPT_LOOKUP_UNAVAILABLE")
    return None


def wait_for_publication_receipt(page, *, timeout_ms: int = 60000,
                                 interval_ms: int = 300,
                                 previous_numbers=(), fallback=None) -> str:
    """Wait for a verified own-blog URL without clicking publish again.

    A fixed 2.5-second snapshot falsely marked delayed redirects as failures.
    The browser may navigate its current tab, iframe, or a newly opened tab.
    Treat zero or multiple distinct post IDs as uncertain, never auto-retry.
    """
    if not 100 <= timeout_ms <= 60000 or not 50 <= interval_ms <= 1000:
        raise ValueError("NAVER_RECEIPT_WAIT_BOUNDS_INVALID")
    deadline = monotonic() + timeout_ms / 1000
    while True:
        numbers = _post_receipts_in_open_pages(page) - set(previous_numbers)
        if len(numbers) == 1:
            print("NAVER_PUBLISH_RECEIPT_CONFIRMED")
            return next(iter(numbers))
        remaining_ms = int((deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        pause_ms = min(interval_ms, max(1, remaining_ms))
        try:
            pages = list(page.context.pages)
            awake = next((p for p in pages if not p.is_closed()), None)
            if awake is None:
                sleep(pause_ms / 1000)
            else:
                # Playwright wait processes navigation/popup events.
                awake.wait_for_timeout(pause_ms)
        except Exception:
            # Closed editor tab? Keep inspecting other tabs until deadline.
            sleep(pause_ms / 1000)
    if fallback is not None:
        recovered = fallback()
        if recovered and re.fullmatch(r"\d{8,18}", recovered):
            return recovered
    print("NAVER_PUBLISH_RECEIPT_UNCONFIRMED_NO_RETRY")
    raise NaverPublicationUncertain("SUBMISSION_UNCERTAIN_DO_NOT_RETRY")


def _publish_diagnostics(page, responses):
    from gh_only.naver_daily_quota import daily_limit_message
    """Only safe status/flags; never expose session, raw HTML or post content."""
    flags = set()
    try:
        for tab in page.context.pages:
            if tab.is_closed():
                continue
            for frame in tab.frames:
                for selector in (".se-popup:visible", "[role=alert]:visible",
                                 "[role=alertdialog]:visible"):
                    loc = frame.locator(selector)
                    for i in range(min(loc.count(), 4)):
                        value = loc.nth(i).inner_text(timeout=500)
                        if daily_limit_message(value):
                            flags.add("DAILY_QUOTA")
                        for label, words in {
                            "AUTH": ("로그인", "인증"),
                            "RESTRICTION": ("제한", "보호조치", "비정상", "자동입력", "캡차"),
                            "PUBLISH_ERROR": ("발행 실패", "발행할 수 없", "오류", "다시 시도"),
                            "TEMPORARY": ("일시적", "잠시 후"),
                        }.items():
                            if any(word in value for word in words):
                                flags.add(label)
    except Exception:
        flags.add("DOM_UNAVAILABLE")
    print("NAVER_PUBLISH_DIAGNOSTIC " + json.dumps({
        "post_response_statuses": responses[-12:],
        "visible_alert_categories": sorted(flags),
    }))
    return flags


def publish_exactly_one(frame, page, *, expected_title=None, expected_link=None):
    """Allow only two deliberate '발행' clicks, then verify an actual post URL."""
    buttons = frame.get_by_role("button", name="발행", exact=True)
    if buttons.count() != 1 or not buttons.first.is_visible():
        raise RuntimeError("PUBLISH_BUTTON_NOT_UNIQUE")
    from gh_only import naver_daily_quota as quota
    if not quota.can_publish():
        raise quota.NaverDailyQuotaReached()
    buttons.first.click(timeout=7000)
    page.wait_for_timeout(1300)
    popup_buttons = frame.get_by_role("button", name="발행", exact=True)
    shown = [popup_buttons.nth(i) for i in range(min(popup_buttons.count(), 8))
             if popup_buttons.nth(i).is_visible()]
    if len(shown) < 2:
        if "DAILY_QUOTA" in _publish_diagnostics(page, []):
            quota.block_today()
            raise quota.NaverDailyQuotaReached(attempted=False)
        raise RuntimeError("PUBLISH_CONFIRMATION_NOT_VERIFIED")
    # Prefer explicit publish dialog buttons; never guess when ambiguous.
    # SmartEditor has both a top "publish_btn__..." toolbar button and
    # a final "confirm_btn__..." layer button. Select only the latter.
    confirm_candidates = [
        element for element in shown
        if any(token.startswith("confirm_btn__")
               for token in (element.get_attribute("class") or "").split())
    ]
    if len(confirm_candidates) != 1:
        print(f"PUBLISH_MODAL_DEBUG: visible={len(shown)} class_candidates={len(confirm_candidates)}")
        for i, element in enumerate(shown):
            try:
                # Log only static element class/role metadata, never page text,
                # cookies or post content.
                meta = element.evaluate("""e => ({
                    tag: e.tagName, cls: (e.className || '').slice(0,130),
                    parentClass: (e.parentElement?.className || '').slice(0,130),
                    grandparentClass: (e.parentElement?.parentElement?.className || '').slice(0,130),
                    role: e.getAttribute('role'), type: e.getAttribute('type')
                })""")
                print(f"PUBLISH_MODAL_BTN_{i}={json.dumps(meta,ensure_ascii=True)}")
            except Exception:
                print(f"PUBLISH_MODAL_BTN_{i}=UNAVAILABLE")
        raise RuntimeError("PUBLISH_CONFIRMATION_AMBIGUOUS")
    previous_numbers = _post_receipts_in_open_pages(page)
    baseline = None
    if expected_title and expected_link:
        try:
            baseline = _recent_public_posts()
            previous_numbers.update(baseline)
        except Exception:
            print("NAVER_PUBLIC_RECEIPT_BASELINE_UNAVAILABLE")
    started = datetime.now(timezone.utc)
    responses = []
    def observe(response):
        try:
            url = urlsplit(response.url)
            if (url.hostname in ("blog.naver.com", "m.blog.naver.com")
                    and response.request.method == "POST"
                    and re.search(r"post|publish|write|save", url.path, re.I)):
                if len(responses) < 20:
                    responses.append(int(response.status))
        except Exception:
            pass
    # Reserve immediately before final confirmation, including across KST midnight.
    quota.reserve()
    page.on("response", observe)
    try:
        try:
            confirm_candidates[0].click(timeout=7000)
        except Exception as exc:
            # A timeout can occur AFTER the click reached the browser.
            # Verify the outcome, never click a second time.
            print("NAVER_FINAL_CLICK_OUTCOME_UNCERTAIN")
        print("NAVER_PUBLISH_CONFIRM_CLICKED_AWAITING_RECEIPT")
        return wait_for_publication_receipt(
            page, previous_numbers=previous_numbers,
            fallback=lambda: _recover_public_receipt(
                baseline, expected_title, expected_link, started),
        )
    except NaverPublicationUncertain:
        flags = _publish_diagnostics(page, responses)
        if "DAILY_QUOTA" in flags:
            quota.block_today()
            raise quota.NaverDailyQuotaReached(attempted=True)
        raise
    finally:
        try:
            page.remove_listener("response", observe)
        except Exception:
            pass


def run(phase: str) -> int:
    try:
        state = safely_parse_state(os.environ.get("NAVER_BLOG_STORAGE_STATE_JSON", ""))
    except ValueError as exc:
        print(str(exc))
        return 3

    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(storage_state=state, locale="ko-KR")
            page = context.new_page()
            try:
                response = page.goto(
                    f"https://blog.naver.com/PostWriteForm.naver?blogId={BLOG_ID}",
                    wait_until="domcontentloaded",
                    timeout=35000,
                )
                page.wait_for_timeout(3000)
                if response is None or response.status >= 400:
                    raise RuntimeError("EDITOR_HTTP_ACCESS_FAILED")
                for frame in page.frames:
                    try:
                        popup = frame.locator("button.se-popup-button-cancel")
                        if popup.count() == 1 and popup.is_visible():
                            popup.click(timeout=4000)
                    except Exception:
                        pass
                page.wait_for_timeout(700)
                frame, title, body = get_editor_frame(page)
                print("AUTH_SESSION_OK; EDITOR_CONTROLS_FOUND")
                if phase == "probe":
                    print("EDITOR_READ_ONLY_SUCCESS")
                    return 0

                def meaningful_text(locator):
                    value = locator.inner_text()
                    for invisible in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\xa0"):
                        value = value.replace(invisible, "")
                    return value.strip()

                title_initial = meaningful_text(title)
                body_initial = meaningful_text(body)
                # SmartEditor displays placeholder copy inside its <p> even
                # when the module itself is marked se-is-empty.
                title_empty = frame.locator(".se-section-documentTitle .se-module.se-is-empty").count() == 1
                body_empty = frame.locator(".se-section-text .se-module.se-is-empty").count() == 1
                print(f"EDITOR_EMPTY_FLAGS: TITLE={title_empty} BODY={body_empty}; "
                      f"PLACEHOLDER_LENGTHS={len(title_initial)},{len(body_initial)}")
                if not title_empty or not body_empty:
                    raise RuntimeError("EDITOR_NOT_MARKED_EMPTY_STOP")
                # SmartEditor ONE uses focus-managed contenteditable, not an
                # editable <p> itself. Click the section to focus its editor,
                # then type through keyboard as a human would.
                title.click(timeout=10000)
                page.keyboard.insert_text(TEST_TITLE)
                page.wait_for_timeout(650)
                if TEST_TITLE not in title.inner_text():
                    raise RuntimeError("TITLE_INPUT_NOT_VERIFIED")
                body.click(timeout=10000)
                page.keyboard.insert_text(TEST_BODY)
                page.wait_for_timeout(800)
                if "GitHub 자동화" not in body.inner_text():
                    raise RuntimeError("BODY_INPUT_NOT_VERIFIED")
                print("TEST_CONTENT_FILLED")
                if phase == "draft":
                    print("DRAFT_ONLY_NO_PUBLISH_CLICK")
                    return 0

                log_no = publish_exactly_one(frame, page)
                print(f"POST_URL=https://blog.naver.com/{BLOG_ID}/{log_no}")
                print("PUBLISH_NAVIGATION_CONFIRMED")
                return 0
            except Exception as exc:
                # Never include browser/Playwright exception text: might expose URLs or private data.
                code = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                print(f"NAVER_BLOG_STOP={code}")
                return 4
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("probe", "draft", "publish"), required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.phase))
