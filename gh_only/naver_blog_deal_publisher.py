"""Single Naver Blog SmartEditor attempt using owner's existing login session.

This module cannot mint links, bypass authentication or retry an uncertain
publish. Upload a verified local product image before the submit button.
"""
from __future__ import annotations

import html
import time
from pathlib import Path

from naver_blog_one_shot import (
    get_editor_frame, publish_exactly_one, safely_parse_state,
)

BLOG_EDITOR = "https://blog.naver.com/PostWriteForm.naver?blogId=mw5114"


class NaverPreSubmitTitleError(RuntimeError):
    """Title could not be applied; this path never clicks publish."""


class NaverPreSubmitEditorAccessError(RuntimeError):
    """Editor navigation failed before any editing or publish click."""

    def __init__(self, status=None):
        self.status = status
        super().__init__("NAVER_EDITOR_HTTP_DENIED")


class NaverPreSubmitAuthError(NaverPreSubmitEditorAccessError):
    """A proven login redirect, before any publication click."""
    def __init__(self):
        super().__init__(401)


def open_editor_before_submit(page, *, timeout_error=None):
    """Retry one transient navigation failure; never retry access denials."""
    if timeout_error is None:
        from playwright.sync_api import TimeoutError as timeout_error
    for attempt in range(2):
        try:
            response = page.goto(BLOG_EDITOR, wait_until="domcontentloaded", timeout=35000)
            status = response.status if response is not None else None
        except timeout_error:
            status = None
        print("NAVER_EDITOR_HTTP_STATUS=" + str(status) + " attempt=" + str(attempt + 1))
        if status is not None and 200 <= status < 400:
            # The editor shell can return 200 before SmartEditor mounts.
            # Poll briefly for the title section instead of checking once
            # after a fixed sleep (2026-12-29 queue run failed with zero
            # editables after 3.3s while the main automation was healthy).
            for _ in range(40):
                page.wait_for_timeout(500)
                try:
                    if any(fr.locator(".se-section-documentTitle").count()
                           or fr.locator("input[type=password]").count()
                           for fr in page.frames):
                        return
                except Exception:
                    continue
            if attempt == 0:
                print("NAVER_EDITOR_CONTROLS_LATE_RELOAD")
                page.wait_for_timeout(5000)
                continue
            return
        # No repeated requests on authentication, permission or rate-limit
        # responses. Respect the service's refusal and stop this run.
        transient = status is None or status in (408, 500, 502, 503, 504)
        if attempt == 0 and transient:
            page.wait_for_timeout(7000)
            continue
        raise NaverPreSubmitEditorAccessError(status)



def section_empty(frame, name: str) -> bool:
    selector = (".se-section-documentTitle" if name == "title"
                else ".se-section-text") + " .se-module.se-is-empty"
    return frame.locator(selector).count() == 1


def _exact_editor_title(frame, expected: str) -> bool:
    """The visible Naver title must match, not merely contain, our title."""
    actual = frame.locator(".se-section-documentTitle").inner_text().strip()
    return actual == expected


def apply_verified_title(page, frame, title, expected: str) -> None:
    """Repair an incomplete SmartEditor title strictly before any publish click.

    On some new drafts, the editor accepts only the first '[' character.
    The former fallback retried only when .se-is-empty was present, so that
    partial content was permanently quarantined. This routine performs one
    tightly scoped keyboard selection and one replacement, not DOM mutation.
    """
    if not section_empty(frame, "title") or not section_empty(frame, "body"):
        raise NaverPreSubmitTitleError("NAVER_TITLE_PREP_EDITOR_NOT_EMPTY")
    title.click(timeout=8000)
    page.keyboard.insert_text(expected[:1])
    page.wait_for_timeout(800)
    page.keyboard.type(expected[1:], delay=35)
    page.wait_for_timeout(900)
    if _exact_editor_title(frame, expected):
        print("NAVER_TITLE_VERIFIED first_attempt=True")
        return

    title_section = frame.locator(".se-section-documentTitle")
    original = title_section.inner_text().strip()
    initial_body = frame.locator(".se-section-text").inner_text()
    print("NAVER_TITLE_PARTIAL " + str({
        "expected_chars": len(expected),
        "actual_chars": len(original),
        "body_empty": section_empty(frame, "body"),
    }))
    if not section_empty(frame, "body") or len(original) > len(expected) * 2:
        raise NaverPreSubmitTitleError("NAVER_TITLE_RECOVERY_UNSAFE_EDITOR_STATE")
    if not original:
        # No input took effect; no content needs deleting. One native retry
        # is safe only while both editor sections still report empty.
        if not section_empty(frame, "title"):
            raise NaverPreSubmitTitleError("NAVER_TITLE_EMPTY_BUT_MODULE_ACTIVE")
        title.click(timeout=8000)
        page.keyboard.type(expected, delay=28)
        page.wait_for_timeout(850)
        if (not _exact_editor_title(frame, expected)
                or not section_empty(frame, "body")
                or frame.locator(".se-section-text").inner_text() != initial_body):
            raise NaverPreSubmitTitleError("NAVER_TITLE_EMPTY_RETRY_NOT_VERIFIED")
        print("NAVER_TITLE_RECOVERED_FROM_EMPTY_BEFORE_SUBMIT")
        return

    # The keyboard selection must be confined to the TITLE DOM subtree.
    # Never Ctrl+A a body paragraph or select the entire editor document.
    title.click(timeout=8000)
    page.keyboard.press("ControlOrMeta+A")
    selection = frame.evaluate("""() => {
        const root = document.querySelector('.se-section-documentTitle');
        const sel = window.getSelection();
        return {
            selected: sel ? sel.toString() : '',
            inside_title: !!(root && sel && sel.anchorNode && sel.focusNode
                && root.contains(sel.anchorNode) && root.contains(sel.focusNode))
        };
    }""")
    valid_selection = (
        isinstance(selection, dict)
        and selection.get("inside_title") is True
        and selection.get("selected", "").strip() == original
    )
    print("NAVER_TITLE_RECOVERY_SELECTION " + str({
        "title_only": bool(selection.get("inside_title")) if isinstance(selection, dict) else False,
        "selected_chars": len(selection.get("selected", "")) if isinstance(selection, dict) else 0,
        "valid": valid_selection,
    }))
    if not valid_selection:
        raise NaverPreSubmitTitleError("NAVER_TITLE_RECOVERY_SELECTION_UNVERIFIED")

    page.keyboard.press("Backspace")
    page.wait_for_timeout(450)
    if (not section_empty(frame, "title")
            or not section_empty(frame, "body")
            or frame.locator(".se-section-text").inner_text() != initial_body):
        raise NaverPreSubmitTitleError("NAVER_TITLE_RECOVERY_CLEAR_NOT_VERIFIED")

    title.click(timeout=8000)
    # The title section is now mounted: use native keystrokes exclusively.
    page.keyboard.type(expected[:1], delay=35)
    page.wait_for_timeout(400)
    page.keyboard.type(expected[1:], delay=28)
    page.wait_for_timeout(850)
    if (not _exact_editor_title(frame, expected)
            or not section_empty(frame, "body")
            or frame.locator(".se-section-text").inner_text() != initial_body):
        raise NaverPreSubmitTitleError("NAVER_TITLE_RECOVERY_REWRITE_NOT_VERIFIED")
    print("NAVER_TITLE_RECOVERED_BEFORE_SUBMIT " + str({
        "expected_chars": len(expected), "retry_attempts": 1,
        "body_untouched": True, "submit_attempted": False,
    }))


