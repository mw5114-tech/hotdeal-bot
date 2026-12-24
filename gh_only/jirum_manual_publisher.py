"""One Daangn publish attempt using the photo-first flow already verified live.

Caller is responsible for durable pre-click claim. This module never retries a
submit and does not mutate the queue. It returns verification evidence only.
"""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from gh_only.daangn_editor_probe import (
    parse_daangn_storage_state, DISCLOSURE, verify_link_in_one_paragraph,
)

TARGET = "https://cafe.daangn.com/i-gagyeog-mos-c/posts/new"
PREFIX = "/i-gagyeog-mos-c/posts/"
BOARD = "🔥 오늘의 핫딜"

# The restored workflow overrides the archived cafe; no old posts are moved.
RESTORED_CAFE = "https://cafe.daangn.com/hal-injeongbo-h"
RESTORED_BOARD = "🔥 할인정보"
RESTORED_BOARD_ID = "4P53JNbj"
BUSAN_CAFE = "https://cafe.daangn.com/f97o44"
BUSAN_BOARD = "🔥 오늘의 핫딜"
SAGEONSAG_CAFE = "https://cafe.daangn.com/busan-sageonsag"
SAGEONSAG_BOARD = "오늘의 핫딜"
# Owner requested a complete stop for this cafe on 2026-12-22.
SAGEONSAG_PUBLISH_PAUSED = True
# Owner-requested global posting stop, 2026-12-24. No Daangn live submit
# even if a legacy workflow/manual entrypoint still carries old enable flags.
DAANGN_GLOBAL_PUBLISH_PAUSED = True

def target_for_cafe(base_url: str) -> tuple[str, str]:
    """Use a fixed, known Daangn-owned cafe; never allow arbitrary destinations."""
    import os
    parsed = urlsplit(base_url)
    mirror = os.getenv("DAANGN_SAGEONSAG_MIRROR_MODE") == "true"
    busan = os.getenv("DAANGN_BUSAN_CAFE_MODE") == "true"
    if mirror and busan:
        raise RuntimeError("DAANGN_CAFE_MODE_CONFLICT")
    allowed = (("/busan-sageonsag",) if mirror else
               ("/f97o44",) if busan else ("/i-gagyeog-mos-c", "/hal-injeongbo-h"))
    if (parsed.scheme != "https" or parsed.hostname != "cafe.daangn.com"
            or parsed.port is not None or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path.rstrip("/") not in allowed):
        raise RuntimeError("DAANGN_CAFE_TARGET_NOT_APPROVED")
    prefix = parsed.path.rstrip("/") + "/posts/"
    return "https://cafe.daangn.com" + prefix + "new", prefix


def editor_navigation_reason(status, final_url: str, prefix: str) -> str | None:
    """Classify navigation without logging redirect query strings or account data."""
    if status == 401:
        return "DAANGN_EDITOR_AUTH_REQUIRED"
    if status == 403:
        return "DAANGN_EDITOR_ACCESS_DENIED"
    if status == 429:
        return "DAANGN_EDITOR_RATE_LIMITED"
    if status is None or status in (408, 500, 502, 503, 504):
        return "DAANGN_EDITOR_TEMPORARY_UNAVAILABLE"
    u = urlsplit(final_url)
    host = u.hostname or ""
    if status != 200:
        return "DAANGN_EDITOR_HTTP_UNEXPECTED"
    if (u.scheme == "https" and (host == "daangn.com" or host.endswith(".daangn.com"))
            and any(part.lower() in ("login", "signin", "sign-in") for part in u.path.split("/"))):
        return "DAANGN_EDITOR_AUTH_REQUIRED"
    if u.scheme == "https" and host == "cafe.daangn.com":
        if u.path == prefix + "new":
            return None
        if u.path.rstrip("/") == prefix.removesuffix("/posts/"):
            return "DAANGN_EDITOR_REDIRECTED_TO_CAFE"
    return "DAANGN_EDITOR_UNEXPECTED_DESTINATION"


def open_editor_before_submit(page, target, prefix, result, *, timeout_error):
    """One retry for transient HTTP/timeout only; never retry a redirect or denial."""
    for attempt in range(2):
        try:
            response = page.goto(target, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1800)
            status = response.status if response is not None else None
        except timeout_error:
            status = None
        reason = editor_navigation_reason(status, page.url, prefix)
        result["http_status"] = status
        path = urlsplit(page.url).path
        # Only known public cafe paths are persisted; never log auth URLs.
        result["page_path"] = path if path in (prefix + "new", prefix.removesuffix("/posts/")) else None
        result["editor_navigation_attempts"] = attempt + 1
        result["editor_navigation_reason"] = reason
        if reason is None:
            return
        if reason == "DAANGN_EDITOR_TEMPORARY_UNAVAILABLE" and attempt == 0:
            page.wait_for_timeout(7000)
            continue
        raise RuntimeError(reason)


def restored_board_label() -> str:
    """Exact board label observed on user's new cafe in a no-post probe."""
    import os
    if os.getenv("DAANGN_SAGEONSAG_MIRROR_MODE") == "true":
        label = os.getenv("DAANGN_CAFE_BOARD_LABEL")
        if label != SAGEONSAG_BOARD:
            raise RuntimeError("DAANGN_SAGEONSAG_BOARD_LABEL_UNVERIFIED")
        return label
    if os.getenv("DAANGN_BUSAN_CAFE_MODE") == "true":
        label = os.getenv("DAANGN_CAFE_BOARD_LABEL")
        if label != BUSAN_BOARD:
            raise RuntimeError("DAANGN_BUSAN_BOARD_LABEL_UNVERIFIED")
        return label
    if os.getenv("DAANGN_CAFE_RESTORED") == "true":
        label = os.getenv("DAANGN_CAFE_BOARD_LABEL")
        if label != RESTORED_BOARD:
            raise RuntimeError("DAANGN_CAFE_BOARD_LABEL_UNVERIFIED")
        return label
    return BOARD


