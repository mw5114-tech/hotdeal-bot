"""Queue packages -> owner Naver Blog category (오늘의 이슈 / 상품 리뷰 / 오늘의 핫딜).

Two separate pipelines share this publisher: queue/ -> 오늘의 이슈
(state/naver_queue.json) and review-queue/ -> 상품 리뷰
(state/naver_review_queue.json), selected by --queue-dir/--state-path/
--category. The category is fixed by the workflow, never by the package.

This is separate from the Daangn today-issue mirror: it never reads the café,
never touches the mirror watermark state, and keeps its own receipts in
state/naver_queue.json. It reuses only the mirror's editor publish engine
(publish_article) and therefore shares the same Naver daily quota ledger and
the workflow concurrency lock.

Queue package format (queue/<id>.json, id = filename stem):
    {
      "title": "...",
      "blocks": [
        {"kind": "image", "file": "queue/assets/<id>-1.jpg"},
        {"kind": "image", "data_base64": "<base64 jpeg/png/webp>"},
        {"kind": "text", "text": "..."},
        {"kind": "text", "text": "...", "bold": true},
        {"kind": "text", "text": "▲ 상품 사진", "font_size": 11,
         "color": "#999999", "align": "center"},
        {"kind": "link_card", "href": "https://link.coupang.com/a/..."}
      ]
    }
Image files must be committed under queue/assets/ (jpg/png/webp, <=2.5MB),
or embedded as data_base64 in the package (same format/size limits) for
writers whose tooling can only push UTF-8 text. Embedded images are decoded
to a temp file after the same PIL format verification; URLs are never fetched.
All unprocessed packages in the checkout are published in one run, oldest
filename first, reusing one browser (kim 2027-01-02: one-per-run plus a
150s receipt wait in the watcher made backlogs drain ~3min per deal).
Packages pushed while a run is publishing are fetched from GitHub and
drained by the same run/browser instead of paying a second workflow
setup (kim 2027-01-02 delay patch). A time budget stops starting new
packages before the workflow timeout; the remainder stays queued for
the next triggered run. An inflight claim blocks further runs until a
human confirms the outcome; uncertain publications are never retried
automatically.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import error, request

from gh_only.today_issue_mirror import BLOG_RECEIPT_RE, publish_article, retry_state

REPO = "mw5114-tech/hotdeal-bot"
QUEUE_DIR = Path("queue")
STATE_PATH = "state/naver_queue.json"
CATEGORY = "오늘의 이슈"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MAX_IMAGE_SIZE = 2_500_000
MAX_IMAGES = 12
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
HOTDEAL_SOURCE_RE = re.compile(r"^hotdeal-(\d+)(?:-|$)")


def source_key(ident):
    """Dedup key: hotdeal packages dedup by source_id regardless of suffix."""
    m = HOTDEAL_SOURCE_RE.match(str(ident))
    return "hotdeal-" + m.group(1) if m else str(ident)


def validate_queue_state(state):
    if (not isinstance(state, dict) or state.get("schema") != 1
            or not isinstance(state.get("receipts"), list)):
        raise RuntimeError("QUEUE_STATE_INVALID")
    inflight = state.get("inflight")
    if inflight is not None and (
        not isinstance(inflight, dict)
        or not ID_RE.fullmatch(str(inflight.get("id", "")))
    ):
        raise RuntimeError("QUEUE_CLAIM_INVALID")
    for receipt in state["receipts"]:
        if (not isinstance(receipt, dict)
                or not ID_RE.fullmatch(str(receipt.get("id", "")))
                or receipt.get("status") != "PUBLISHED"
                or not BLOG_RECEIPT_RE.fullmatch(receipt.get("url") or "")):
            raise RuntimeError("QUEUE_STATE_INVALID")


class QueueStore:
    """GitHub Contents CAS for the queue-only state file."""

    def __init__(self, state_path=STATE_PATH):
        self.state_path = state_path
        self.token = os.getenv("GH_STATE_TOKEN", "")
        if os.getenv("GITHUB_REPOSITORY") != REPO or not self.token:
            raise RuntimeError("QUEUE_STATE_AUTH_REQUIRED")

    def api(self, method, payload=None):
        return self.api_path(self.state_path, method, payload)

    def api_path(self, path, method="GET", payload=None, raw=False):
        req = request.Request(
            f"https://api.github.com/repos/{REPO}/contents/{path}",
            method=method, data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": ("application/vnd.github.raw+json" if raw
                                else "application/vnd.github+json"),
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json", "Cache-Control": "no-cache",
                     "User-Agent": "NaverQueuePublisher/1.0"},
        )
        with request.urlopen(req, timeout=20) as res:
            return res.read() if raw else json.load(res)

    def read(self):
        obj = self.api("GET")
        state = json.loads(base64.b64decode(obj["content"]))
        validate_queue_state(state)
        return state, obj["sha"]

    def write(self, state, sha, message):
        validate_queue_state(state)
        result = self.api("PUT", {
            "message": message, "sha": sha, "branch": "main",
            "content": base64.b64encode((json.dumps(state, ensure_ascii=False, indent=2)
                                         + "\n").encode()).decode(),
        })
        if not isinstance(result.get("content", {}).get("sha"), str):
            raise RuntimeError("QUEUE_STATE_WRITE_UNCONFIRMED")

    def claim(self, ident):
        claim = {"id": ident, "run_id": os.getenv("GITHUB_RUN_ID", ""),
                 "claimed_at": datetime.now(timezone.utc).isoformat()}

        def commit_claim():
            state, sha = self.read()
            if state.get("inflight") == claim:
                return claim
            if state.get("inflight"):
                raise RuntimeError("QUEUE_ALREADY_CLAIMED_OR_STATE_CHANGED")
            if any(source_key(r.get("id")) == source_key(ident)
                   for r in state["receipts"]):
                raise RuntimeError("QUEUE_ALREADY_PUBLISHED")
            state["inflight"] = claim
            self.write(state, sha, "state: claim naver queue package before final publish [skip ci]")
            return claim

        return retry_state(commit_claim, "queue_claim")

    def finish(self, ident, url):
        if not BLOG_RECEIPT_RE.fullmatch(url or ""):
            raise RuntimeError("QUEUE_PUBLISH_RECEIPT_INVALID")
        expected = {"id": ident, "status": "PUBLISHED", "url": url}

        def commit_finish():
            state, sha = self.read()
            flight = state.get("inflight")
            if flight is None and expected in state["receipts"]:
                return
            if not flight or flight.get("id") != ident:
                raise RuntimeError("QUEUE_PUBLISH_RECEIPT_INVALID")
            if any(r.get("id") == ident for r in state["receipts"]):
                raise RuntimeError("QUEUE_PUBLISH_RECEIPT_CONFLICT")
            state["inflight"] = None
            state["receipts"] = (state["receipts"] + [expected])[-5000:]  # keep receipts: trimming republishes old queue packages
            self.write(state, sha, "state: checkpoint naver queue package [skip ci]")

        return retry_state(commit_finish, "queue_checkpoint")


def load_package(path: Path):
    ident = path.stem
    if not ID_RE.fullmatch(ident):
        raise RuntimeError("QUEUE_PACKAGE_ID_INVALID")
    try:
        pkg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise RuntimeError("QUEUE_PACKAGE_UNREADABLE") from None
    if not isinstance(pkg, dict):
        raise RuntimeError("QUEUE_PACKAGE_INVALID")
    board = pkg.get("board", "오늘의 이슈")
    if board not in {"오늘의 이슈", "상품 리뷰", "오늘의 핫딜"}:
        raise RuntimeError("QUEUE_BOARD_INVALID")
    title = pkg.get("title")
    if (not isinstance(title, str) or not title.strip()
            or len(title.encode("utf-16-le")) // 2 > 88):
        raise RuntimeError("QUEUE_TITLE_UNSAFE_OR_TOO_LONG")
    raw_blocks = pkg.get("blocks")
    if not isinstance(raw_blocks, list) or not 1 <= len(raw_blocks) <= 100:
        raise RuntimeError("QUEUE_BODY_EMPTY_OR_TOO_LARGE")
    blocks = []
    images = 0
    total = 0
    for block in raw_blocks:
        if not isinstance(block, dict):
            raise RuntimeError("QUEUE_UNKNOWN_BLOCK")
        if block.get("kind") == "image":
            images += 1
            if block.get("data_base64") is not None:
                if block.get("file") is not None:
                    raise RuntimeError("QUEUE_IMAGE_FILE_INVALID")
                blocks.append({"kind": "image",
                               "file": resolve_base64_image(block.get("data_base64"))})
            else:
                blocks.append({"kind": "image", "file": resolve_asset(block.get("file"))})
        elif block.get("kind") == "text":
            text = block.get("text")
            if not isinstance(text, str) or not text.strip():
                raise RuntimeError("QUEUE_TEXT_INVALID")
            total += len(text)
            run = {"text": text}
            if block.get("bold") is True:
                run["bold"] = True
            if block.get("underline") is True:
                run["underline"] = True
            # Muted SEO captions (kim 2027-01-02): only SmartEditor's
            # smallest size steps and a plain hex gray/color pass through,
            # never arbitrary style strings from a package.
            font_size = block.get("font_size")
            if font_size is not None:
                if font_size not in (11, 13):
                    raise RuntimeError("QUEUE_FONT_SIZE_INVALID")
                run["font_size"] = font_size
            color = block.get("color")
            if color is not None:
                if not isinstance(color, str) or not re.fullmatch(
                        r"#[0-9a-fA-F]{6}", color):
                    raise RuntimeError("QUEUE_COLOR_INVALID")
                run["color"] = color.lower()
            align = block.get("align")
            if align is not None:
                if align != "center":
                    raise RuntimeError("QUEUE_ALIGN_INVALID")
                run["align"] = align
            href = block.get("href")
            if href is not None:
                if not isinstance(href, str) or not href.startswith("https://"):
                    raise RuntimeError("QUEUE_LINK_INVALID")
                run["href"] = href
            blocks.append({"kind": "text", "text": text, "runs": [run]})
        elif block.get("kind") == "link_card":
            # Coupang product box: SmartEditor OG link card for href.
            href = block.get("href")
            if (not isinstance(href, str)
                    or not href.startswith("https://")
                    or len(href) > 500):
                raise RuntimeError("QUEUE_LINK_CARD_INVALID")
            blocks.append({"kind": "link_card", "href": href})
        else:
            raise RuntimeError("QUEUE_UNKNOWN_BLOCK")
    if total == 0:
        raise RuntimeError("QUEUE_BODY_EMPTY")
    if total > 15000:
        raise RuntimeError("QUEUE_BODY_TOO_LONG")
    if images > MAX_IMAGES:
        raise RuntimeError("QUEUE_TOO_MANY_IMAGES")
    return ident, {"title": title.strip(), "blocks": blocks, "board": board}


def resolve_asset(value):
    if not isinstance(value, str) or not value:
        raise RuntimeError("QUEUE_IMAGE_FILE_INVALID")
    path = Path(value)
    # Only committed files under queue/assets/, never URLs or traversal.
    if (path.is_absolute() or ".." in path.parts
            or path.parts[:2] != (QUEUE_DIR.name, "assets")
            or path.suffix.lower() not in IMAGE_EXTS):
        raise RuntimeError("QUEUE_IMAGE_FILE_NOT_ALLOWED")
    if not path.is_file():
        raise RuntimeError("QUEUE_IMAGE_FILE_MISSING")
    size = path.stat().st_size
    if not 0 < size <= MAX_IMAGE_SIZE:
        raise RuntimeError("QUEUE_IMAGE_SIZE_UNSUPPORTED")
    from PIL import Image
    with Image.open(path) as img:
        if img.format not in {"WEBP", "PNG", "JPEG"} or getattr(img, "n_frames", 1) != 1:
            raise RuntimeError("QUEUE_IMAGE_FORMAT_UNSUPPORTED")
        img.verify()
    return path


def resolve_base64_image(value):
    if not isinstance(value, str) or not value:
        raise RuntimeError("QUEUE_IMAGE_DATA_INVALID")
    # Reject oversized payloads before decoding (base64 expands by ~4/3).
    if len(value) > (MAX_IMAGE_SIZE * 4 // 3) + 1024:
        raise RuntimeError("QUEUE_IMAGE_SIZE_UNSUPPORTED")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        raise RuntimeError("QUEUE_IMAGE_DATA_INVALID") from None
    if not 0 < len(data) <= MAX_IMAGE_SIZE:
        raise RuntimeError("QUEUE_IMAGE_SIZE_UNSUPPORTED")
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            if fmt not in {"WEBP", "PNG", "JPEG"} or getattr(img, "n_frames", 1) != 1:
                raise RuntimeError("QUEUE_IMAGE_FORMAT_UNSUPPORTED")
            img.verify()
    except RuntimeError:
        raise
    except Exception:
        raise RuntimeError("QUEUE_IMAGE_FORMAT_UNSUPPORTED") from None
    suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[fmt]
    handle = tempfile.NamedTemporaryFile(
        prefix="naver-queue-image-", suffix=suffix, delete=False)
    try:
        handle.write(data)
    finally:
        handle.close()
    return Path(handle.name)


def validate_hotdeal_thumbnail(article):
    """Hotdeal posts need the product photo up front: Naver uses the first
    image as the list thumbnail, so a package whose only image is the price
    chart (or with no early image) publishes with a missing/odd thumbnail.
    Normal format is disclosure text, then product photo. Applied only to
    the pending package at publish time, not in check mode, so already
    published packages retained in queue/ do not fail validation."""
    if article.get("board") != "오늘의 핫딜":
        return
    if not any(b["kind"] == "image" for b in article["blocks"][:2]):
        raise RuntimeError("QUEUE_HOTDEAL_PRODUCT_PHOTO_MISSING")


def attach_image_hashes(article):
    for block in article["blocks"]:
        if block["kind"] == "image":
            block["sha256"] = hashlib.sha256(block["file"].read_bytes()).hexdigest()


def queue_packages():
    if not QUEUE_DIR.is_dir():
        return []
    return sorted(p for p in QUEUE_DIR.glob("*.json") if p.is_file())


def record_confirmed_receipt(ident, url):
    print("QUEUE_CONFIRMED_RECEIPT " + json.dumps({"id": ident, "url": url}), flush=True)
    folder = os.getenv("QUEUE_RECEIPT_DIR")
    if not folder:
        return
    try:
        path = Path(folder) / (ident + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(
            {"schema": 1, "id": ident, "url": url,
             "run_id": os.getenv("GITHUB_RUN_ID", "")}) + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError:
        print("::warning::QUEUE_RECEIPT_ARTIFACT_WRITE_FAILED", flush=True)


# Workflow timeout is 30min including setup (~1min). Stop starting a new
# package after this many seconds of publishing so a long backlog cannot
# be killed mid-publish (which would strand an inflight claim); packages
# not started stay queued and the next push/retrigger drains them.
MAX_PUBLISH_SECONDS = 1200


def publish_pending(browser, pending, store, category, quota_reached,
                    done=(), max_seconds=MAX_PUBLISH_SECONDS,
                    clock=time.monotonic, started=None):
    """Publish pending packages oldest-first in this run. Returns
    (published_ids, remaining_count). Quota stops the loop cleanly;
    any other publish failure propagates with its inflight claim left
    in place, exactly as the old one-per-run code behaved. `started`
    lets drain_with_remote share one time budget across batches."""
    done = set(done)
    published = []
    started = clock() if started is None else started
    for index, path in enumerate(pending):
        if source_key(path.stem) in done:
            print(f"QUEUE_SKIP_DUPLICATE_SOURCE id={path.stem}")
            continue
        if published and clock() - started > max_seconds:
            remaining = len(pending) - index
            print(f"QUEUE_REMAINING={remaining} (time budget; next run drains)")
            return published, remaining
        ident, article = load_package(path)
        validate_hotdeal_thumbnail(article)
        attach_image_hashes(article)
        try:
            url = publish_article(
                browser, article, lambda ident=ident: store.claim(ident),
                category=category or article.get("board", CATEGORY))
        except quota_reached:
            latest, _ = retry_state(store.read, "queue_read_after_quota")
            if latest.get("inflight"):
                raise
            # Keep the rest queued for a later day; never discard.
            print("QUEUE_DAILY_QUOTA_REACHED_KEPT_FOR_LATER")
            return published, len(pending) - index
        record_confirmed_receipt(ident, url)
        store.finish(ident, url)
        done.add(source_key(ident))
        published.append(ident)
        print(f"QUEUE_PUBLISHED id={ident} {url}", flush=True)
    return published, 0


def fetch_remote_new_packages(store, known_stems, done=()):
    """Packages pushed after this run's checkout: list the queue dir on
    main via the Contents API and download only stems we have not seen
    and whose source is not already published. Returns sorted Paths
    written into QUEUE_DIR. Any API failure raises; the caller treats
    it as 'no new packages' so a finished drain never fails on this."""
    if QUEUE_DIR.name not in {"queue", "review-queue"}:
        return []
    listing = store.api_path(f"{QUEUE_DIR.name}?ref=main")
    if not isinstance(listing, list):
        return []
    done = set(done)
    fresh = []
    for entry in listing:
        name = entry.get("name") or ""
        if entry.get("type") != "file" or not name.endswith(".json"):
            continue
        stem = name[:-5]
        if stem in known_stems or source_key(stem) in done:
            continue
        if not ID_RE.fullmatch(stem):
            continue
        # Raw media type: package JSON with embedded images can exceed
        # the 1MB Contents API content limit.
        data = store.api_path(f"{QUEUE_DIR.name}/{name}?ref=main", raw=True)
        path = QUEUE_DIR / name
        path.write_bytes(data)
        fresh.append(path)
    return sorted(fresh)


def drain_with_remote(browser, pending, store, category, quota_reached,
                      done=(), max_seconds=MAX_PUBLISH_SECONDS,
                      clock=time.monotonic, fetch_new=None):
    """Publish pending, then keep adopting packages pushed mid-run into
    the same browser/run until none are left or the time budget is hit.
    Returns (published_ids, remaining_count)."""
    if fetch_new is None:
        fetch_new = fetch_remote_new_packages
    done = set(done)
    known = {p.stem for p in queue_packages()} | {p.stem for p in pending}
    started = clock()
    published_all = []
    while True:
        published, remaining = publish_pending(
            browser, pending, store, category, quota_reached, done=done,
            max_seconds=max_seconds, clock=clock, started=started)
        published_all.extend(published)
        done.update(source_key(i) for i in published)
        if remaining:
            return published_all, remaining
        if clock() - started > max_seconds:
            return published_all, 0
        try:
            pending = fetch_new(store, known, done)
        except Exception as exc:  # never fail a completed drain on this
            print(f"::warning::QUEUE_REMOTE_FETCH_FAILED {type(exc).__name__}",
                  flush=True)
            return published_all, 0
        if not pending:
            return published_all, 0
        known.update(p.stem for p in pending)
        print(f"QUEUE_ADOPTED_MIDRUN={len(pending)}", flush=True)


def run(mode, queue_dir=None, state_path=STATE_PATH, category=None):
    global QUEUE_DIR
    if queue_dir is not None:
        QUEUE_DIR = Path(queue_dir)
    packages = queue_packages()
    if mode == "check":
        for path in packages:
            ident, article = load_package(path)
            print(f"QUEUE_PACKAGE_OK id={ident} photos="
                  f"{sum(b['kind'] == 'image' for b in article['blocks'])}")
        print(f"QUEUE_CHECK_ONLY packages={len(packages)} NO_NAVER_NO_STATE_WRITE")
        return
    if (os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch", "schedule"}
            or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"):
        raise RuntimeError("QUEUE_PUBLISH_ONLY_MAIN_PUSH_OR_DISPATCH")
    store = QueueStore(state_path)
    state, _ = retry_state(store.read, "queue_read_initial_state")
    if state.get("inflight"):
        raise RuntimeError("QUEUE_UNCERTAIN_PREVIOUS_PUBLICATION_MANUAL_REVIEW")
    done = {source_key(r["id"]) for r in state["receipts"]}
    pending = []
    for p in packages:
        if source_key(p.stem) in done:
            print(f"QUEUE_SKIP_DUPLICATE_SOURCE id={p.stem}")
        else:
            pending.append(p)
    print(f"QUEUE_PENDING={len(pending)}")
    if not pending:
        # Race: a package pushed after checkout triggered this run but
        # is not in it. Adopt it here instead of a second setup.
        try:
            pending = fetch_remote_new_packages(
                store, {p.stem for p in packages}, done)
        except Exception:
            pending = []
        if not pending:
            print("QUEUE_RUN_COMPLETE_NO_NEW_PACKAGE")
            return
        print(f"QUEUE_ADOPTED_MIDRUN={len(pending)}")
    from gh_only import naver_daily_quota as quota
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            published, remaining = drain_with_remote(
                browser, pending, store, category,
                quota.NaverDailyQuotaReached, done=done)
        finally:
            browser.close()
    print(f"QUEUE_RUN_COMPLETE published={len(published)} remaining={remaining}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["check", "publish"])
    parser.add_argument("--queue-dir", default="queue")
    parser.add_argument("--state-path", default=STATE_PATH)
    parser.add_argument("--category", default=None,
                        choices=["오늘의 이슈", "상품 리뷰", "오늘의 핫딜"])
    args = parser.parse_args()
    try:
        run(args.mode, args.queue_dir, args.state_path, args.category)
    except Exception as exc:
        message = str(exc)
        matched = re.search(r"\b(?:QUEUE|ISSUE|NAVER)_[A-Z0-9_]{4,100}\b", message)
        code = matched.group(0) if matched else (message if re.fullmatch(
            r"[A-Z][A-Z0-9_]{5,100}", message) else type(exc).__name__)
        print("::error::NAVER_QUEUE_STOPPED " + code)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