def upload_image(page, frame, image: Path):
    if not image.is_file() or image.suffix.lower() not in {
        ".jpg", ".jpeg", ".png", ".webp"
    } or image.stat().st_size > 2_500_000:
        raise RuntimeError("NAVER_IMAGE_INVALID")
    photo_buttons = (
        frame.get_by_role("button", name="사진", exact=True),
        frame.locator("button.se-image-toolbar-button"),
        frame.locator("button.se-toolbar-button-image"),
    )
    image_button = next(
        (loc.first for loc in photo_buttons
         if loc.count() == 1 and loc.first.is_visible()), None
    )
    if image_button is None:
        print("NAVER_PHOTO_BUTTON_NOT_FOUND")
        # Only safe selector diagnostics, no page content.
        try:
            print("NAVER_PHOTO_TOOLBAR_CANDIDATES=" +
                  str(frame.locator("button").count()))
            print("NAVER_IMAGE_FILE_INPUTS=" +
                  str(frame.locator("input[type=file]").count()))
        except Exception:
            pass
        raise RuntimeError("NAVER_IMAGE_TOOLBAR_UNVERIFIED")
    before_count = frame.locator(".se-section-image").count()
    try:
        with page.expect_file_chooser(timeout=10000) as chooser:
            image_button.click(timeout=8000)
        chooser.value.set_files(str(image.resolve()))
    except Exception:
        raise RuntimeError("NAVER_IMAGE_UPLOAD_CHOOSER_FAILED")
    page.wait_for_timeout(2600)
    inserted = frame.locator(".se-section-image").count()
    if inserted != before_count + 1:
        raise RuntimeError("NAVER_IMAGE_UPLOAD_NOT_VERIFIED")
    print("NAVER_IMAGE_INSERTED total=" + str(inserted))


def enter_text_in_chunks(page, content: str, chunk_size: int = 20):
    """SmartEditor accepts small native insertText events more reliably."""
    for offset in range(0, len(content), chunk_size):
        page.keyboard.insert_text(content[offset:offset+chunk_size])
        page.wait_for_timeout(90)



def _write_styled_block(page, item: dict) -> None:
    """Enter a complete Korean text block without interrupting IME composition.

    Switching Ctrl+B during a Korean label can DROP text in SmartEditor;
    actual bold is applied to already-composed paragraphs afterwards.
    """
    # A new SmartEditor paragraph initially accepts only the first emoji/
    # character if a long insertText lands while its selection model mounts.
    # Prime one character, let it settle, then type the rest as native keys.
    content = item["text"]
    page.keyboard.insert_text(content[:1])
    page.wait_for_timeout(550)
    page.keyboard.type(content[1:], delay=22)
    page.wait_for_timeout(260)


def _write_caption_block(page, frame, item: dict) -> None:
    """Write an SEO caption muted and centered: 11px gray, HTML paste.

    SmartEditor ONE keeps pasted font-size (snapped to its size steps;
    11px is the smallest) and text color. Styling is best-effort
    decoration: if the paste path fails before any text lands, fall back
    to plain typing so the caption text itself never blocks publishing.
    """
    content = item["text"]
    size = item.get("font_size") or 11
    color = item.get("color") or "#999999"
    markup = (f'<p style="text-align:center">'
              f'<span style="color:{color};font-size:{size}px">'
              f'{html.escape(content)}</span></p>')
    try:
        frame.evaluate("""async ({markup, plain}) => {
            await navigator.clipboard.write([new ClipboardItem({
              'text/html': new Blob([markup], {type: 'text/html'}),
              'text/plain': new Blob([plain], {type: 'text/plain'})
            })]);
        }""", {"markup": markup, "plain": content})
        page.keyboard.press("ControlOrMeta+V")
        page.wait_for_timeout(700)
    except Exception as exc:
        print("NAVER_CAPTION_PASTE_FALLBACK " + type(exc).__name__)
    landed = frame.locator(".se-section-text .se-text-paragraph").filter(
        has_text=content)
    if landed.count() == 0:
        # Nothing inserted: plain typing keeps the caption text intact.
        _write_styled_block(page, item)
        print("NAVER_CAPTION_STYLE_FALLBACK_TYPED " + str(item.get("kind")))
        return
    try:
        style = landed.first.evaluate("""e => {
            const span = e.querySelector('span') || e;
            const cs = getComputedStyle(span);
            return {fontSize: cs.fontSize, color: cs.color,
                    textAlign: getComputedStyle(e).textAlign};
        }""")
        print("NAVER_CAPTION_STYLE " + str(item.get("kind")) + " " + str(style))
    except Exception:
        print("NAVER_CAPTION_STYLE_UNVERIFIED " + str(item.get("kind")))