def restored_live_gate() -> bool:
    """Require explicit channel approval and live enabled, never implicit."""
    import os
    general = all((
        os.getenv("DAANGN_CAFE_RESTORED") == "true",
        os.getenv("DAANGN_CAFE_PUBLISH_ENABLED") == "true",
        os.getenv("DAANGN_CAFE_PARTNERS_PERMISSION_CONFIRMED") == "true",
        os.getenv("DAANGN_PUBLISH_PAUSED") == "false",
        os.getenv("DAANGN_OFFICIAL_API_LINK_ENABLED") == "true",
        os.getenv("COUPANG_PARTNER_SUBID", "") == "",
    ))
    if os.getenv("DAANGN_SAGEONSAG_MIRROR_MODE") == "true":
        if SAGEONSAG_PUBLISH_PAUSED:
            return False
        return (general
                and os.getenv("DAANGN_BUSAN_CAFE_MODE") != "true"
                and os.getenv("DAANGN_SAGEONSAG_OWNER_PERMISSION") == "true"
                and os.getenv("DAANGN_CAFE_TARGET_URL") == SAGEONSAG_CAFE
                and os.getenv("DAANGN_CAFE_BOARD_LABEL") == SAGEONSAG_BOARD)
    if os.getenv("DAANGN_BUSAN_CAFE_MODE") == "true":
        return (general
                and os.getenv("DAANGN_BUSAN_OWNER_PERMISSION") == "true"
                and os.getenv("DAANGN_CAFE_TARGET_URL") == BUSAN_CAFE
                and os.getenv("DAANGN_CAFE_BOARD_LABEL") == BUSAN_BOARD)
    return (general
            and os.getenv("DAANGN_CAFE_TARGET_URL") == RESTORED_CAFE
            and os.getenv("DAANGN_CAFE_BOARD_LABEL") == RESTORED_BOARD)


def _busan_visibility_controls(page):
    # Actual authenticated editor inspected 2026-12-06: two native radios
    # named visibility, each nested in a label with exact Korean text.
    radios = page.locator('input[type="radio"][name="visibility"]')
    member = page.locator("label").filter(has_text=re.compile(r"^\s*멤버 공개\s*$"))
    public = page.locator("label").filter(has_text=re.compile(r"^\s*누구나\s*$"))
    if radios.count() != 2 or member.count() != 1 or public.count() != 1:
        raise RuntimeError("BUSAN_VISIBILITY_CONTROLS_NOT_VERIFIED")
    selector = 'input[type="radio"][name="visibility"]'
    m, p = member.locator(selector), public.locator(selector)
    if m.count() != 1 or p.count() != 1 or not member.is_visible() or not public.is_visible():
        raise RuntimeError("BUSAN_VISIBILITY_CONTROLS_NOT_VERIFIED")
    return member, m, p


def verify_busan_members_only(page):
    _, member, public = _busan_visibility_controls(page)
    if not member.is_checked() or public.is_checked():
        raise RuntimeError("BUSAN_MEMBER_VISIBILITY_NOT_SELECTED_NO_SUBMIT")
    return True


def select_busan_members_only(page):
    label, member, _ = _busan_visibility_controls(page)
    if not member.is_checked():
        label.click(timeout=5000)
    return verify_busan_members_only(page)


def deal_expired_before_submit(article: dict, reference=None) -> bool:
    """Keep 60-minute gate except explicitly user-replayed 94986-94990."""
    from datetime import datetime, timezone
    from gh_only.official_link_receipts import parse_timestamp
    raw = article.get("posted_at_utc")
    if not raw:
        return False  # existing caller enforces source-time provenance
    posted = parse_timestamp(raw)
    if posted is None:
        return True
    elapsed = ((reference or datetime.now(timezone.utc)) - posted).total_seconds()
    if elapsed < 3600:
        return False
    return not (article.get("manual_replay_approved") is True
                and article.get("source_id") in (94986, 94987, 94988, 94989, 94990))


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def board_label_visible(content: str, board_label: str) -> bool:
    """Verify the actual selected board label after submit, not the retired board."""
    label = norm(board_label).removeprefix("🔥").replace("\ufe0f", "")
    return bool(label and label in norm(content))


def wait_for_restored_board(page) -> None:
    """Wait for the editor to populate the unique exact board option."""
    page.wait_for_function("""label => {
      const boards = document.querySelectorAll("select");
      return boards.length === 1 &&
        Array.from(boards[0].options).filter(o => o.textContent.trim() === label).length === 1;
    }""", arg=RESTORED_BOARD, timeout=15000)


def restored_board_href_matches(href: str | None) -> bool:
    """Verify the actual post breadcrumb's stable board ID across label renames."""
    if not isinstance(href, str) or not href:
        return False
    try:
        link = urlsplit(urljoin(RESTORED_CAFE, href))
    except ValueError:
        return False
    return bool(
        link.scheme == "https" and link.netloc == "cafe.daangn.com"
        and not link.query and not link.fragment
        and re.fullmatch(r"/hal-injeongbo-h/boards/[^/]+-" + RESTORED_BOARD_ID, link.path)
    )


def restored_published_board_verified(page) -> bool:
    # Sidebar and cafe title also contain "할인정보"; only the post's breadcrumb
    # establishes which board actually owns this publication.
    link = page.locator('[aria-label="Breadcrumb"] a[href*="/hal-injeongbo-h/boards/"]')
    return link.count() == 1 and restored_board_href_matches(link.get_attribute("href"))


def format_daangn_publish_title(title: str, *, mirror: bool = False) -> str:
    """Use the cafe title prefix without changing the shared draft or mirror."""
    if mirror:
        return title
    prefix = "[🔥핫딜]"
    legacy_prefix = "[쿠팡🔥핫딜]"
    if title.startswith(legacy_prefix):
        return prefix + title[len(legacy_prefix):]
    if title.startswith(prefix):
        return title
    return f"{prefix} {title}"


def fit_title_to_limit(title: str, max_length: int) -> str:
    """Preserve the [NN%할인] suffix when Daangn limits post title length."""
    if not isinstance(max_length, int) or max_length < 20 or max_length > 200:
        raise ValueError("UNSAFE_DAANGN_TITLE_LIMIT")
    if len(title) <= max_length:
        return title
    discount = re.search(r" (\[\d+%할인\])$", title)
    if discount:
        suffix = discount.group(0)
        keep = max_length - len(suffix)
        if keep < 15:
            raise ValueError("DAANGN_TITLE_LIMIT_TOO_SHORT_FOR_DISCOUNT")
        return title[:keep].rstrip() + suffix
    return title[:max_length].rstrip()


def choose_editor_submit_index(candidates: list[dict]) -> int | None:
    """Choose only one visible exact-label button positioned below editor top."""
    eligible = [row["index"] for row in candidates
                if row.get("visible") and row.get("below_editor")]
    return eligible[0] if len(eligible) == 1 else None


def leading_image_ui_prefix(observed: str, body: str) -> str | None:
    """Allow short image-control text BEFORE otherwise exact post content.

    The rich editor can prepend UI labels to an image node. Reject any
    substitution, insertion within body, changed footer, or excessive prefix.
    """
    actual, expected = norm(observed), norm(body)
    if actual == expected:
        return ""
    if not actual.endswith(expected):
        return None
    prefix = actual[:-len(expected)]
    return prefix if 0 < len(prefix) <= 60 else None