def _bold_existing_labels(page, frame, blocks: list[dict]) -> int:
    """Style existing complete paragraphs using Naver's Ctrl+B shortcut."""
    count = 0
    for item in blocks:
        label = item.get("bold_prefix", "")
        if not label:
            continue
        paragraph = frame.locator(".se-section-text .se-text-paragraph").filter(
            has_text=item["text"]
        )
        if paragraph.count() != 1 or not paragraph.first.is_visible():
            print("NAVER_BOLD_PARAGRAPH_UNAVAILABLE " + str(item.get("kind")))
            continue
        # A programmatic Range alone does not activate SmartEditor's
        # format command. Click the actual paragraph first, then select its
        # current line using native keys with an editor-owned caret.
        paragraph.first.click(timeout=5000)
        page.keyboard.press("Home")
        page.keyboard.press("Shift+End")
        # SmartEditor's real native bold buttons. Chrome/Linux Ctrl+B does
        # not consistently apply styling in this content section.
        bold = frame.locator(
            "button.se-bold-toolbar-button.se-property-toolbar-toggle-button:visible"
        )
        if bold.count() != 1:
            bold = frame.locator(
                "button.se-bold-toolbar-button.se-contents-toolbar-toggle-button:visible"
            )
        if bold.count() != 1:
            print("NAVER_BOLD_TOOLBAR_UNAVAILABLE " + str(item.get("kind")))
            continue
        bold.first.click(timeout=5000)
        page.wait_for_timeout(260)
        count += 1
    print("NAVER_BOLD_LABEL_PARAGRAPHS_APPLIED=" + str(count))
    return count

def _editor_layout(frame, phase: str) -> None:
    try:
        components = frame.locator(".se-component").evaluate_all("""
            els => els.slice(0,26).map(e => ({
                kind: (e.className || '').slice(0,120),
                editables: e.querySelectorAll('[contenteditable]').length,
                textLength: (e.innerText || '').length
            }))
        """)
        print("NAVER_LAYOUT_" + phase + " " + str(components))
    except Exception:
        print("NAVER_LAYOUT_" + phase + "_UNAVAILABLE")


def _photo_between_disclosure_and_price(frame, disclosure: str, price_label: str = "오늘 특가") -> bool:
    return frame.evaluate("""
        (args) => {
            const root = document;
            const ps = Array.from(root.querySelectorAll('.se-text-paragraph'));
            const intro = ps.find(e => (e.innerText || '').includes(args.disclosure));
            const price = ps.find(e => (e.innerText || '').includes(args.priceLabel));
            const img = root.querySelector('.se-component.se-image, .se-section-image');
            if (!intro || !price || !img) return false;
            const follows = (left, right) =>
                (left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
            return follows(intro, img) && follows(img, price);
        }
    """, {"disclosure": disclosure, "priceLabel": price_label})


def _affiliate_anchors(frame, url: str, label: str) -> dict:
    """Validate the exact persisted hyperlink model used by Naver SmartEditor.

    Editing mode stores the destination in span.se-link[data-href] instead
    of a[href]. Reject any partial hyperlink range, duplicate label, visible
    raw URL or wrong affiliate destination before publication.
    """
    matches = frame.locator(
        ".se-component a[href], .se-section-text .se-link[data-href]"
    ).evaluate_all(
        """(els, args) => els.filter(e => {
            const href = e.matches('a[href]') ? e.getAttribute('href') :
                         e.getAttribute('data-href');
            const paragraph = e.closest('.se-text-paragraph');
            return href === args.url
                && (e.innerText || '').trim() === args.label
                && paragraph && (paragraph.innerText || '').trim() === args.label;
        }).map(e => ({
            component: (e.closest('.se-component')?.className || '').slice(0,80),
            native_model: e.matches('.se-link[data-href]'),
            label_match: (e.innerText || '').trim() === args.label
        }))""", {"url": url, "label": label}
    )
    return {"count": len(matches),
            "components": [m["component"] for m in matches],
            "native_models": [m["native_model"] for m in matches],
            "label_matches": [m["label_match"] for m in matches]}


def _apply_native_affiliate_link(page, frame, url: str, label: str) -> bool:
    """Apply a real href to selected URL via SmartEditor's native link form.

    Never fake an HTML anchor in the DOM: use the editor's own persisted link
    model, then verify the actual href before allowing publication.
    """
    paragraph = frame.locator(".se-section-text .se-text-paragraph").filter(
        has_text=label
    )
    if paragraph.count() != 1 or paragraph.first.inner_text().strip() != label:
        raise RuntimeError("NAVER_LINK_LABEL_PARAGRAPH_AMBIGUOUS")
    # Establish an actual selection before clicking Naver's link UI.
    # Record selection from both page/iframe for diagnosis, without URLs.
    paragraph.first.select_text(timeout=5000)
    frame_selected = frame.evaluate(
        "() => (window.getSelection()?.toString() || '').trim()"
    )
    page_selected = page.evaluate(
        "() => (window.getSelection()?.toString() || '').trim()"
    )
    print("NAVER_CTA_SELECTION_CHECK " + str({
        "frame_selected_chars": len(frame_selected),
        "page_selected_chars": len(page_selected),
        "expected_chars": len(label),
        "frame_exact": frame_selected == label,
        "page_exact": page_selected == label,
    }))
    if frame_selected != label and page_selected != label:
        structure = paragraph.first.evaluate(
            """e=>({html:e.outerHTML.slice(0,1000),
                userSelect:getComputedStyle(e).userSelect,
                contentEditable:e.getAttribute('contenteditable')})"""
        )
        print("NAVER_CTA_SELECTOR_STRUCTURE " + str(structure))
        raise RuntimeError("NAVER_CTA_FULL_SELECTION_NOT_ESTABLISHED")
    toolbar = frame.locator(
        "button.se-link-toolbar-button.se-property-toolbar-custom-layer-button:visible"
    )
    if toolbar.count() != 1:
        raise RuntimeError("NAVER_NATIVE_LINK_BUTTON_UNAVAILABLE")
    toolbar.click(timeout=4500)
    field = frame.locator("input.se-custom-layer-link-input:visible")
    apply = frame.locator("button.se-custom-layer-link-apply-button:visible")
    if field.count() != 1 or apply.count() != 1:
        raise RuntimeError("NAVER_NATIVE_LINK_DIALOG_UNVERIFIED")
    field.fill(url, timeout=6000)
    if field.input_value() != url:
        raise RuntimeError("NAVER_NATIVE_LINK_URL_INPUT_MISMATCH")
    apply.click(timeout=6000)
    page.wait_for_timeout(950)
    result = _affiliate_anchors(frame, url, label)
    print("NAVER_NATIVE_LINK_APPLY_RESULT " + str(result))
    if result["count"] != 1:
        spans = frame.locator(".se-section-text .se-link, .se-section-text a[href]").evaluate_all(
            """(els, args) => els.slice(-12).map(e => {
                const text=(e.innerText||'').trim();
                const par=(e.closest('.se-text-paragraph')?.innerText||'').trim();
                const href=e.getAttribute('data-href')||e.getAttribute('href')||'';
                return {
                    node:e.tagName, char_count:text.length, paragraph_chars:par.length,
                    text_equals_label:text===args.label,
                    paragraph_equals_label:par===args.label,
                    text_is_prefix:args.label.startsWith(text),
                    text_is_suffix:args.label.endsWith(text),
                    href_exact:href===args.url,
                    href_char_count:href.length,
                    node_classes:(e.className||'').slice(0,90),
                    label_preview:text.slice(0,50)
                };
            })""", {"url":url,"label":label}
        )
        print("NAVER_SHORT_CTA_SPAN_DIAGNOSTIC " + str(spans))
        print("NAVER_SHORT_CTA_PARAGRAPH " + str([
            x[:90] for x in frame.locator(
                ".se-section-text .se-text-paragraph"
            ).all_inner_texts() if "상품정보 더보기" in x
        ]))
    return result["count"] == 1


def _insert_clean_standalone_url(page, frame, url: str) -> bool:
    """Use SmartEditor's insertion-style link UI in its own empty paragraph.

    Unlike selected-text hyperlink attempts, this cannot leave a plain-text
    URL prefix/suffix because the visible URL was never typed in the editor.
    The entire URL must be one native se-link[data-href] span, with exactly
    the same URL as its parent paragraph's complete visible text.
    """
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(550)
    last_para = frame.locator(".se-section-text .se-text-paragraph").last
    if not last_para.count() or last_para.inner_text().strip():
        raise RuntimeError("NAVER_STANDALONE_LINK_EMPTY_PARAGRAPH_MISSING")
    toolbar = frame.locator(
        "button.se-link-toolbar-button.se-property-toolbar-custom-layer-button:visible"
    )
    if toolbar.count() != 1:
        raise RuntimeError("NAVER_STANDALONE_LINK_TOOLBAR_UNAVAILABLE")
    toolbar.click(timeout=5000)
    field = frame.locator("input.se-custom-layer-link-input:visible")
    apply = frame.locator("button.se-custom-layer-link-apply-button:visible")
    if field.count() != 1 or apply.count() != 1:
        raise RuntimeError("NAVER_STANDALONE_LINK_FORM_INVALID")
    field.fill(url, timeout=7000)
    if field.input_value() != url:
        raise RuntimeError("NAVER_STANDALONE_LINK_FORM_URL_MISMATCH")
    apply.click(timeout=7000)
    page.wait_for_timeout(1000)
    result = _affiliate_anchors(frame, url, url)
    visible_paragraphs = frame.locator(
        ".se-section-text .se-text-paragraph"
    ).all_inner_texts()
    urls = [p.strip() for p in visible_paragraphs if "link.coupang.com" in p]
    status = {
        "native_link_count": result["count"],
        "url_paragraphs": len(urls),
        "sole_paragraph_exact": len(urls) == 1 and urls[0] == url,
        "url_text_occurrences": "\n".join(visible_paragraphs).count(url),
    }
    print("NAVER_STANDALONE_LINK_CHECK " + str(status))
    return bool(
        status["native_link_count"] == 1
        and status["sole_paragraph_exact"]
        and status["url_text_occurrences"] == 1
    )