def validate_editor_copy(editor, body: str, url: str, image,
                         *, chart_attached: bool = False) -> bool:
    observed = editor.inner_text().strip()
    prefix = leading_image_ui_prefix(observed, body)
    # With two image nodes, ProseMirror can introduce image UI labels between
    # title and reference. Compare actual text paragraphs, never ignore a
    # missing or changed price/link/disclosure line.
    if chart_attached:
        # The editor inserts invisible spacer paragraphs around images.
        # Preserve the original strict text-suffix check: an image UI prefix
        # of at most 60 characters is allowed, but the COMPLETE post text
        # must remain unchanged and in sequence. Also verify the actual
        # image DOM position separately; never accept a chart at the end.
        exact = prefix is not None
        disclosure_last = editor.evaluate(r"""e =>
          [...e.children].filter(x=>x.matches('p'))
          .map(x=>x.innerText.trim()).filter(Boolean).at(-1)""") == DISCLOSURE
    else:
        exact = prefix is not None
        disclosure_last = observed.rstrip().endswith(DISCLOSURE)
    url_one_node = editor.evaluate("""(e,url) => {
      const walker=document.createTreeWalker(e,NodeFilter.SHOW_TEXT);
      let n;while((n=walker.nextNode())){
        if(n.textContent.includes(url))return true;
      }
      return false;
    }""", url)
    return bool(
        exact
        and observed.count(url) == 1
        and disclosure_last
        and url_one_node
        and verify_link_in_one_paragraph(editor, url)
        and (not chart_attached or _chart_between_product_and_reference(editor))
        and image.count() == (2 if chart_attached else 1)
        and image.evaluate_all(
            "(nodes)=>nodes.every(e=>e.complete&&e.naturalWidth>0)"
        )
    )


def _chart_between_product_and_reference(editor) -> bool:
    """Strict DOM order: first body line -> chart image -> price reference."""
    return bool(editor.evaluate(r"""root => {
      const imgs = [...root.querySelectorAll('img')];
      const ps = [...root.querySelectorAll('p')];
      const product = ps.find(p => /^\[(?:\d+%할인|1% 미만 저렴|할인율 확인 중)\]/.test(
          (p.innerText || '').trim()));
      const price = ps.find(p => (p.innerText || '').includes('💸 '));
      if (imgs.length !== 2 || !product || !price) return false;
      const follows = (a,b) => !!(a.compareDocumentPosition(b) & 4);
      return follows(product,imgs[1]) && follows(imgs[1],price);
    }"""))


SUBMIT_CONFIRM_WAIT_SECONDS = 45
PUBLISHED_FORMAT_WAIT_SECONDS = 20


def published_post_url(url: str, prefix: str) -> str | None:
    """Never confuse the editor, board/feed, or another cafe with a published post."""
    try:
        dest = urlsplit(url)
        slug = dest.path.removeprefix(prefix)
        if (dest.scheme == "https" and dest.netloc == "cafe.daangn.com"
                and dest.path.startswith(prefix) and slug
                and "/" not in slug and slug not in ("new", "edit", "search")):
            return url
    except (TypeError, ValueError):
        pass
    return None


def classify_submit_message(message: str) -> str | None:
    """Allowlisted reasons only: never record raw UI text, response bodies or tokens."""
    if not isinstance(message, str):
        return None
    value = " ".join(message.lower().split())[:1000]
    compact = re.sub(r"\s+", "", value)
    if (re.search(r"(하루|일일|오늘|1일|24시간).{0,35}(제한|초과|최대|까지만|쓸수|작성할수|등록할수)", compact)
            or re.search(r"(?:daily|24h|per[ _-]day).{0,15}(?:limit|quota|exceeded)", value)
            or re.search(r"(하루|일일|오늘|1일|24시간).{0,25}(횟수|개까지만|개이상|개까지)", compact)):
        return "DAANGN_SUBMIT_DAILY_LIMIT"
    if (re.search(r"(너무많은요청|요청횟수.{0,15}(초과|제한)|잠시후다시시도|연속.{0,12}(작성|등록).{0,15}제한)", compact)
            or re.search(r"rate[ _-]limit|too[ _-]many[ _-]requests|too[ _-]frequent", value)
            or re.search(r"(너무자주|너무빠르|짧은시간|연속).{0,25}(글|게시|작성|등록|요청)|(?:글|게시|작성|등록|요청).{0,25}(너무자주|너무빠르|짧은시간)", compact)):
        return "DAANGN_SUBMIT_RATE_LIMITED"
    if (re.search(r"(로그인.{0,12}(필요|해주세요|해주시|다시)|세션.{0,10}만료)", compact)
            or "unauthenticated" in value or "unauthorized" in value or "authentication required" in value):
        return "DAANGN_SUBMIT_AUTH_REQUIRED"
    if (re.search(r"(작성|글쓰기|게시글|게시물|계정|이용).{0,20}(권한이없|권한이필요|제한되|제한중|정지|차단|금지|할수없)", compact)
            or re.search(r"permission[ _-]denied|access[ _-]denied|forbidden|post[ _-]restricted", value)
            or re.search(r"(운영정책|이용정책|이용수칙|비정상적인활동|스팸).{0,35}(제한|차단|작성|등록|금지)", compact)):
        return "DAANGN_SUBMIT_ACCESS_RESTRICTED"
    if (re.search(r"(작성|등록|게시|저장|요청|처리).{0,20}(실패|오류)|오류가발생|문제가발생", compact)
            or re.search(r"(internal[ _-]server[ _-]error|failed[ _-]to[ _-]publish|post[ _-](?:creation|create)[ _-]failed)", value)
            or re.search(r"(글|게시글|게시물|등록|작성).{0,20}(안됐|안되었|되지않|할수없|못했|못하)", compact)):
        return "DAANGN_SUBMIT_REJECTED"
    return None


# Generic markers only, never publish the raw toast/response in this public repo.
_SUBMIT_NOTICE_MARKERS = {
    "POST": r"게시글|게시물|글쓰기|글작성|등록|post",
    "LIMIT": r"제한|한도|초과|최대|quota|limit|exceed",
    "DAILY": r"하루|오늘|일일|24시간|daily",
    "FREQUENCY": r"너무자주|너무빠르|연속|짧은시간|frequent",
    "RETRY_LATER": r"잠시|다시시도|나중에|retry|tryagain",
    "FAILURE": r"실패|오류|문제|되지않|할수없|못했|error|fail",
    "SUCCESS": r"등록되었|등록됐|작성완료|등록완료|게시완료|success",
    "ACCESS": r"권한|로그인|인증|세션|permission|auth",
    "POLICY": r"운영정책|이용정책|비정상|스팸|신고|policy|spam",
    "VALIDATION": r"입력|형식|필수|유효|validation|invalid|required",
    "LINK": r"링크|주소|url|link",
    "IMAGE": r"이미지|사진|첨부|업로드|image|upload",
    "NETWORK": r"네트워크|연결|서버|network|server",
    "DUPLICATE": r"중복|같은글|동일|duplicate",
    "WAIT": r"기다려|로딩|처리중|등록중|작성중|loading|processing",
}