def insert_link_card(page, frame, url: str) -> bool:
    """Best-effort Coupang product box (SmartEditor OG link card).

    Verified 2026-12-31 on published posts: typing the bare partner
    URL in its own paragraph + Enter DOES convert to a native
    se-oglink card (106915 queue, 106923 main), but conversion is
    async and slower than the old 18s detection window, so those
    runs logged FALLBACK while the card still landed in the post.
    Direct DOM injection of se-oglink markup (106916, 106931) is
    dropped by the editor serializer and never publishes. So: type
    the URL, trigger with Enter, wait up to ~40s, and treat the URL
    paragraph disappearing as conversion too.

    Publish-safety contract (audited 2026-12-31): this must NEVER
    block or corrupt the post. Every failure path removes only the
    extra typed URL paragraph(s) beyond the pre-existing hyperlink
    paragraph count, keeps the hyperlink-only format, and returns
    False instead of raising.
    """
    def card_state():
        try:
            return frame.evaluate("""() => {
                const anchors = [...document.querySelectorAll(
                    '.se-module-oglink a[href], .se-oglink a[href]')];
                return {
                    cards: document.querySelectorAll(
                        '.se-component.se-oglink').length,
                    hrefs: anchors.map(a => a.getAttribute('href')),
                };
            }""")
        except Exception:
            return {"cards": 0, "hrefs": []}

    baseline_cards = [0]

    def card_ok():
        state = card_state()
        if state["cards"] > baseline_cards[0]:
            return True
        return state["cards"] > 0 and any(
            h and (h == url or "coupang" in h)
            for h in state["hrefs"])

    def url_paragraph_indexes():
        paras = frame.locator(".se-section-text .se-text-paragraph")
        return [i for i, text in enumerate(paras.all_inner_texts())
                if text.strip() == url]

    baseline = None
    baseline_sub = None

    def coupang_paragraph_indexes():
        paras = frame.locator(".se-section-text .se-text-paragraph")
        return [i for i, text in enumerate(paras.all_inner_texts())
                if "link.coupang.com" in text]

    def extra_url_paragraph():
        indexes = url_paragraph_indexes()
        return indexes[-1] if len(indexes) > baseline else None

    def cleanup_extra():
        """Best-effort removal of the typed URL paragraph.

        Duplicate hyperlink paragraphs are accepted (kim decision
        2026-12-31: keep the card, tolerate the duplicate), so this
        cleanup must be conservative: Selection-API delete only, at
        most two attempts, every failure isolated. No paragraph
        clicks (focus collapse deleted the original hyperlink,
        106934), no DOM node removal (serializer restores it and
        can desync the editor model), no backspace loops.
        """
        for _ in range(2):
            try:
                indexes = coupang_paragraph_indexes()
                if baseline_sub is None or len(indexes) <= baseline_sub:
                    return
                target = indexes[-1]
                selected = frame.evaluate("""(idx) => {
                    const paras = [...document.querySelectorAll(
                        '.se-section-text .se-text-paragraph')];
                    const para = paras[idx];
                    if (!para) return -1;
                    const editable = para.closest(
                        '[contenteditable="true"]')
                        || document.querySelector(
                            '[contenteditable="true"]');
                    if (editable) editable.focus();
                    const range = document.createRange();
                    range.selectNodeContents(para);
                    const sel = window.getSelection();
                    sel.removeAllRanges();
                    sel.addRange(range);
                    const el = sel.anchorNode && (
                        sel.anchorNode.nodeType === 1
                        ? sel.anchorNode : sel.anchorNode.parentElement);
                    const owner = el && el.closest('.se-text-paragraph');
                    if (!owner || paras.indexOf(owner) !== idx) return -1;
                    document.execCommand('delete', false, null);
                    return idx;
                }""", target)
                page.wait_for_timeout(400)
                remaining = len(coupang_paragraph_indexes())
                print("NAVER_LINK_CARD_CLEANUP target=" + str(target)
                      + " selected=" + str(selected)
                      + " remaining_coupang_paras=" + str(remaining))
                if remaining <= baseline_sub:
                    return
            except Exception as exc:
                print("NAVER_LINK_CARD_CLEANUP_SKIPPED error="
                      + type(exc).__name__)
                return

    deadline = time.monotonic() + 45

    def wait_card(rounds):
        for _ in range(rounds):
            if time.monotonic() >= deadline:
                return False
            try:
                page.wait_for_timeout(500)
                if card_ok():
                    return True
                if extra_url_paragraph() is None and card_state()["cards"]:
                    return True
            except Exception:
                return False
        return False

    try:
        # Baseline inside the try: if the editor frame is not
        # readable we skip the card before typing anything.
        baseline = len(url_paragraph_indexes())
        baseline_sub = len(coupang_paragraph_indexes())
        baseline_cards[0] = card_state()["cards"]
        # Only type when the cursor really sits in the last text
        # paragraph (the hyperlink paragraph in main flow, the last
        # text paragraph in queue flow); otherwise typing could
        # corrupt an earlier paragraph. Skip the card instead.
        cursor = frame.evaluate("""() => {
            const paras = [...document.querySelectorAll(
                '.se-section-text .se-text-paragraph')];
            const sel = window.getSelection();
            if (!sel || !sel.anchorNode) return [-1, paras.length];
            const el = sel.anchorNode.nodeType === 1
                ? sel.anchorNode : sel.anchorNode.parentElement;
            const para = el && el.closest('.se-text-paragraph');
            return [para ? paras.indexOf(para) : -1, paras.length];
        }""")
        if cursor[0] < 0 or cursor[0] != cursor[1] - 1:
            # Queue flow paste can leave no selection; recover by
            # clicking the last paragraph (the hyperlink paragraph)
            # and moving to its end, then re-verify before typing.
            try:
                frame.locator(
                    ".se-section-text .se-text-paragraph"
                ).last.click(timeout=4000)
                page.keyboard.press("End")
                page.wait_for_timeout(300)
                cursor = frame.evaluate("""() => {
                    const paras = [...document.querySelectorAll(
                        '.se-section-text .se-text-paragraph')];
                    const sel = window.getSelection();
                    if (!sel || !sel.anchorNode)
                        return [-1, paras.length];
                    const el = sel.anchorNode.nodeType === 1
                        ? sel.anchorNode
                        : sel.anchorNode.parentElement;
                    const para = el && el.closest('.se-text-paragraph');
                    return [para ? paras.indexOf(para) : -1,
                            paras.length];
                }""")
            except Exception:
                cursor = [-1, cursor[1]]
            if cursor[0] < 0 or cursor[0] != cursor[1] - 1:
                print("NAVER_LINK_CARD_SKIPPED cursor=" + str(cursor))
                return False
            print("NAVER_LINK_CARD_CURSOR_RECOVERED")
        page.keyboard.press("Enter")
        page.keyboard.press("Enter")
        page.wait_for_timeout(500)
        last_para = frame.locator(".se-section-text .se-text-paragraph").last
        if not last_para.count() or last_para.inner_text().strip():
            print("NAVER_LINK_CARD_SKIPPED no_empty_paragraph")
            return False
        # Do NOT click the empty paragraph: focus collapses back to
        # the hyperlink paragraph above and typing would append there.
        page.keyboard.type(url, delay=12)
        page.wait_for_timeout(800)
        # The editor can eat the last typed character when it
        # linkifies/converts mid-typing; repair a truncated typed
        # paragraph before triggering conversion.
        typed_indexes = coupang_paragraph_indexes()
        if len(typed_indexes) > baseline_sub:
            paras = frame.locator(".se-section-text .se-text-paragraph")
            typed_text = paras.nth(typed_indexes[-1]).inner_text().strip()
            if typed_text != url and url.startswith(typed_text):
                page.keyboard.type(url[len(typed_text):], delay=12)
                page.wait_for_timeout(500)
                print("NAVER_LINK_CARD_TYPED_REPAIRED from="
                      + str(len(typed_text)))
        print("NAVER_LINK_CARD_TYPED url_para="
              + str(extra_url_paragraph()))
        # Let the editor auto-convert first: pressing Enter (or
        # clicking) while conversion is in flight leaves the typed
        # URL paragraph behind as a duplicate/truncated link
        # (106923, 106934 retries). Clean conversion (106915)
        # consumed the typed paragraph. Only if auto-conversion
        # does not happen within ~25s, trigger with keyboard Enter.
        converted = wait_card(50)
        if not converted:
            page.keyboard.press("Enter")
            print("NAVER_LINK_CARD_ENTER_TRIGGER sent")
            converted = wait_card(50)
        if converted:
            # Card landed but the typed paragraph may still sit next
            # to it; a leftover duplicate URL paragraph would fail
            # the format verification and block the publish.
            cleanup_extra()
            print("NAVER_LINK_CARD_INSERTED ok=True")
            return True
        print("NAVER_LINK_CARD_DIAG state=" + str(card_state()))
        cleanup_extra()
        print("NAVER_LINK_CARD_FALLBACK hyperlink_only")
        return False
    except Exception as exc:
        # Never raise into the publish flow; try to leave the
        # hyperlink-only format behind before giving up.
        try:
            if baseline_sub is not None:
                cleanup_extra()
        except Exception:
            pass
        print("NAVER_LINK_CARD_FALLBACK error=" + type(exc).__name__
              + " detail=" + str(exc)[:160].replace(chr(10), " "))
        return False