def notice_markers(message):
    compact = re.sub(r"\s+", "", message.lower())[:1000] if isinstance(message, str) else ""
    return {label for label, pattern in _SUBMIT_NOTICE_MARKERS.items()
            if re.search(pattern, compact)}


def _cafe_mutation(request) -> bool:
    """Observe only first-party write requests; log neither URLs nor payloads."""
    try:
        host = urlsplit(request.url).hostname or ""
        return (host == "daangn.com" or host.endswith(".daangn.com")) and (
            request.method in ("POST", "PUT", "PATCH")
            and request.resource_type in ("xhr", "fetch", "document")
        )
    except (AttributeError, ValueError):
        return False


def _response_error_messages(payload):
    """Inspect bounded known error fields in a JSON envelope, not arbitrary data."""
    if not isinstance(payload, dict):
        return []
    values = []
    for key in ("error", "errors", "message", "errorMessage", "code", "errorCode"):
        value = payload.get(key)
        for item in (value[:5] if isinstance(value, list) else [value]):
            if isinstance(item, str):
                values.append(item[:1000])
            elif isinstance(item, dict):
                values.extend(item[k][:1000] for k in ("message", "code", "errorMessage")
                              if isinstance(item.get(k), str))
    # Some APIs send a success=false envelope with a nested error object.
    if isinstance(payload.get("data"), dict) and payload.get("success") is False:
        values.extend(_response_error_messages({k: v for k, v in payload["data"].items()
                                                if k != "data"}))
    # The platform can wrap GraphQL or server-action errors in data/results.
    # Traverse only bounded object/list envelopes; emit only error-field
    # values for classification (never log these raw values).
    for key in ("data", "result", "results", "response"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            for name in ("error", "errors", "message", "errorMessage", "code", "errorCode"):
                v = nested.get(name)
                if isinstance(v, str):
                    values.append(v[:1000])
                elif isinstance(v, dict):
                    values.extend(v[k][:1000] for k in ("message", "code") if isinstance(v.get(k), str))
                elif isinstance(v, list):
                    for item in v[:5]:
                        if isinstance(item, dict):
                            values.extend(item[k][:1000] for k in ("message", "code") if isinstance(item.get(k), str))
    return values[:20]


def server_action_error_messages(raw):
    """Next-style server actions can return HTTP 200 with a text/RSC error envelope."""
    import json
    if not isinstance(raw, str):
        return []
    messages = []
    # Only named error/message/code fields in the RSC stream. Do not search
    # arbitrary serialized page/article content or expose response text.
    pattern = r'"(?:errorMessage|message|errorCode|code|error)"\s*:\s*("(?:\\.|[^"\\]){1,1000}")'
    for match in re.finditer(pattern, raw[:65536]):
        try:
            value = json.loads(match.group(1))
            if isinstance(value, str):
                messages.append(value[:1000])
        except (TypeError, ValueError):
            pass
        if len(messages) >= 20:
            break
    return messages


class SubmitObservation:
    """Read-only evidence after the ONE submit click, safe for Actions logs."""
    def __init__(self):
        self.http_statuses = set()
        self.ui_reasons = set()
        self.api_reasons = set()
        self.ui_markers = set()
        self.api_markers = set()
        self.response_formats = set()
        self.dialog_types = set()
        self.failed_requests = 0
        self.click_error = None
        self.initial_alerts = set()
        self.observed_alerts = False
        self.landing = None
        self.redirect_receipt = None

    @staticmethod
    def visible_messages(page):
        try:
            return page.locator(
                '[role="alert"],[role="status"],[aria-live="assertive"],'
                '[data-sonner-toast],[data-radix-toast-root],[data-toast],[role="dialog"]'
            ).evaluate_all("""nodes => nodes.filter(n => n.getClientRects().length &&
                getComputedStyle(n).visibility !== 'hidden')
                .map(n => (n.innerText || '').slice(0,1000)).filter(Boolean).slice(0,15)""")
        except Exception:
            return []

    def attach(self, page, prefix):
        self.initial_alerts = set(self.visible_messages(page))
        def response_seen(response):
            try:
                if not _cafe_mutation(response.request):
                    return
                self.http_statuses.add(response.status)
                location = response.headers.get("location")
                if location and 200 <= response.status < 400:
                    candidate = published_post_url(urljoin(response.url, location), prefix)
                    if candidate:
                        self.redirect_receipt = candidate
            except Exception:
                pass
        def request_finished(request):
            try:
                if not _cafe_mutation(request):
                    return
                response = request.response()
                if response is None:
                    return
                media = response.headers.get("content-type", "").lower()
                format_kind = ("JSON" if "json" in media else "SERVER_ACTION" if "text/x-component" in media
                               else "TEXT" if "text/plain" in media else "OTHER")
                self.response_formats.add(format_kind)
                length = response.headers.get("content-length")
                if length and int(length) > 65536:
                    return
                if format_kind == "JSON":
                    messages = _response_error_messages(response.json())
                elif format_kind in ("SERVER_ACTION", "TEXT"):
                    messages = server_action_error_messages(response.text())
                else:
                    return
                for message in messages:
                    self.api_markers.update(notice_markers(message))
                    reason = classify_submit_message(message)
                    if reason:
                        self.api_reasons.add(reason)
            except Exception:
                pass
        def request_failed(request):
            if _cafe_mutation(request):
                self.failed_requests += 1
        def dialog_seen(dialog):
            try:
                self.dialog_types.add(dialog.type)
                self.ui_markers.update(notice_markers(dialog.message))
                reason = classify_submit_message(dialog.message)
                if reason:
                    self.ui_reasons.add(reason)
                # Never auto-confirm a site warning or repeat its submit action.
                dialog.dismiss()
            except Exception:
                pass
        page.on("response", response_seen)
        page.on("requestfinished", request_finished)
        page.on("requestfailed", request_failed)
        page.on("dialog", dialog_seen)

    def sample(self, page, prefix):
        for message in self.visible_messages(page):
            if message not in self.initial_alerts:
                self.observed_alerts = True
                self.ui_markers.update(notice_markers(message))
                reason = classify_submit_message(message)
                if reason:
                    self.ui_reasons.add(reason)
        try:
            path = urlsplit(page.url).path
            if published_post_url(page.url, prefix):
                self.landing = "POST"
            elif path == prefix + "new" and urlsplit(page.url).netloc == "cafe.daangn.com":
                self.landing = "EDITOR"
            elif urlsplit(page.url).netloc == "cafe.daangn.com":
                self.landing = "CAFE_OTHER_PAGE"
            else:
                self.landing = "OTHER_OR_UNAVAILABLE"
        except Exception:
            self.landing = "OTHER_OR_UNAVAILABLE"

    def reason(self):
        # Prefer explicit, allowlisted site feedback. A status is only a hint
        # from first-party writes, not proof of which request rejected the post.
        for reason in ("DAANGN_SUBMIT_DAILY_LIMIT", "DAANGN_SUBMIT_RATE_LIMITED",
                       "DAANGN_SUBMIT_AUTH_REQUIRED", "DAANGN_SUBMIT_ACCESS_RESTRICTED",
                       "DAANGN_SUBMIT_REJECTED"):
            if reason in self.ui_reasons or reason in self.api_reasons:
                return reason
        if "confirm" in self.dialog_types or "prompt" in self.dialog_types:
            return "DAANGN_SUBMIT_CONFIRMATION_REQUIRED"
        if 429 in self.http_statuses:
            return "DAANGN_SUBMIT_HTTP_429"
        if 401 in self.http_statuses or 403 in self.http_statuses:
            return "DAANGN_SUBMIT_HTTP_ACCESS_DENIED"
        return "DAANGN_SUBMIT_OUTCOME_UNCERTAIN"

    def evidence(self):
        return {"landing": self.landing, "http_statuses": sorted(self.http_statuses),
                "ui_reasons": sorted(self.ui_reasons), "api_reasons": sorted(self.api_reasons),
                "ui_markers": sorted(self.ui_markers), "api_markers": sorted(self.api_markers),
                "response_formats": sorted(self.response_formats),
                "dialog_types": sorted(self.dialog_types), "new_alert_observed": self.observed_alerts,
                "failed_requests": self.failed_requests, "click_error": self.click_error,
                "server_redirect_receipt": self.redirect_receipt is not None,
                "reason": self.reason()}


def wait_for_post_after_submit(page, prefix, observation, *, wait_seconds=SUBMIT_CONFIRM_WAIT_SECONDS):
    """Wait/poll read-only; no second click, even on a timeout or a rejection."""
    for attempt in range(int(wait_seconds * 2) + 1):
        observation.sample(page, prefix)
        destination = published_post_url(page.url, prefix)
        if destination:
            return destination
        # An explicit rejection or confirmation dialog is not a slow redirect.
        if attempt >= 4 and (observation.ui_reasons
                             or "confirm" in observation.dialog_types
                             or "prompt" in observation.dialog_types):
            break
        if attempt < int(wait_seconds * 2):
            page.wait_for_timeout(500)
    # A genuine same-cafe Location from a first-party write may survive
    # a lost browser navigation. GET the RECEIPT only; never submit again.
    if observation.redirect_receipt:
        try:
            page.goto(observation.redirect_receipt, wait_until="domcontentloaded", timeout=12000)
            observation.sample(page, prefix)
            return published_post_url(page.url, prefix)
        except Exception:
            return None
    return None


def read_published_format(page, article, post_title, board_label, target, chart):
    content = page.locator("body").inner_text(timeout=2500)
    if article.get("muse_rewrite_pending") is True:
        selector = 'a[href*="www.coupang.com/vp/products/"]'
    elif article.get("official_link_receipt") is not None:
        selector = 'a[href*="link.coupang.com/a/"]'
    else:
        selector = 'a[href*="/re/AFFSDP"]'
    hrefs = page.locator(selector).evaluate_all("(nodes)=>nodes.map(n=>n.getAttribute('href'))")
    same_link = len(hrefs) == 1 and hrefs[0] == article["candidate_url"]
    if same_link and selector == 'a[href*="/re/AFFSDP"]':
        same_link = parse_qs(urlsplit(hrefs[0]).query).get("itemId") == [article["item_id"]]
    return {
        "affiliate_href_full": same_link,
        "photo_visible": page.locator('img[alt^="Post image"]').evaluate_all(
            "(nodes,minCount)=>nodes.filter(e=>e.complete&&e.naturalWidth>0&&e.naturalHeight>0).length>=minCount",
            2 if chart is not None else 1),
        "footer_verified": all(term in content for term in (
            "※ 실시간 핫딜 특성상", "카페 가입 알림 설정하고 꿀템 챙겨가세요.", DISCLOSURE)),
        "title_visible": post_title in content,
        "board_verified": (restored_published_board_verified(page) if target == RESTORED_CAFE + "/posts/new"
                           else board_label_visible(content, board_label)),
    }


def wait_for_published_format(page, article, post_title, board_label, target, chart, *,
                              wait_seconds=PUBLISHED_FORMAT_WAIT_SECONDS):
    """Images/breadcrumb/link may hydrate after the navigation; verify as before."""
    expected_path = urlsplit(page.url).path
    deadline = time.monotonic() + wait_seconds
    evidence = {key: False for key in ("affiliate_href_full", "photo_visible",
                                        "footer_verified", "title_visible", "board_verified")}
    while True:
        try:
            if urlsplit(page.url).path != expected_path or urlsplit(page.url).netloc != "cafe.daangn.com":
                raise RuntimeError("PUBLISHED_POST_NAVIGATION_CHANGED")
            evidence = read_published_format(page, article, post_title, board_label, target, chart)
        except Exception:
            # A navigation/rendering race is not a failed publish. Read again.
            evidence = dict.fromkeys(evidence, False)
        if all(evidence.values()) or time.monotonic() >= deadline:
            return evidence
        page.wait_for_timeout(750)


def publish_one(article: dict, state_secret: str | None = None,
                *, dry_run: bool = False) -> dict:
    """Attempt exactly one submission. Caller already persisted claim."""
    if DAANGN_GLOBAL_PUBLISH_PAUSED and not dry_run:
        return {
            "status": "ABORTED_BEFORE_SUBMIT",
            "source_id": article.get("source_id"), "submit_attempted": False,
            "post_url": None, "failure_stage": "OWNER_PUBLISH_PAUSED",
            "error_reason": "DAANGN_GLOBAL_PUBLISH_PAUSED",
        }
    import os
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

    busan = os.getenv("DAANGN_BUSAN_CAFE_MODE") == "true"
    mirror = os.getenv("DAANGN_SAGEONSAG_MIRROR_MODE") == "true"
    if busan or mirror or os.getenv("DAANGN_CAFE_RESTORED") == "true":
        if not restored_live_gate():
            raise RuntimeError("DAANGN_CAFE_PARTNERS_PERMISSION_NOT_CONFIRMED")
        expected_target = SAGEONSAG_CAFE if mirror else BUSAN_CAFE if busan else RESTORED_CAFE
        if mirror and article.get("mirror_exact_assets") is not True:
            raise RuntimeError("SAGEONSAG_EXACT_ORIGINAL_PAYLOAD_REQUIRED")
        if os.getenv("DAANGN_CAFE_TARGET_URL") != expected_target:
            raise RuntimeError("DAANGN_CAFE_RESTORED_TARGET_MISMATCH")
        if busan:
            from gh_only.jirum_manual_queue import busan_discount_eligible
            if not busan_discount_eligible(article):
                raise RuntimeError("DAANGN_BUSAN_DISCOUNT_NOT_VERIFIED_OVER_30")
        from gh_only.coupang_partners_api import issued_link_url
        receipt = article.get("official_link_receipt")
        if (not isinstance(receipt, dict)
                or receipt.get("issued_by") != "COUPANG_PARTNERS_API"
                or "subid_requested" not in receipt
                or receipt.get("subid_requested") is not None
                or receipt.get("partners_link") != article.get("candidate_url")
                or not issued_link_url(article.get("candidate_url"))):
            raise RuntimeError("DAANGN_CAFE_OFFICIAL_API_LINK_REQUIRED")
    target, prefix = target_for_cafe(
        os.getenv("DAANGN_CAFE_TARGET_URL",
                  "https://cafe.daangn.com/i-gagyeog-mos-c")
    )
    board_label = restored_board_label()
    result = {
        "status": "NOT_STARTED",
        "source_id": article["source_id"],
        "submit_attempted": False,
        "post_url": None,
        "photo_uploaded_first": False,
        "photo_upload_completed": False,
        "failure_stage": "INITIALIZING",
    }
    try:
        result["failure_stage"] = "LOAD_DAANGN_SESSION"
        state = parse_daangn_storage_state(
            state_secret if state_secret is not None else os.getenv("DAANGN_CAFE_STORAGE_STATE_JSON", "")
        )
        with sync_playwright() as p:
            result["failure_stage"] = "LAUNCH_BROWSER"
            browser = p.chromium.launch(headless=True)
            try:
                # Use the actual Korean price-history graph for this exact SKU.
                from gh_only.lowchart_chart_capture import capture_chart_image
                from gh_only.lowchart_shared_bundle import local_verified_chart
                if mirror:
                    # No second Lowchart query or regenerated image.
                    chart = article.get("chart_image")
                    if chart is not None and not chart.is_file():
                        raise RuntimeError("SAGEONSAG_ORIGINAL_CHART_MISSING")
                else:
                    chart = local_verified_chart(
                        article.get("chart_identity"), article["image"].parent,
                        article.get("source_id"),
                    )
                    if chart is None:
                        chart = capture_chart_image(
                            browser, article.get("chart_identity"), article["image"].parent,
                            article.get("source_id"),
                        )
                article["chart_image"] = chart
                result["chart_captured"] = chart is not None
                result["chart_kind"] = ("lowchart_native_history_graph"
                                        if chart is not None else None)
                result["failure_stage"] = "OPEN_DAANGN_PAGE"
                ctx = browser.new_context(
                    storage_state=state, locale="ko-KR",
                    viewport={"width": 1366, "height": 950},
                )
                page = ctx.new_page()
                open_editor_before_submit(
                    page, target, prefix, result, timeout_error=PlaywrightTimeout
                )
                result["failure_stage"] = "SELECT_BOARD"
                if target == RESTORED_CAFE + "/posts/new":
                    wait_for_restored_board(page)
                board = page.locator("select")
                if board.count() != 1:
                    raise RuntimeError("BOARD_NOT_UNIQUE")
                board.select_option(label=board_label)
                if board.locator("option:checked").inner_text().strip() != board_label:
                    raise RuntimeError("WRONG_BOARD")
                if busan:
                    result["failure_stage"] = "SELECT_BUSAN_MEMBER_VISIBILITY"
                    result["busan_members_only_selected"] = select_busan_members_only(page)
                result["failure_stage"] = "FIND_EDITOR"
                editor = page.locator("div.ProseMirror[contenteditable=true]")
                if editor.count() != 1:
                    raise RuntimeError("EDITOR_NOT_UNIQUE")
                result["failure_stage"] = "VERIFY_IMAGE_FILE"
                photo = article.get("image")
                if photo is None or not photo.is_file():
                    raise RuntimeError("PRODUCT_PHOTO_NOT_AVAILABLE")
                result["failure_stage"] = "UPLOAD_IMAGE"
                add_image = page.get_by_role("button", name="이미지 추가")
                if add_image.count() != 1:
                    raise RuntimeError("IMAGE_UPLOAD_BUTTON_NOT_UNIQUE")
                with page.expect_file_chooser(timeout=11000) as chooser:
                    add_image.click(timeout=7000)
                chooser.value.set_files(str(photo))
                image = editor.locator("img")
                image.first.wait_for(state="visible", timeout=18000)
                page.wait_for_function("""() => {
                  const img=document.querySelector('div.ProseMirror[contenteditable=true] img');
                  return !!img && img.complete && img.naturalWidth > 0;
                }""", timeout=18000)
                if image.count() != 1:
                    raise RuntimeError("IMAGE_AMBIGUOUS")
                # The editor displays a local preview before the image is
                # uploaded. Verified with a no-submit probe: submit became
                # enabled at ~2 seconds while the '준비중' upload label remained;
                # the upload actually finished at ~7 seconds. A click before
                # then creates a post with no product photo.
                result["failure_stage"] = "WAIT_IMAGE_UPLOAD_FINISH"
                page.wait_for_function("""() => {
                  const e=document.querySelector('div.ProseMirror[contenteditable=true]');
                  const img=e && e.querySelector('img');
                  return !!img && img.complete && img.naturalWidth>0 &&
                      !(e.innerText||'').includes('준비중');
                }""", timeout=35000)
                result["photo_upload_completed"] = True
                result["photo_uploaded_first"] = True
                # The successful live test put photo FIRST then appended text.
                result["failure_stage"] = "WRITE_EDITOR_BODY"
                editor.click()
                editor.press("ControlOrMeta+End")
                editor.press("Enter")
                lines = article["body"].split("\n")
                # Daangn's current image toolbar APPENDS a new image at the
                # end of ProseMirror regardless of the native caret position.
                # Therefore type the product name first; append its chart;
                # then focus the empty paragraph AFTER that chart and type
                # the remaining reference/price/notice/link/footer there.
                # Without an optional chart the original writing path remains.
                lines = article["body"].split("\n")
                if chart is None:
                    for i, line in enumerate(lines):
                        if line:
                            page.keyboard.insert_text(line)
                        if i < len(lines) - 1:
                            page.keyboard.press("Enter")
                else:
                    if not lines or not lines[0].strip():
                        raise RuntimeError("DAANGN_PRODUCT_NAME_LINE_MISSING")
                    page.keyboard.insert_text(lines[0])
                    result["failure_stage"] = "UPLOAD_OPTIONAL_PRICE_CHART"
                    add_image = page.get_by_role("button", name="이미지 추가")
                    if add_image.count() != 1:
                        raise RuntimeError("CHART_IMAGE_BUTTON_NOT_UNIQUE")
                    with page.expect_file_chooser(timeout=11000) as chooser:
                        add_image.click(timeout=7000)
                    chooser.value.set_files(str(chart.resolve()))
                    page.wait_for_function("""() => {
                      const e=document.querySelector('div.ProseMirror[contenteditable=true]');
                      const imgs=e && [...e.querySelectorAll('img')];
                      return imgs && imgs.length===2 && imgs.every(
                        img=>img.complete&&img.naturalWidth>0) &&
                        !(e.innerText||'').includes('준비중');
                    }""", timeout=35000)
                    result["chart_upload_completed"] = True
                    result["failure_stage"] = "FOCUS_PARAGRAPH_AFTER_CHART"
                    trailing = editor.locator("p").last
                    after_chart = editor.evaluate(r"""root => {
                      const imgs = [...root.querySelectorAll('img')];
                      const ps = [...root.querySelectorAll('p')];
                      if(imgs.length!==2 || !ps.length) return false;
                      const tail=ps[ps.length-1], img=imgs[1];
                      return !!(img.compareDocumentPosition(tail) & 4)
                        && !(tail.innerText||'').trim();
                    }""")
                    if not after_chart:
                        raise RuntimeError("DAANGN_NO_EMPTY_PARAGRAPH_AFTER_CHART")
                    trailing.click(timeout=7000)
                    result["failure_stage"] = "WRITE_EDITOR_BODY"
                    for index, line in enumerate(lines[1:]):
                        if line:
                            page.keyboard.insert_text(line)
                        if index < len(lines[1:]) - 1:
                            page.keyboard.press("Enter")
                page.keyboard.press("Enter")
                result["failure_stage"] = "WRITE_TITLE"
                title_input = page.locator('input[placeholder="제목을 입력해주세요."]')
                if title_input.count() != 1:
                    raise RuntimeError("TITLE_NOT_UNIQUE")
                original_title = format_daangn_publish_title(article["title"], mirror=mirror)
                html_max_length = title_input.get_attribute("maxlength")
                max_length = (
                    int(html_max_length) if html_max_length
                    and html_max_length.isdecimal() else None
                )
                if mirror and max_length and len(original_title) > max_length:
                    raise RuntimeError("SAGEONSAG_TITLE_LIMIT_WOULD_CHANGE_ORIGINAL")
                post_title = (
                    fit_title_to_limit(original_title, max_length)
                    if max_length and len(original_title) > max_length
                    else original_title
                )
                title_input.fill(post_title)
                page.wait_for_timeout(1200)
                observed_title = title_input.input_value()
                result["title_checks"] = {
                    "original_length": len(original_title),
                    "html_max_length": max_length,
                    "attempted_length": len(post_title),
                    "observed_length": len(observed_title),
                    "matched": observed_title == post_title,
                }
                if mirror and observed_title != post_title:
                    raise RuntimeError("SAGEONSAG_TITLE_WOULD_CHANGE_ORIGINAL")
                if observed_title != post_title:
                    # When React or a maxlength rule silently clips a title,
                    # derive the real limit from the observed prefix and retry
                    # once, preserving the discount suffix.
                    if (len(observed_title) >= 20 and
                        post_title.startswith(observed_title) and
                        len(observed_title) < len(post_title)):
                        post_title = fit_title_to_limit(
                            original_title, len(observed_title)
                        )
                    title_input.fill(post_title)
                    page.wait_for_timeout(700)
                    result["title_checks"]["retried_length"] = len(post_title)
                    result["title_checks"]["matched_after_retry"] = (
                        title_input.input_value() == post_title
                    )
                if title_input.input_value() != post_title:
                    raise RuntimeError("TITLE_NOT_VERIFIED")
                result["failure_stage"] = "VERIFY_EDITOR_BODY"
                # Store booleans/counts only, never the editable page contents.
                observed = editor.inner_text().strip()
                result["editor_checks"] = {
                    "normalized_body_equal": norm(observed) == norm(article["body"]),
                    "body_is_exact_suffix": norm(observed).endswith(norm(article["body"])),
                    "leading_image_ui_prefix_length": len(
                        leading_image_ui_prefix(observed, article["body"]) or ""
                    ),
                    "leading_image_ui_prefix_present": bool(
                        leading_image_ui_prefix(observed, article["body"])
                    ),
                    "candidate_url_count": observed.count(article["candidate_url"]),
                    "link_row_contiguous": verify_link_in_one_paragraph(
                        editor, article["candidate_url"]
                    ),
                    "disclosure_last": (
                        editor.evaluate(r"""e => [...e.children].filter(x=>x.matches('p'))
                            .map(x=>x.innerText.trim()).filter(Boolean).at(-1)""") == DISCLOSURE
                        if chart is not None else observed.rstrip().endswith(DISCLOSURE)
                    ),
                    "image_count": image.count(),
                    "chart_captured": chart is not None,
                    "chart_between_name_and_reference": (
                        _chart_between_product_and_reference(editor)
                        if chart is not None else True
                    ),
                    "observed_length": len(observed),
                    "expected_length": len(article["body"]),
                }
                if not validate_editor_copy(
                    editor, article["body"], article["candidate_url"], image,
                    chart_attached=chart is not None
                ) or not result["editor_checks"]["chart_between_name_and_reference"]:
                    raise RuntimeError("EDITOR_CONTENT_OR_FULL_URL_NOT_VERIFIED")
                if board.locator("option:checked").inner_text().strip() != board_label:
                    raise RuntimeError("BOARD_RESET")
                result["failure_stage"] = "LOCATE_SUBMIT_BUTTON"
                # Do not depend solely on the brittle Tailwind w-full class.
                # Prefer the accessible label, with the previously working
                # CSS selector as a compatibility fallback.
                role_submit = page.get_by_role("button", name="글쓰기", exact=True)
                legacy_submit = page.locator("button.w-full").filter(
                    has_text=re.compile(r"^\\s*글쓰기\\s*$")
                )
                result["submit_checks"] = {
                    "role_count": role_submit.count(),
                    "legacy_count": legacy_submit.count(),
                    "upload_pending_label": "준비중" in editor.inner_text(),
                }
                editor_rect = editor.bounding_box()
                candidates = []
                for idx in range(role_submit.count()):
                    candidate = role_submit.nth(idx)
                    rect = candidate.bounding_box() if candidate.is_visible() else None
                    below_editor = bool(
                        rect and editor_rect and rect["y"] > editor_rect["y"]
                    )
                    candidates.append({
                        "index": idx,
                        "visible": bool(rect),
                        "below_editor": below_editor,
                        "enabled": candidate.is_enabled(),
                        "y": round(rect["y"]) if rect else None,
                    })
                result["submit_checks"]["candidates"] = candidates
                anchored_index = choose_editor_submit_index(candidates)
                if anchored_index is not None:
                    submit = role_submit.nth(anchored_index)
                    result["submit_checks"]["strategy"] = "single_button_below_editor"
                elif role_submit.count() == 1 and role_submit.is_visible():
                    # One accessible button, but do not click a header/nav action
                    # when the editor location is available.
                    if editor_rect and anchored_index is None:
                        raise RuntimeError("SOLE_SUBMIT_BUTTON_ABOVE_EDITOR")
                    submit = role_submit
                    result["submit_checks"]["strategy"] = "sole_accessible_role"
                elif legacy_submit.count() == 1:
                    legacy_rect = legacy_submit.bounding_box()
                    if (editor_rect and legacy_rect
                        and legacy_rect["y"] <= editor_rect["y"]):
                        raise RuntimeError("LEGACY_BUTTON_ABOVE_EDITOR")
                    submit = legacy_submit
                    result["submit_checks"]["strategy"] = "legacy_css"
                else:
                    raise RuntimeError("NO_UNIQUE_EDITOR_ANCHORED_SUBMIT_BUTTON")
                result["failure_stage"] = "WAIT_SUBMIT_ENABLED"
                submit.wait_for(state="visible", timeout=10000)
                # Image has appeared locally but may still be uploading.
                # Let the site enable the button instead of aborting instantly.
                try:
                    from playwright.sync_api import expect
                    expect(submit).to_be_enabled(timeout=18000)
                finally:
                    result["submit_checks"]["enabled_after_wait"] = submit.is_enabled()
                    result["submit_checks"]["upload_pending_after_wait"] = (
                        "준비중" in editor.inner_text()
                    )
                if not submit.is_enabled():
                    raise RuntimeError("SUBMIT_STILL_DISABLED_AFTER_UPLOAD_WAIT")
                if not result.get("photo_upload_completed") or "준비중" in editor.inner_text():
                    raise RuntimeError("PHOTO_UPLOAD_NOT_CONFIRMED_DO_NOT_SUBMIT")
                if (image.count() != (2 if chart is not None else 1)
                        or not image.evaluate_all(
                            "(nodes)=>nodes.every(e=>e.complete&&e.naturalWidth>0)"
                        )):
                    raise RuntimeError("PHOTO_OR_CHART_MISSING_BEFORE_SUBMIT")
                # A React/editor rerender may split a URL after initial typing.
                # Refuse a submit unless the full link remains one paragraph.
                if not verify_link_in_one_paragraph(editor, article["candidate_url"]):
                    raise RuntimeError("PRODUCT_LINK_PARAGRAPH_SPLIT_DO_NOT_SUBMIT")
                # The deal may have aged past 60 minutes while the image
                # uploaded. Do not submit such a post, even if already claimed.
                if deal_expired_before_submit(article) and not dry_run:
                    raise RuntimeError("DEAL_EXPIRED_BEFORE_SUBMIT")
                if busan:
                    result["failure_stage"] = "VERIFY_BUSAN_MEMBER_VISIBILITY_BEFORE_SUBMIT"
                    result["busan_members_only_verified_before_submit"] = verify_busan_members_only(page)
                    print("BUSAN_MEMBER_VISIBILITY_VERIFIED_BEFORE_SUBMIT")
                if dry_run:
                    result["status"] = "EDITOR_DRY_RUN_VERIFIED_NO_SUBMIT"
                    result["failure_stage"] = "NO_SUBMIT_TEST_COMPLETE"
                    return result
                # Exactly one click. Capture safe site feedback and wait for
                # actual navigation/receipt instead of assuming 7.5s is enough.
                observation = SubmitObservation()
                observation.attach(page, prefix)
                result["failure_stage"] = "SUBMIT_CLICKED_OUTCOME_UNCERTAIN"
                result["submit_attempted"] = True
                try:
                    submit.click(timeout=10000)
                except Exception as exc:
                    # The browser might have dispatched the click before raising.
                    # Recover only via read-only observation, never click again.
                    observation.click_error = type(exc).__name__
                try:
                    result["post_url"] = wait_for_post_after_submit(page, prefix, observation)
                    if not result["post_url"]:
                        result["status"] = "PUBLISH_UNCERTAIN_DO_NOT_RETRY"
                        result["error_reason"] = observation.reason()
                        return result
                    result["failure_stage"] = "VERIFY_PUBLISHED_POST"
                    evidence = wait_for_published_format(
                        page, article, post_title, board_label, target, chart)
                    result.update(evidence)
                    result["status"] = (
                        "POST_PUBLISHED_AND_FORMAT_VERIFIED" if all(evidence.values())
                        else "PUBLISHED_BUT_FORMAT_UNVERIFIED_DO_NOT_RETRY")
                finally:
                    result["submit_observation"] = observation.evidence()
                    if result["status"] == "POST_PUBLISHED_AND_FORMAT_VERIFIED":
                        result["submit_observation"]["reason"] = "DAANGN_SUBMIT_CONFIRMED"
                if result["status"] == "POST_PUBLISHED_AND_FORMAT_VERIFIED":
                    result["published_title"] = post_title
            finally:
                browser.close()
    except Exception as exc:
        result["status"] = ("PUBLISH_UNCERTAIN_DO_NOT_RETRY"
                            if result["submit_attempted"] else "ABORTED_BEFORE_SUBMIT")
        result["error_type"] = type(exc).__name__
        if isinstance(exc, (RuntimeError, ValueError)):
            result["error_reason"] = str(exc)[:130]
        else:
            # Avoid writing raw Playwright exception text: it may include
            # URLs, page labels or user/account information.
            result["error_reason"] = "PLAYWRIGHT_" + type(exc).__name__.upper()
    return result