def _diagnose_link_toolbar(page, frame, url: str):
    candidates = frame.locator("button").evaluate_all(
        """els => els.filter(b => /link|링크|연결|url/i.test(
            [b.className,b.title,b.getAttribute('aria-label'),b.innerText].join(' ')
        )).slice(0,15).map(b => ({
            cls: (b.className || '').slice(0,140),
            label: (b.innerText || '').slice(0,50),
            visible: b.getClientRects().length > 0
        }))"""
    )
    print("NAVER_LINK_TOOLBAR_CANDIDATES " + str(candidates))
    paragraph = frame.locator(".se-section-text .se-text-paragraph").filter(has_text=url)
    if paragraph.count() != 1:
        print("NAVER_LINK_PARAGRAPH_NON_UNIQUE=" + str(paragraph.count()))
        return
    paragraph.first.click(timeout=5000)
    page.keyboard.press("Home")
    page.keyboard.press("Shift+End")
    toolbar = frame.locator(
        "button.se-link-toolbar-button.se-property-toolbar-custom-layer-button:visible"
    )
    print("NAVER_LINK_TOOLBAR_COUNT=" + str(toolbar.count()))
    if toolbar.count() != 1:
        return
    toolbar.click(timeout=4500)
    page.wait_for_timeout(550)
    inputs = frame.locator("input, textarea").evaluate_all(
        """els => els.filter(e => e.getClientRects().length > 0).slice(0,20).map(e => ({
            tag: e.tagName, type:e.getAttribute('type'),
            placeholder:(e.getAttribute('placeholder')||'').slice(0,75),
            cls:(e.className||'').slice(0,110)
        }))"""
    )
    controls = frame.locator("button").evaluate_all(
        """els => els.filter(b => b.getClientRects().length > 0 &&
            /확인|적용|저장|링크|취소|완료|연결/i.test(b.innerText || '')
        ).slice(0,18).map(b => ({
            label:(b.innerText || '').slice(0,45),
            cls:(b.className||'').slice(0,120)
        }))"""
    )
    layers = frame.locator("[class*='se-link']").evaluate_all(
        """els => els.filter(e => e.getClientRects().length > 0).slice(-16).map(e => ({
            tag:e.tagName, cls:(e.className||'').slice(0,110),
            text:(e.innerText||'').slice(0,80)
        }))"""
    )
    print("NAVER_LINK_DIALOG_INPUTS " + str(inputs))
    print("NAVER_LINK_DIALOG_BUTTONS " + str(controls))
    print("NAVER_LINK_DIALOG_LAYERS " + str(layers))


def _focus_text_after_last_image(page, frame) -> None:
    """Focus only an editor-owned paragraph after its most recent photo."""
    last = frame.locator(".se-component.se-image").last
    if not last.count():
        raise RuntimeError("NAVER_IMAGE_COMPONENT_NOT_FOUND")
    next_text = last.locator(
        "xpath=following-sibling::*[contains(concat(' ',normalize-space(@class),' '),"
        "' se-text ')][1]//*[contains(@class,'se-text-paragraph')]"
    )
    if next_text.count():
        next_text.last.click(timeout=7000)
        return
    section = frame.locator(".se-section-image").last
    section.click(timeout=7000)
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_timeout(450)
    next_text = last.locator(
        "xpath=following-sibling::*[contains(concat(' ',normalize-space(@class),' '),"
        "' se-text ')][1]//*[contains(@class,'se-text-paragraph')]"
    )
    if next_text.count() == 0:
        raise RuntimeError("NAVER_TEXT_AFTER_PHOTO_NOT_FOUND")
    next_text.last.click(timeout=7000)


def _chart_after_price_basis(frame) -> bool:
    return bool(frame.evaluate(r"""() => {
      const items = [...document.querySelectorAll('.se-component.se-image')];
      const basis = [...document.querySelectorAll('.se-text-paragraph')]
        .find(e => (e.innerText || '').includes('가격 비교 기준'));
      const link = [...document.querySelectorAll('.se-text-paragraph')]
        .find(e => (e.innerText || '').includes('📦 쿠팡에서 상품정보 더보기'));
      if (items.length !== 2 || !basis || !link) return false;
      const follows = (a,b) => !!(a.compareDocumentPosition(b) & 4);
      return follows(basis,items[1]) && follows(items[1],link);
    }"""))


def render_readable_blocks(page, frame, body_element, article: dict) -> None:
    """Native paragraphs + bold labels + photo after disclosure, no HTML paste.

    The editor is verified empty before calling; any uncertain focus/order
    causes a hard stop before the publish button is reached.
    """
    from gh_only.naver_blog_format import validate_blocks
    blocks = article["blocks"]
    validate_blocks(blocks, article["link"])
    body_element.click(timeout=8000)
    _write_styled_block(page, blocks[0])
    page.wait_for_timeout(350)
    # Separate disclosure into its own paragraph and leave a blank paragraph.
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(450)
    upload_image(page, frame, article["image"])
    _editor_layout(frame, "AFTER_PHOTO")

    _focus_text_after_last_image(page, frame)

    written = []
    for index, item in enumerate(blocks[2:]):
        if index:
            page.keyboard.press("Enter")
            page.keyboard.press("Enter")
            page.wait_for_timeout(450)
        if item.get("type") == "image" and item.get("kind") == "price_chart":
            chart = article.get("chart_image")
            if not isinstance(chart, Path) or not chart.is_file():
                raise RuntimeError("NAVER_CHART_FILE_MISSING_BEFORE_SUBMIT")
            upload_image(page, frame, chart)
            _focus_text_after_last_image(page, frame)
            continue
        if item.get("type") != "text":
            raise RuntimeError("NAVER_UNEXPECTED_BLOCK_TYPE")
        if item.get("kind") in ("photo_caption", "chart_caption"):
            _write_caption_block(page, frame, item)
        else:
            _write_styled_block(page, item)
        written.append(item["text"])
        page.wait_for_timeout(90)

    page.wait_for_timeout(650)
    # Naver's property link form INSERTS a new URL rather than wrapping
    # selected user-facing text. Reserve its own empty paragraph so it never
    # splits or duplicates the visible URL alongside the short CTA heading.
    cta_label = blocks[-1]["text"]
    price_blocks = [b for b in blocks if b.get("kind") == "price"]
    if len(price_blocks) != 1 or not price_blocks[0].get("bold_prefix"):
        raise RuntimeError("NAVER_PRICE_LABEL_NOT_VERIFIED")
    price_label = price_blocks[0]["bold_prefix"]
    if blocks[-1].get("kind") != "affiliate_link":
        raise RuntimeError("NAVER_AFFILIATE_CTA_NOT_LAST")
    if not _insert_clean_standalone_url(page, frame, article["link"]):
        raise RuntimeError("NAVER_STANDALONE_LINK_NOT_VERIFIED")
    # Coupang product box below the hyperlink (kim 2026-12-31). Best
    # effort: on failure the post keeps the hyperlink-only format.
    try:
        insert_link_card(page, frame, article["link"])
    except Exception as exc:  # card must never block the publish
        print("NAVER_LINK_CARD_FALLBACK callsite_error="
              + type(exc).__name__)
    bold_applied = _bold_existing_labels(page, frame, blocks)
    page.wait_for_timeout(550)
    # Paragraph texts are the verified editor content; the OG link card is
    # a separate component, so it never pollutes these counts.
    section = "\n".join(
        frame.locator(".se-text-paragraph").all_inner_texts()
    )
    conditions = {
        # Duplicate hyperlink paragraphs from card typing are
        # accepted (kim 2026-12-31); require presence, not uniqueness.
        "affiliate_anchor": _affiliate_anchors(
            frame, article["link"], article["link"]
        )["count"] >= 1,
        "disclosure": blocks[0]["text"] in section,
        "sale": price_label in section,
        "cta_label_once": section.count(cta_label) == 1,
        "full_link_present": section.count(article["link"]) >= 1,
        "link_paragraph_present": len([
            p for p in frame.locator(
                ".se-section-text .se-text-paragraph"
            ).all_inner_texts()
            if "link.coupang.com" in p
        ]) >= 1,
        "closing_note": any(
            x.get("kind") == "note" and x["text"] in section
            for x in blocks
        ),
        "paragraphs": frame.locator(".se-text-paragraph").count(),
        "bold_applied": bold_applied,
        "computed_bold_paragraphs": frame.locator(
            ".se-section-text .se-text-paragraph"
        ).evaluate_all(
            """els => els.filter(e => Array.from(
                 e.querySelectorAll('span,strong,b')
                ).some(x => {
                    const w = getComputedStyle(x).fontWeight;
                    return w === 'bold' || parseInt(w,10) >= 600;
                })).length"""
        ),
        "bold_segments": frame.locator(
            ".se-section-text strong, .se-section-text b, "
            ".se-section-text span[style*='font-weight: bold'], "
            ".se-section-text .se-text-format-bold"
        ).count(),
        "photo_between": _photo_between_disclosure_and_price(
            frame, blocks[0]["text"], price_label),
        "chart_order": (
            _chart_after_price_basis(frame)
            if article.get("chart_image") is not None else True
        ),
    }
    print("NAVER_FORMAT_CHECK " + str(conditions))
    if conditions["bold_applied"] >= 3 and conditions["bold_segments"] < 3:
        try:
            buttons = frame.locator("button").evaluate_all(
                """els => els.filter(b => /bold|굵게|strong/i.test(
                    [b.className,b.title,b.getAttribute('aria-label'),b.innerText].join(' ')
                )).slice(0,12).map(b => ({
                    cls: (b.className || '').slice(0,110),
                    title: (b.title || '').slice(0,50),
                    aria: (b.getAttribute('aria-label') || '').slice(0,50),
                    text: (b.innerText || '').slice(0,25),
                    visible: b.getClientRects().length > 0
                }))"""
            )
            print("NAVER_BOLD_TOOLBAR_CANDIDATES " + str(buttons))
        except Exception:
            print("NAVER_BOLD_TOOLBAR_DIAGNOSTIC_UNAVAILABLE")
        try:
            metrics = frame.locator(".se-section-text .se-text-paragraph").evaluate_all(
                """els => els.filter(e => /오늘 특가|평소 판매가|참고 할인율|오늘의 쿠팡|상품정보/.test(e.innerText || '')).slice(0,12).map(e => ({
                    text: (e.innerText || '').slice(0,55),
                    rootWeight: getComputedStyle(e).fontWeight,
                    children: Array.from(e.querySelectorAll('span,strong,b')).slice(0,6).map(s => ({
                        tag: s.tagName,
                        cls: (s.className || '').slice(0,90),
                        weight: getComputedStyle(s).fontWeight
                    }))
                }))"""
            )
            print("NAVER_COMPUTED_BOLD_DIAGNOSTIC " + str(metrics))
        except Exception:
            print("NAVER_COMPUTED_BOLD_DIAGNOSTIC_UNAVAILABLE")
    if not conditions["sale"] or not conditions["photo_between"]:
        # The price/label copy is intentionally public; do not log full URLs.
        snippets = []
        for i, para in enumerate(frame.locator(".se-text-paragraph").all_inner_texts()[:28]):
            stripped = para.replace(article["link"], "[AFFILIATE_LINK]")
            snippets.append((i, stripped[:100]))
        print("NAVER_PARAGRAPH_DIAGNOSTIC " + str(snippets))
    _editor_layout(frame, "FINAL")
    if not all((conditions["disclosure"], conditions["sale"],
                conditions["cta_label_once"],
                conditions["full_link_present"],
                conditions["link_paragraph_present"],
                conditions["closing_note"],
                conditions["photo_between"], conditions["chart_order"])):
        raise RuntimeError("NAVER_FORMAT_STRUCTURE_NOT_VERIFIED")
    if not conditions["affiliate_anchor"]:
        raise RuntimeError("NAVER_AFFILIATE_CTA_NOT_FULLY_CLICKABLE")
    if conditions["paragraphs"] < 7:
        raise RuntimeError("NAVER_FORMAT_PARAGRAPHS_MISSING")
    if conditions["bold_applied"] < 3 or conditions["computed_bold_paragraphs"] < 3:
        raise RuntimeError("NAVER_FORMAT_BOLD_NOT_APPLIED")
    print("NAVER_READABLE_LAYOUT_VERIFIED")


def submit_one(article: dict, session_json: str, *, publish: bool) -> str | None:
    from playwright.sync_api import sync_playwright
    from gh_only.coupang_partners_api import issued_link_url

    state = safely_parse_state(session_json)
    from gh_only.naver_blog_jirum import NAVER_SEO_TITLE_RE
    if not isinstance(article.get("title"), str) or not (
        NAVER_SEO_TITLE_RE.search(article["title"])
        or article["title"].startswith(("[쿠팡🔥핫딜] ", "[쿠팡🎁골드박스] "))
        or (not publish and article["title"] == "[자동화 테스트] 네이버 블로그 글쓰기 연결 확인")
    ):
        raise RuntimeError("NAVER_DEAL_TITLE_INVALID")
    from gh_only.naver_blog_jirum import NAVER_TITLE_MAX_UTF16_UNITS
    if len(article["title"].encode("utf-16-le")) // 2 > NAVER_TITLE_MAX_UTF16_UNITS:
        raise NaverPreSubmitTitleError("NAVER_TITLE_OVER_SAFE_INPUT_LIMIT")
    body = article.get("body")
    if (not isinstance(body, str) or len(body) > 9000
            or not body.startswith("이 포스팅은 쿠팡 파트너스")
            or "https://link.coupang.com/" in body
            or body.count("📦 쿠팡에서 상품정보 더보기") != 1
            or not isinstance(article.get("link"), str)
            or not issued_link_url(article.get("link"))
            or not isinstance(article.get("blocks"), list)):
        raise RuntimeError("NAVER_DISCLOSURE_OR_LINK_INVALID")
    image = article.get("image")
    if not isinstance(image, Path):
        raise RuntimeError("NAVER_PHOTO_REQUIRED")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(storage_state=state, locale="ko-KR")
            context.grant_permissions(
                ["clipboard-read", "clipboard-write"],
                origin="https://blog.naver.com")
            # Preserve Lowchart's actual Korean price-history graph, not a
            # synthetic flat summary. Capture only the exact verified item.
            from gh_only.lowchart_chart_capture import capture_chart_image
            from gh_only.lowchart_shared_bundle import local_verified_chart
            chart = local_verified_chart(
                article.get("chart_identity"), image.parent,
                article.get("source_id"),
            )
            from gh_only.naver_muse_handoff import enabled as muse_handoff_enabled
            if chart is None and not muse_handoff_enabled():
                chart = capture_chart_image(
                    browser, article.get("chart_identity"), image.parent,
                    article.get("source_id"),
                )
            if chart is not None:
                from gh_only.naver_blog_format import add_price_chart_block
                if add_price_chart_block(article["blocks"]):
                    article["chart_image"] = chart
            page = context.new_page()
            open_editor_before_submit(page)
            # Old-draft popups can mount *after* domcontentloaded. Allow the
            # editor to settle, then dismiss only a visibly labelled CANCEL
            # button (never Confirm/restore/delete).
            page.wait_for_timeout(1800)
            for attempt in range(7):
                visible_popups = []
                for current_frame in page.frames:
                    popup = current_frame.locator(
                        ".se-popup.se-popup-alert-confirm:visible"
                    )
                    if popup.count():
                        visible_popups.append(popup.first)
                if not visible_popups:
                    # A delayed popup may still be mounting. Require two
                    # successive clean polls, not one instant DOM snapshot.
                    page.wait_for_timeout(600)
                    if not any(
                        fr.locator(".se-popup.se-popup-alert-confirm:visible").count()
                        for fr in page.frames
                    ):
                        break
                    continue
                for popup in visible_popups:
                    cancel = popup.locator("button.se-popup-button-cancel:visible")
                    if cancel.count() != 1:
                        raise RuntimeError("NAVER_UNKNOWN_ALERT_REQUIRES_OWNER")
                    cancel.click(timeout=3500)
                    print("NAVER_EDITOR_ALERT_CANCELLED")
                page.wait_for_timeout(450)
            else:
                raise RuntimeError("NAVER_REPEATED_ALERT_STOP")
            if any(
                fr.locator(".se-popup.se-popup-alert-confirm:visible").count()
                for fr in page.frames
            ):
                raise RuntimeError("NAVER_ALERT_STILL_VISIBLE_STOP")
            page.wait_for_timeout(400)
            try:
                frame, title, body_element = get_editor_frame(page)
            except RuntimeError as exc:
                if str(exc) == "AUTH_REQUIRED_OR_EXPIRED":
                    raise NaverPreSubmitAuthError() from exc
                if str(exc) == "EDITOR_CONTROLS_NOT_VERIFIED":
                    raise NaverPreSubmitEditorAccessError() from exc
                raise
            if not section_empty(frame, "title") or not section_empty(frame, "body"):
                raise RuntimeError("NAVER_EDITOR_NOT_EMPTY")
            apply_verified_title(page, frame, title, article["title"])
            if article.get("blocks"):
                render_readable_blocks(page, frame, body_element, article)
            else:
                # Compatibility with the original one-shot plain-text test.
                body_element.click(timeout=8000)
                enter_text_in_chunks(page, body)
                page.wait_for_timeout(700)
                actual_body = frame.locator(".se-section-text").inner_text()
                if (body[:32] not in actual_body
                        or actual_body.count(article["link"]) != 1):
                    raise RuntimeError("NAVER_BODY_NOT_APPLIED")
                upload_image(page, frame, image)
            # A body upload or format toolbar may have changed editor focus.
            # Keep the real publish boundary gated by an EXACT final title.
            if not _exact_editor_title(frame, article["title"]):
                raise NaverPreSubmitTitleError("NAVER_TITLE_CHANGED_BEFORE_SUBMIT")
            if not publish:
                print("NAVER_IMAGE_AND_TEXT_DRAFT_OK_NO_PUBLISH")
                return None
            number = publish_exactly_one(
                frame, page, expected_title=article["title"],
                expected_link=article["link"],
            )
            result = f"https://blog.naver.com/mw5114/{number}"
            print("NAVER_ONE_POST_URL=" + result)
            return result
        finally:
            browser.close()
