"""Independent Jirum -> Naver Blog FIFO using the existing Oracle-triggered Actions run.

Never changes the Daangn FIFO or Telegram worker. Only a bounded,
pre-submit photo-availability retry is allowed. A fresh source timestamp,
verified photo, exact product/item ID and API-issued owner link are required
before any blog submission. Live submission is an explicit opt-in.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
import re
import time
from pathlib import Path
from urllib import error
from urllib.parse import parse_qs, urlsplit

from gh_only import jirum_manual_queue as old
from gh_only import lowchart_deferred as retry_queue
from gh_only import naver_muse_handoff as muse_handoff
from gh_only.default_deal_automation import enrich_deal, resolve_source, UnresolvedSourceIdentity
from gh_only.pipeline import fetch_public_html, enrich_posts

STATE_PATH = "state/naver_blog_jirum_fifo.json"
SCHEMA = "naver-blog-jirum-fifo-v1"
DRAFT_DIR = Path("naver-blog-one-draft")
MAX_PENDING = 40
MAX_HISTORY = 200
DISCLOSURE = "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
NAVER_BLOG_SUBID = None  # No optional subId in official API requests.
NAVER_TITLE_MAX_UTF16_UNITS = 88
STALE_PUBLISH_CLAIM_SECONDS = 30 * 60
# One Oracle event can drain a bounded FIFO burst without another runner.
MAX_BATCH_POSTS = 6
BATCH_POST_GAP_SECONDS = 10
BATCH_MAX_ELAPSED_SECONDS = 10 * 60
BATCH_MIN_NEXT_POST_BUDGET_SECONDS = 180
# GitHub Contents GET may briefly lag a successful PUT on the branch.
# A confirmed POST receipt is never an instruction to publish again.
BATCH_COMMIT_VISIBILITY_READS = 12
BATCH_COMMIT_VISIBILITY_SLEEP_SECONDS = 1


# SEO title (kim 2027-01-02): product name first so a product-name search
# matches the front of the title, then the 쿠팡 핫딜 search terms, keeping
# any trailing [NN%할인] badge last:
#   "클릭유 1A등급 우유, 950ml, 8개 쿠팡 핫딜 [38%할인]"
#   "상품명 쿠팡 핫딜 특가"            (no verified discount)
NAVER_SEO_TITLE_RE = re.compile(
    r" 쿠팡 (?:핫딜|골드박스)(?: 특가)?"
    r"(?: \[[0-9]{1,3}%할인\]| \[유사상품가 대비 [0-9]{1,3}%↓\])?$"
)


def naver_title(title: str) -> str:
    """Rewrite a hotdeal headline product-first and fit the 88-unit limit.

    Accepts the legacy "[쿠팡🔥핫딜] 상품명 [NN%할인]" form, the goldbox
    variant, and an already-SEO title (idempotent). The product name leads,
    "쿠팡 핫딜" follows it, and a trailing discount badge stays last.
    Use UTF-16 code units since emoji occupy two units in browser editors.
    """
    if not isinstance(title, str) or not title.strip():
        raise ValueError("NAVER_TITLE_PREFIX_INVALID")
    original = re.sub(r"\s+", " ", title).strip()
    keyword = "쿠팡 핫딜"
    for prefix, word in (("[쿠팡🔥핫딜] ", "쿠팡 핫딜"),
                         ("[쿠팡🎁골드박스] ", "쿠팡 골드박스")):
        if original.startswith(prefix):
            keyword = word
            original = original[len(prefix):].strip()
            break
    match = re.search(
        r"( \[[0-9]{1,3}%할인\]| \[유사상품가 대비 [0-9]{1,3}%↓\])$",
        original)
    suffix = match.group(1) if match else ""
    product = original[:len(original) - len(suffix) if suffix else None].strip()
    # Strip an existing SEO tail so re-running never duplicates it.
    tail = re.search(r" 쿠팡 (?:핫딜|골드박스)(?: 특가)?$", product)
    if tail:
        keyword = tail.group(0).strip().removesuffix(" 특가")
        product = product[:tail.start()].strip()
    if not product:
        raise ValueError("NAVER_TITLE_PRODUCT_MISSING")
    tail_text = f" {keyword}" + ("" if suffix else " 특가") + suffix

    def units(value: str) -> int:
        return len(value.encode("utf-16-le")) // 2

    if units(product + tail_text) <= NAVER_TITLE_MAX_UTF16_UNITS:
        return product + tail_text
    budget = NAVER_TITLE_MAX_UTF16_UNITS - units(tail_text) - 1
    if budget < 8:
        raise ValueError("NAVER_TITLE_INSUFFICIENT_BUDGET")
    out = ""
    for ch in product:
        if units(out + ch) > budget:
            break
        out += ch
    shortened = out.rstrip(" ,") + "…" + tail_text
    if units(shortened) > NAVER_TITLE_MAX_UTF16_UNITS:
        raise ValueError("NAVER_TITLE_SIZE_EXCEEDED")
    return shortened


def archive_stale_claim(state: dict, *, reference: datetime | None = None,
                        writer_finished: bool | None = None) -> bool:
    """Quarantine a dead writer without replaying a potentially posted deal.

    A workflow may have clicked publish before its result was lost. A claim
    can be isolated immediately when GitHub confirms its writer ended.
    Retain the old 30-minute fallback only when status cannot be obtained.
    A known active writer must never be displaced.
    """
    claim = state.get("in_flight")
    if claim is None:
        return False
    reference = reference or datetime.now(timezone.utc)
    claimed_at = old._parse_utc(claim.get("at"))
    if claimed_at is None:
        raise RuntimeError("NAVER_CLAIM_TIMESTAMP_MISSING_MANUAL_REVIEW")
    if writer_finished is False:
        return False
    if (writer_finished is None
            and (reference - claimed_at).total_seconds() < STALE_PUBLISH_CLAIM_SECONDS):
        return False
    if (not state.get("pending")
            or state["pending"][0].get("id") != claim.get("id")):
        raise RuntimeError("NAVER_CLAIM_QUEUE_INCONSISTENT")
    source = state["pending"].pop(0)
    state["skipped"][str(source["id"])] = {
        "reason": "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY",
        "claimed_run_id": claim.get("run_id"),
        "claimed_at": claim.get("at"),
        "source_post_url": source.get("source_post_url"),
        "at": reference.isoformat(),
    }
    state["in_flight"] = None
    validate_state(state)
    return True


def validate_naver_link_subid(url: str, receipt: dict | None = None) -> None:
    """Accept only the untouched API-issued URL with no optional subId.

    The opaque short URL cannot reveal tracking internals, so require a
    receipt from our signed no-subId API request. Reject fabricated AFFSDP.
    """
    from gh_only.coupang_partners_api import issued_link_url
    if (not issued_link_url(url) or not isinstance(receipt, dict)
            or receipt.get("issued_by") != "COUPANG_PARTNERS_API"
            or receipt.get("status") != "LINK_READY"
            or "subid_requested" not in receipt
            or receipt.get("subid_requested") is not None
            or receipt.get("partners_link") != url):
        raise ValueError("NAVER_BLOG_OFFICIAL_LINK_OR_SUBID_INVALID")



def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_state(s: dict) -> None:
    if not isinstance(s, dict) or s.get("schema") != SCHEMA:
        raise ValueError("NAVER_FIFO_INVALID_SCHEMA")
    h = s.get("last_scanned_id")
    if type(h) is not int or h <= 0:
        raise ValueError("NAVER_FIFO_BAD_CURSOR")
    pending = s.get("pending")
    if not isinstance(pending, list) or len(pending) > MAX_PENDING:
        raise ValueError("NAVER_FIFO_BAD_PENDING")
    ids = [x.get("id") for x in pending if isinstance(x, dict)]
    if len(ids) != len(pending) or ids != sorted(set(ids)) or any(
        type(x) is not int or x > h for x in ids
    ):
        raise ValueError("NAVER_FIFO_BAD_IDS")
    old.validate_archive_watermark(s)
    retry_queue.validate(s)
    done, skipped = s.get("published"), s.get("skipped")
    if not isinstance(done, dict) or not isinstance(skipped, dict):
        raise ValueError("NAVER_FIFO_BAD_AUDIT")
    for id_ in ids:
        if str(id_) in done or str(id_) in skipped:
            raise ValueError("NAVER_FIFO_REPLAY_CONFLICT")
    claim = s.get("in_flight")
    if claim is not None and (not isinstance(claim, dict)
                              or claim.get("id") not in ids):
        raise ValueError("NAVER_FIFO_BAD_CLAIM")
    if len(json.dumps(s, ensure_ascii=False).encode("utf-8")) > 750_000:
        raise ValueError("NAVER_FIFO_TOO_LARGE")


class NaverStateConflict(RuntimeError):
    """Known GitHub Contents 409: no blind PUT retry; rebase the operation."""


class Store(old.GithubState):
    """Reuse the existing credential-safe GitHub Contents transport only."""
    def __init__(self):
        super().__init__()
        self.url = f"https://api.github.com/repos/{self.repo}/contents/{STATE_PATH}"

    def read(self):
        response = self.api("GET")
        blob = base64.b64decode(response["content"].replace("\n", ""))
        s = json.loads(blob.decode("utf-8"))
        validate_state(s)
        return s, response["sha"]

    def write(self, state: dict, sha: str, message: str):
        validate_state(state)
        raw = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
        data = {"message": message + " [skip ci]", "content": base64.b64encode(
            raw.encode("utf-8")).decode("ascii"), "sha": sha, "branch": "main"}
        try:
            response = self.api("PUT", data)
        except error.HTTPError as exc:
            # For a confirmed 409, GitHub refused this stale commit. Read the
            # persisted state once; the CALLER may recompute an operation from
            # the latest SHA, but never replay this identical PUT.
            confirmed, _ = self.read()
            if confirmed == state:
                return
            if exc.code == 409:
                raise NaverStateConflict("NAVER_STATE_KNOWN_409_REBASE") from exc
            raise RuntimeError("NAVER_STATE_COMMIT_UNCERTAIN") from exc
        except (error.URLError, TimeoutError) as exc:
            # Transport errors may have committed despite a lost response.
            # Do not retry an ambiguous write.
            confirmed, _ = self.read()
            if confirmed == state:
                return
            raise RuntimeError("NAVER_STATE_COMMIT_UNCERTAIN") from exc
        if not response.get("commit", {}).get("sha"):
            raise RuntimeError("NAVER_STATE_COMMIT_UNCONFIRMED")


def source_fresh(row: dict, reference: datetime | None = None) -> bool:
    """Require Telegram's original timestamp, not GitHub scan time."""
    return old.freshness_status(row, reference=reference) == "FRESH"


def expire(s: dict, reference: datetime | None = None) -> int:
    keep = []
    count = 0
    for row in s["pending"]:
        if source_fresh(row, reference=reference):
            keep.append(row)
        else:
            s["skipped"][str(row["id"])] = {
                "reason": "STALE_OR_UNKNOWN_TIMESTAMP", "at": now_utc()
            }
            count += 1
    s["pending"] = keep
    return count


def ingest(s: dict, items: list[dict], reference: datetime | None = None):
    """One source ID maps to at most one queued article; never backfill history."""
    validate_state(s)
    added = 0
    for item in sorted(items, key=lambda x: x["source_message_id"]):
        mid = item["source_message_id"]
        if type(mid) is not int or mid <= s["last_scanned_id"]:
            continue
        if item.get("url_kind") not in old.COUPANG_KINDS:
            continue
        if type(item.get("sale_price_krw")) is not int:
            s["skipped"][str(mid)] = {"reason": "PRICE_NOT_FOUND", "at": now_utc()}
            continue
        row = {
            "id": mid,
            "source_message_id": mid,
            "source_post_url": item["source_post_url"],
            "original_purchase_url": item["original_purchase_url"],
            "title": item.get("title", "")[:180],
            "source_text": item.get("source_text", "")[:2000],
            "sale_price_krw": item["sale_price_krw"],
            "posted_at_utc": item.get("posted_at_utc"),
        }
        if source_fresh(row, reference=reference):
            s["pending"].append(row)
            added += 1
        else:
            s["skipped"][str(mid)] = {"reason": "STALE_OR_UNKNOWN_TIMESTAMP",
                                      "at": now_utc()}
    if items:
        s["last_scanned_id"] = max(
            s["last_scanned_id"], max(i["source_message_id"] for i in items)
        )
    s["pending"].sort(key=lambda r: r["id"])
    expired = expire(s, reference)
    validate_state(s)
    return added, expired


def _after_known_conflict(attempt: int) -> None:
    """Back off only after a confirmed 409; all other write errors stay fatal."""
    print("NAVER_GITHUB_409_REBASE_ATTEMPT=" + str(attempt + 1))
    time.sleep(min(0.35 * (attempt + 1), 1.5))


def claim_writer_finished(store: Store, claim: dict) -> bool | None:
    """Read GitHub run/job state; never infer completion from an error."""
    run_id = str(claim.get("run_id") or "")
    if not re.fullmatch(r"[0-9]{1,20}", run_id):
        return None
    if run_id == os.getenv("GITHUB_RUN_ID"):
        return False
    repo = getattr(store, "repo", None)
    if repo != "mw5114-tech/hotdeal-bot":
        return None
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}"
    try:
        run = store.api("GET", url=url)
        if str(run.get("id")) != run_id:
            return None
        if run.get("status") == "completed":
            return True
        # A Lowchart wakeup timer can keep the parent run alive after the
        # serialized Naver publisher has already stopped.
        jobs = store.api("GET", url=url + "/jobs?per_page=100")
        writers = [j for j in jobs.get("jobs", [])
                   if j.get("name") == "naver-blog-fifo"
                   or str(j.get("name", "")).endswith(" / naver-blog-fifo")]
        if len(writers) == 1 and writers[0].get("status") == "completed":
            return True
        return False
    except Exception:
        print("NAVER_CLAIM_WRITER_STATUS_UNAVAILABLE")
        return None


def naver_session_fingerprint():
    # Opaque marker; no cookies or secret values in state or logs.
    import hashlib
    return hashlib.sha256(("naver-session-v1:" +
        os.getenv("NAVER_BLOG_STORAGE_STATE_JSON", "")).encode()).hexdigest()


def naver_auth_blocked(state):
    block = state.get("naver_auth_block")
    return isinstance(block, dict) and block.get("fingerprint") == naver_session_fingerprint()


def scan(store: Store):
    from gh_only import naver_daily_quota as quota
    if not quota.can_publish():
        print("NAVER_DAILY_QUOTA_PAUSED_NO_NEW_POST")
        return {"ready": False, "quota": True}
    # A Daangn scan or unrelated GitHub state update can advance the branch
    # while Naver is saving its *different* state file. Read and recompute
    # against the latest SHA after a verified 409; never blindly repeat a PUT.
    for attempt in range(5):
        s, sha = store.read()
        if naver_auth_blocked(s):
            print("::warning::NAVER_AUTH_PAUSED_SESSION_REFRESH_REQUIRED")
            return {"ready": False, "auth": True}
        archived = False
        if s["in_flight"] is not None:
            finished = claim_writer_finished(store, s["in_flight"])
            archived = archive_stale_claim(s, writer_finished=finished)
            if not archived:
                print("NAVER_PUBLISH_REVIEW_REQUIRED_NO_NEW_POST")
                return {"ready": False, "review": True}
            print("NAVER_ABANDONED_CLAIM_QUARANTINED_NO_AUTORETRY"
                  + (" writer_finished=true" if finished is True else " age_fallback=true"))
        # Persist a stale-claim quarantine before any maintenance write; never
        # compact a speculative state that has not been committed yet.
        if not archived:
            try:
                s, sha = old.compact_fifo_history(store, s, sha, validator=validate_state)
            except NaverStateConflict:
                if attempt == 4:
                    raise
                _after_known_conflict(attempt)
                continue
        discovered = old.collect_since(s["last_scanned_id"], fetch_public_html, old.older_html)
        added, expired = ingest(s, discovered)
        promoted = retry_queue.promote(s, fresh=source_fresh,
            expire_row=lambda state, row: state["skipped"].__setitem__(str(row["id"]), {"reason": "STALE_OR_UNKNOWN_TIMESTAMP", "at": now_utc()}),
            max_pending=MAX_PENDING, probe=(lambda _row: True) if muse_handoff.enabled() else None
        ) if retry_queue.enabled() or muse_handoff.enabled() else False
        if archived or added or expired or discovered or promoted:
            try:
                store.write(s, sha, "state: Naver scan, quarantine stale claim and expire old deals")
            except NaverStateConflict:
                if attempt == 4:
                    raise
                _after_known_conflict(attempt)
                continue
        result = {"ready": bool(s["pending"]), "new": added, "expired": expired,
                  "archived_stale_claim": archived,
                  "pending": len(s["pending"]), "last_scanned_id": s["last_scanned_id"]}
        print("NAVER_BLOG_FIFO_SCAN " + json.dumps(result, ensure_ascii=False))
        return result
    raise RuntimeError("NAVER_SCAN_CONFLICT_RETRY_EXHAUSTED")


def scan_with_source_wait(store: Store, expected_source_id: int = 0, *,
                          scanner=None, sleeper=None) -> dict:
    """Wait briefly for Oracle's event to reach Telegram's public listing.

    Telegram MTProto can dispatch a source ID before t.me/s/jirum exposes it.
    A single Naver scan used to miss these deals while the independent Daangn
    job (which already waits) published them. Reuse normal durable scanner:
    no extra dispatch, browser or post; never move the cursor speculatively.
    No source ID (e.g., 6-hour backup) retains exactly one scan.
    """
    if type(expected_source_id) is not int or not 0 <= expected_source_id < 2**31:
        raise ValueError("NAVER_INVALID_EXPECTED_SOURCE_ID")
    scanner = scanner or scan
    sleeper = sleeper or time.sleep
    for attempt in range(4):
        result = scanner(store)
        # Never delay an already-ready oldest deal for a newer Oracle event.
        # The live batch rescans once after draining the known backlog.
        if (not expected_source_id or result.get("review") or result.get("quota")
                or result.get("auth") or result.get("ready") or result.get("last_scanned_id", 0) >= expected_source_id):
            return result
        if attempt < 3:
            print("NAVER_WAIT_PUBLIC_SOURCE " + json.dumps({
                "expected_source_id": expected_source_id,
                "retry_in_seconds": 20,
            }))
            sleeper(20)
    print("NAVER_PUBLIC_SOURCE_DELAY_BACKUP_REQUIRED " + str(expected_source_id))
    return result


def apply_official_api_link(draft: dict, source_id: int) -> dict:
    """Replace exactly one unissued draft link with the API-issued URL.

    Called only for the Naver pipeline. The Daangn archived pipeline and its
    AFFSDP diagnostic tests are not changed or reactivated.
    """
    from gh_only.coupang_partners_api import create_product_deeplink, issued_link_url
    identity = draft.get("product_identity")
    old_link = draft.get("composed_affiliate_url")
    caption = draft.get("caption")
    if (type(source_id) is not int or source_id <= 0
            or not isinstance(identity, dict)
            or identity.get("status") != "EXACT_ITEM_IDENTIFIED"
            or not isinstance(old_link, str)
            or not old_link.startswith("https://link.coupang.com/re/AFFSDP?")
            or not isinstance(caption, dict)
            or not isinstance(caption.get("caption"), str)
            or caption["caption"].count(old_link) != 1):
        raise RuntimeError("NAVER_OFFICIAL_LINK_REPLACE_PRECONDITION_FAILED")
    official = create_product_deeplink(identity)
    issued = official["partners_link"]
    if (not issued_link_url(issued)
            or official["product_id"] != identity.get("product_id")
            or official["item_id"] != identity.get("item_id")
            or official.get("vendor_item_id") != identity.get("vendor_item_id")
            or official.get("subid_requested") is not None):
        raise RuntimeError("NAVER_OFFICIAL_LINK_ISSUE_IDENTITY_OR_SUBID_MISMATCH")
    draft["caption"]["caption"] = caption["caption"].replace(old_link, issued, 1)
    draft["composed_affiliate_url"] = issued
    draft["official_link_receipt"] = {
        "status": "LINK_READY",
        "issued_by": "COUPANG_PARTNERS_API",
        "telegram_message_id": source_id,
        "partners_link": issued,
        "product_id": identity["product_id"],
        "item_id": identity["item_id"],
        "vendor_item_id": identity.get("vendor_item_id"),
        "subid_requested": NAVER_BLOG_SUBID,
    }
    draft["affsdp"] = {
        "status": "OFFICIAL_PARTNERS_LINK_RECEIPT",
        "official_link_issued": True,
        "commission_attribution_verified": False,
    }
    # An API-issued URL has an auditable origin, but revenue credit is only
    # established by Coupang's separate reports.
    draft["personal_affiliate_link_created"] = True
    print("NAVER_COUPANG_OFFICIAL_API_LINK_READY " + json.dumps({
        "source_id": source_id, "subid_requested": NAVER_BLOG_SUBID,
        "link_host": urlsplit(issued).hostname
    }))
    return draft


class NaverPreSubmitPhotoUnavailable(RuntimeError):
    """No valid product photo; safe to retry only BEFORE a publish claim."""

    def __init__(self, source_id: int):
        self.source_id = source_id
        super().__init__("NAVER_PRE_SUBMIT_PHOTO_EVIDENCE_UNAVAILABLE")


def _photo_unavailable_before_submit(folder: Path, source_id: int) -> bool:
    """Classify only a known missing-photo draft, never arbitrary validations.

    This intentionally does not excuse wrong SKU, unsafe affiliate links,
    login issues, failed editor uploads, or anything after the submit claim.
    """
    try:
        report = json.loads((folder / "drafts.json").read_text("utf-8"))
        rows = report["drafts"]
        if len(rows) != 1:
            return False
        row = rows[0]
        ids = row.get("product_identity") or {}
        photo = row.get("photo") or {}
        return (
            row.get("source_message_id") == source_id
            and ids.get("status") == "EXACT_ITEM_IDENTIFIED"
            and isinstance(ids.get("product_id"), str)
            and isinstance(ids.get("item_id"), str)
            and photo.get("status") == "PHOTO_EVIDENCE_UNAVAILABLE"
            and not photo.get("saved_name")
            and (
                row.get("image_metadata_status") in (
                    "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
                    "LOWCHART_ITEM_PAGE_NOT_FOUND",
                    "LOWCHART_PRODUCT_IMAGE_NOT_FOUND",
                    "LOWCHART_PRODUCT_IMAGE_AMBIGUOUS",
                )
                # 97311: HTTP 200 and exact-item metadata were verified, but
                # downloading the actual product image failed. No submit
                # claim exists yet; use the same bounded pre-submit recovery.
                or (row.get("image_metadata_status") == "LOWCHART_EXACT_ITEM_IMAGE"
                    and row.get("image_http_status") == 200
                    and row.get("image_source") == "lowchart_exact_item_public_page"
                    and row.get("image_product_match") is True
                    and row.get("image_exact_item_page_verified") is True
                    and row.get("lowchart_title_verified") is True)
            )
            and isinstance(row.get("photo_provider_attempts"), list)
        )
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        return False


def make_article(source: dict, output: Path, *, tag: str,
                 manual_test_replay: bool = False):
    """Reuse the tested Daangn price/photo/link pipeline, change only blog copy.

    Manual replay is reserved for a separately authorized single-post script;
    the normal Oracle auto-publisher always uses the 60-minute freshness gate.
    """
    if manual_test_replay:
        ts = old._parse_utc(source.get("posted_at_utc"))
        if ts is None:
            raise RuntimeError("MANUAL_TEST_SOURCE_TIMESTAMP_REQUIRED")
        elapsed = (datetime.now(timezone.utc) - ts).total_seconds()
        if not -300 <= elapsed <= 24 * 3600:
            raise RuntimeError("MANUAL_TEST_SOURCE_OLDER_THAN_24H")
    elif not source_fresh(source):
        raise RuntimeError("SOURCE_EXPIRED_OR_UNTIMED")
    output.mkdir(parents=True, exist_ok=True)
    if not manual_test_replay and muse_handoff.direct_draft_enabled():
        # Resolve only the Coupang product/item identity (shortlink hops or
        # deal1 storefront, neither touches Lowchart), then hand off the
        # unpublished draft at once. No Lowchart photo/history/chart request,
        # no Naver editor, no submit claim. build_receipt issues the
        # official Partners link exactly as in the Lowchart-failure path.
        identity = resolve_source(source)
        if identity.get("status") == "EXACT_ITEM_IDENTIFIED":
            raise muse_handoff.LowchartHandoff(
                source["source_message_id"], identity,
                "LOWCHART_SKIPPED_DIRECT_DRAFT",
                identity.get("link_product_title"))
        if identity.get("status") == "EXACT_ITEM_ID_MISSING":
            raise muse_handoff.LowchartHandoff(
                source["source_message_id"], identity,
                "EXACT_ITEM_ID_REQUIRED")
        raise UnresolvedSourceIdentity(source["source_message_id"], identity)
    draft = enrich_deal(source, output, owner_tag=tag)
    if draft.get("product_identity", {}).get("status") != "EXACT_ITEM_IDENTIFIED":
        raise UnresolvedSourceIdentity(source["source_message_id"], draft.get("product_identity"))
    # Validate photo, identity, title, source timestamp, and price before
    # consuming a rate-limited API request. This first draft is NEVER posted.
    def save_draft():
        (output / "drafts.json").write_text(json.dumps({
            "schema": "github-jirum-default-price-photo-affsdp-draft-v2",
            "drafts": [draft]
        }, ensure_ascii=False), encoding="utf-8")
    save_draft()
    try:
        old.validate_draft(output, source["source_message_id"])
    except RuntimeError as exc:
        if (str(exc) == "POST_EVIDENCE_NOT_READY"
                and _photo_unavailable_before_submit(
                    output, source["source_message_id"])):
            if muse_handoff.enabled():
                raise muse_handoff.LowchartHandoff(source["source_message_id"],
                    draft["product_identity"], "LOWCHART_PHOTO_UNAVAILABLE",
                    draft.get("lowchart_product_title")) from exc
            raise NaverPreSubmitPhotoUnavailable(
                source["source_message_id"]) from exc
        raise
    if muse_handoff.enabled() and os.getenv("JIRUM_LOWCHART_CHART_IMAGE_ENABLED") == "true":
        # When a verified native chart is expected, complete it BEFORE a
        # publish claim; never let the publisher retry a denied chart.
        verified_before_link = old.validate_draft(output, source["source_message_id"])
        chart_identity = verified_before_link.get("chart_identity")
        if chart_identity:
            from gh_only.lowchart_shared_bundle import local_verified_chart, prepare_native_chart
            sid = source["source_message_id"]
            if (local_verified_chart(chart_identity, output, sid) is None
                    and prepare_native_chart(draft["product_identity"], output, sid) is None):
                raise muse_handoff.LowchartHandoff(sid, draft["product_identity"],
                    "LOWCHART_CHART_UNAVAILABLE", draft.get("lowchart_product_title"))
    # Fail closed: if the API returns an error, never fall back to the
    # synthetic AFFSDP draft. No claim/click occurs until the API link passes.
    apply_official_api_link(draft, source["source_message_id"])
    save_draft()
    # Validate the replaced API-issued URL and exact item a second time.
    verified = old.validate_draft(output, source["source_message_id"])
    # Native SmartEditor blocks give real blank paragraphs, a photo directly
    # after the disclosure, and actual bold labels (not literal Markdown).
    from gh_only.naver_blog_format import (
        build_blocks, plain_body, validate_blocks, validate_price_presentation,
    )
    url = verified["candidate_url"]
    validate_naver_link_subid(url, verified.get("official_link_receipt"))
    if verified.get("unissued_affsdp_candidate") is not False:
        raise RuntimeError("NAVER_UNISSUED_AFFILIATE_LINK_BLOCKED")
    blocks = build_blocks(
        draft, verified, source, manual_test_replay=manual_test_replay
    )
    validate_blocks(blocks, url)
    validate_price_presentation(blocks, draft)
    body = plain_body(blocks)
    if not verified["image"]:
        raise RuntimeError("NAVER_DRAFT_UNSAFE")
    return {
        "title": naver_title(verified["title"]), "body": body, "blocks": blocks,
        "image": verified["image"],
        "chart_identity": verified.get("chart_identity"),
        "product_id": verified.get("product_id"), "item_id": verified.get("item_id"),
        "source_id": source["source_message_id"], "link": url,
        "unissued_link": verified["unissued_affsdp_candidate"],
    }


def prepare_next(store: Store):
    s, _ = store.read()
    if s["in_flight"] is not None:
        raise RuntimeError("NAVER_PREVIOUS_SUBMIT_NEEDS_MANUAL_REVIEW")
    if not s["pending"]:
        print("NAVER_FIFO_EMPTY")
        return None
    source = s["pending"][0]
    if not source_fresh(source):
        raise RuntimeError("NAVER_OLDEST_POST_EXPIRED_RESCAN")
    tag = os.environ.get("COUPANG_PARTNER_LPTAG", "")
    if not tag:
        raise RuntimeError("NAVER_OWNER_TAG_MISSING")
    if muse_handoff.enabled() and source.get(retry_queue.MARK):
        raise muse_handoff.LowchartHandoff(source["id"],
            source[retry_queue.MARK]["identity"], "PREVIOUS_LOWCHART_FAILURE")
    if retry_queue.enabled() and source.get(retry_queue.MARK, {}).get("phase") == "retry":
        s = retry_queue.reserve_retry(store, s)
        source = s["pending"][0]
    # Isolate every item's draft and image in a multi-post run.
    return make_article(source, DRAFT_DIR / str(source["id"]), tag=tag)


def claim_before_publish(store: Store, source_id: int, *, article=None) -> bool:
    """Return True only for a durably skipped duplicate; otherwise claim once."""
    # Rebase only pre-submit writes following a known GitHub 409.
    for attempt in range(5):
        state, sha = store.read()
        if (not state["pending"] or state["pending"][0]["id"] != source_id
                or state["in_flight"] is not None
                or str(source_id) in state["published"]
                or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_FIFO_CHANGED_BEFORE_CLAIM")
        previous = old.recent_product_publication(state["published"], article or {})
        if previous is not None:
            row = state["pending"].pop(0)
            state["skipped"][str(source_id)] = {
                "reason": old.DUPLICATE_PRODUCT_REASON,
                "source_post_url": row.get("source_post_url"),
                "product_id": article["product_id"], "item_id": article["item_id"],
                "previous_source_id": previous, "at": now_utc(),
            }
            message = "state: skip same Naver product within 6 hours"
        else:
            state["in_flight"] = {
                "id": source_id, "status": "REVIEW_REQUIRED",
                "run_id": os.environ.get("GITHUB_RUN_ID", "unknown"),
                "at": now_utc(),
            }
            identity = old.exact_product_key(article or {})
            if identity is not None:
                state["in_flight"].update(product_id=identity[0], item_id=identity[1])
            message = "state: Naver one-post pre-submit claim"
        try:
            store.write(state, sha, message)
            if previous is not None:
                print("NAVER_DUPLICATE_PRODUCT_SKIPPED " + json.dumps({
                    "source_id": source_id, "previous_source_id": previous,
                    "product_id": article["product_id"], "item_id": article["item_id"],
                }))
            return previous is not None
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
    raise RuntimeError("NAVER_PRE_SUBMIT_CLAIM_409_EXHAUSTED")


def checkpoint_published(store: Store, source_id: int, url: str) -> None:
    """Only retry GitHub state checkpoint after an already confirmed post.

    Never click the publish button a second time; preserve unrelated writes
    and verify the same one-source in-flight claim for each fresh SHA.
    """
    for attempt in range(5):
        state, sha = store.read()
        previously = state["published"].get(str(source_id))
        if previously is not None:
            if previously.get("url") == url and not any(
                p["id"] == source_id for p in state["pending"]
            ):
                return
            raise RuntimeError("NAVER_PUBLISHED_RECEIPT_CONFLICT")
        if (not state["in_flight"]
                or state["in_flight"]["id"] != source_id
                or not state["pending"]
                or state["pending"][0]["id"] != source_id):
            raise RuntimeError("NAVER_POST_CLAIM_LOST")
        identity = old.exact_product_key(state["in_flight"])
        state["pending"].pop(0)
        state["in_flight"] = None
        receipt = {"url": url, "at": now_utc()}
        if identity is not None:
            receipt.update(product_id=identity[0], item_id=identity[1])
        state["published"][str(source_id)] = receipt
        try:
            store.write(state, sha, "state: Naver blog post published exactly once")
            return
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
    raise RuntimeError("NAVER_PUBLISHED_RECEIPT_409_EXHAUSTED")


class NaverUncertainPostQuarantined(RuntimeError):
    """A possibly published source was durably isolated; never submit again."""

    def __init__(self, source_id: int):
        self.source_id = source_id
        super().__init__("NAVER_UNCERTAIN_POST_QUARANTINED_NO_RETRY")


def checkpoint_uncertain_publication(store: Store, source_id: int) -> None:
    """Archive only this run's exact claimed head, never an unclaimed source."""
    for attempt in range(5):
        state, sha = store.read()
        claim = state.get("in_flight")
        run_id = os.environ.get("GITHUB_RUN_ID", "unknown")
        if (not isinstance(claim, dict)
                or claim.get("id") != source_id
                or claim.get("run_id") != run_id
                or claim.get("status") != "REVIEW_REQUIRED"
                or not state["pending"]
                or state["pending"][0]["id"] != source_id
                or str(source_id) in state["published"]
                or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_UNCERTAIN_CLAIM_CHANGED_MANUAL_REVIEW")
        source = state["pending"].pop(0)
        state["skipped"][str(source_id)] = {
            "reason": "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY",
            "claimed_run_id": run_id, "claimed_at": claim.get("at"),
            "source_post_url": source.get("source_post_url"),
            "at": now_utc(),
        }
        state["in_flight"] = None
        try:
            store.write(state, sha, "state: quarantine unconfirmed Naver submission")
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
            continue
        print("::warning::NAVER_UNCERTAIN_POST_QUARANTINED_NO_RETRY source_id="
              + str(source_id))
        return
    raise RuntimeError("NAVER_UNCERTAIN_CHECKPOINT_EXHAUSTED")


def release_quota_claim(store: Store, source_id: int):
    """A quota refusal before final confirmation cannot have submitted a post."""
    for attempt in range(5):
        state, sha = store.read()
        claim = state.get("in_flight")
        if (not isinstance(claim, dict) or claim.get("id") != source_id
                or claim.get("run_id") != os.environ.get("GITHUB_RUN_ID", "unknown")
                or claim.get("status") != "REVIEW_REQUIRED"
                or not state["pending"] or state["pending"][0]["id"] != source_id
                or str(source_id) in state["published"] or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_QUOTA_CLAIM_CHANGED")
        state["in_flight"] = None
        try:
            store.write(state, sha, "state: Naver quota pause before final click")
            return
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
    raise RuntimeError("NAVER_QUOTA_CLAIM_RELEASE_FAILED")


class NaverPreSubmitTitleDeferred(RuntimeError):
    """A proven pre-click editor title failure was durably deferred or skipped."""

    def __init__(self, source_id: int, status: str):
        self.source_id = source_id
        self.status = status
        super().__init__("NAVER_PRE_SUBMIT_TITLE_" + status)


def checkpoint_pre_submit_title_failure(store: Store, source_id: int) -> str:
    """One fresh-run retry for a proven pre-submit SmartEditor title failure.

    The NaverPreSubmitTitleError class is raised exclusively BEFORE the
    publish button is clicked. Only explicitly typed pre-submit errors may
    release a claim; uncertain or other exceptions remain review-locked.
    Never re-publish a historically skipped source.
    """
    for attempt in range(5):
        state, sha = store.read()
        claim = state.get("in_flight")
        run_id = os.environ.get("GITHUB_RUN_ID", "unknown")
        if (not isinstance(claim, dict)
                or claim.get("id") != source_id
                or claim.get("run_id") != run_id
                or not state["pending"]
                or state["pending"][0]["id"] != source_id
                or str(source_id) in state["published"]
                or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_TITLE_PRE_SUBMIT_CLAIM_CHANGED_REVIEW_REQUIRED")
        row = state["pending"][0]
        previous = row.get("title_prepare_failure_count", 0)
        if type(previous) is not int or not 0 <= previous <= 1:
            raise RuntimeError("NAVER_TITLE_PRE_SUBMIT_RETRY_AUDIT_INVALID")
        if previous == 0 and source_fresh(row):
            row["title_prepare_failure_count"] = 1
            status = "DEFERRED"
        else:
            state["pending"].pop(0)
            state["skipped"][str(source_id)] = {
                "reason": "DEFINITE_PRE_SUBMIT_TITLE_REJECTED_NO_POST",
                "attempts": previous + 1,
                "claimed_run_id": run_id,
                "at": now_utc(),
            }
            status = "SKIPPED_UNVERIFIABLE"
        state["in_flight"] = None
        try:
            store.write(state, sha, "state: Naver title before submit " + status)
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
            continue
        print("NAVER_TITLE_PRE_SUBMIT_" + status + " " + json.dumps({
            "source_id": source_id, "attempts": previous + 1,
            "submit_attempted": False,
            "reason": "NAVER_TITLE_NOT_APPLIED_BEFORE_CLICK",
        }))
        return status
    raise RuntimeError("NAVER_TITLE_PRE_SUBMIT_409_EXHAUSTED")


class NaverPreSubmitEditorDeferred(RuntimeError):
    def __init__(self, source_id: int, http_status):
        self.source_id = source_id
        self.http_status = http_status
        super().__init__("NAVER_PRE_SUBMIT_EDITOR_ACCESS_DEFERRED")


def checkpoint_pre_submit_editor_access(store: Store, source_id: int, http_status, *, auth=False) -> None:
    """Release only our exact claim after a typed, pre-click navigation error.

    Editor access is a channel-wide issue, not a defective product. Keep
    the fresh FIFO head for a future normal run; do not skip newer products
    or try multiple articles against a denied editor. Normal expiry applies.
    """
    run_id = os.environ.get("GITHUB_RUN_ID", "unknown")
    if http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599):
        raise ValueError("NAVER_EDITOR_HTTP_STATUS_INVALID")
    for attempt in range(5):
        state, sha = store.read()
        claim = state.get("in_flight")
        if (not isinstance(claim, dict) or claim.get("id") != source_id
                or claim.get("run_id") != run_id
                or claim.get("status") != "REVIEW_REQUIRED"
                or not state["pending"] or state["pending"][0]["id"] != source_id
                or str(source_id) in state["published"]
                or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_EDITOR_PRE_SUBMIT_CLAIM_CHANGED_REVIEW_REQUIRED")
        row = state["pending"][0]
        row["last_editor_access_failure"] = {
            "run_id": run_id, "http_status": http_status,
            "at": now_utc(), "submit_attempted": False,
        }
        state["in_flight"] = None
        if auth or http_status == 401:
            state["naver_auth_block"] = {"fingerprint": naver_session_fingerprint(),
                                         "detected_at": now_utc(), "reason": "AUTH_REQUIRED"}
        try:
            store.write(state, sha, "state: defer proven pre-submit editor access failure")
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
            continue
        print("::warning title=Naver editor access deferred::"
              + "HTTP " + str(http_status) + "; no publish clicked; retained for normal next run")
        print("NAVER_EDITOR_PRE_SUBMIT_DEFERRED " + json.dumps({
            "source_id": source_id, "http_status": http_status,
            "submit_attempted": False,
        }))
        return
    raise RuntimeError("NAVER_EDITOR_PRE_SUBMIT_409_EXHAUSTED")


def quarantine_title_failure(store: Store, source_id: int) -> None:
    """Compatibility helper for the old explicit skip operation."""
    status = checkpoint_pre_submit_title_failure(store, source_id)
    if status != "SKIPPED_UNVERIFIABLE":
        raise RuntimeError("NAVER_TITLE_FAILURE_DEFERRED_NOT_QUARANTINED")


def checkpoint_pre_submit_photo_unavailable(store: Store, source_id: int) -> str:
    """Audit a known pre-submit photo outage without flagging a failed run.

    First run defers; a second independent Oracle/backup execution may
    recover the same source with a different runner/IP. If still missing,
    archive safely so one broken source cannot block all newer FIFO posts.
    There has been NO claim and NO submit/click for this source.
    """
    for attempt in range(5):
        state, sha = store.read()
        if (state["in_flight"] is not None or not state["pending"]
                or state["pending"][0]["id"] != source_id
                or str(source_id) in state["published"]
                or str(source_id) in state["skipped"]):
            raise RuntimeError("NAVER_PRE_SUBMIT_PHOTO_STATE_CHANGED_REVIEW")
        row = state["pending"][0]
        prior = row.get("photo_prepare_failure_count", 0)
        if type(prior) is not int or not 0 <= prior <= 1:
            raise RuntimeError("NAVER_INVALID_PHOTO_PREPARE_AUDIT")
        if prior == 0:
            row["photo_prepare_failure_count"] = 1
            status = "DEFERRED"
        else:
            state["pending"].pop(0)
            state["skipped"][str(source_id)] = {
                "reason": "NO_VERIFIED_PHOTO_AFTER_TWO_PRE_SUBMIT_RUNS",
                "attempts": 2, "at": now_utc(),
            }
            status = "SKIPPED_UNVERIFIABLE"
        try:
            store.write(
                state, sha, "state: Naver no verified photo before submit " + status)
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
            continue
        print("NAVER_PHOTO_PRE_SUBMIT_" + status + " " + json.dumps({
            "source_id": source_id,
            "attempts": 1 if status == "DEFERRED" else 2,
            "submit_attempted": False,
            "reason": "NO_VERIFIED_PRODUCT_PHOTO",
        }))
        print("::warning title=Naver pre-submit photo unavailable::"
              + "Telegram source " + str(source_id)
              + (" deferred to next Oracle event (no publish clicked)"
                 if status == "DEFERRED"
                 else " archived after two separate failed runs (no publish clicked)"))
        return status
    raise RuntimeError("NAVER_PRE_SUBMIT_PHOTO_409_EXHAUSTED")


def checkpoint_pre_submit_identity_unavailable(
        store: Store, source_id: int, *, reason: str = "SOURCE_EXACT_ITEM_UNRESOLVED") -> str:
    """Archive confirmed external redirects immediately; retry other identities once."""
    if reason not in ("SOURCE_EXACT_ITEM_UNRESOLVED", "SOURCE_NON_COUPANG_DESTINATION"):
        raise ValueError("NAVER_IDENTITY_REASON_INVALID")
    for attempt in range(5):
        state, sha = store.read()
        key = str(source_id)
        if (state["in_flight"] is not None or not state["pending"]
                or state["pending"][0]["id"] != source_id
                or key in state["published"] or key in state["skipped"]):
            raise RuntimeError("NAVER_IDENTITY_QUEUE_CHANGED")
        row = state["pending"][0]
        count = row.get("identity_prepare_failure_count", 0)
        if type(count) is not int or count not in (0, 1):
            raise RuntimeError("NAVER_IDENTITY_RETRY_COUNTER_INVALID")
        if count == 0 and reason != "SOURCE_NON_COUPANG_DESTINATION":
            row["identity_prepare_failure_count"] = 1
            status = "DEFERRED"
        else:
            state["pending"].pop(0)
            state["skipped"][key] = {
                "reason": reason, "attempts": count + 1,
                "at": now_utc(),
            }
            status = ("SKIPPED_NON_COUPANG" if reason == "SOURCE_NON_COUPANG_DESTINATION"
                      else "SKIPPED_UNVERIFIABLE")
        try:
            store.write(state, sha, "state: Naver pre-submit identity " + status)
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
            continue
        print("NAVER_SOURCE_IDENTITY_" + status + " source_id=" + key)
        return status
    raise RuntimeError("NAVER_IDENTITY_CHECKPOINT_EXHAUSTED")


def publish_one(store: Store, *, with_receipt: bool = False):
    """Publish once. Batch callers may request the already checkpointed receipt."""
    from gh_only import naver_daily_quota as quota
    if not quota.can_publish():
        raise quota.NaverDailyQuotaReached()
    if naver_auth_blocked(store.read()[0]):
        print("::warning::NAVER_AUTH_PAUSED_SESSION_REFRESH_REQUIRED")
        raise NaverPreSubmitEditorDeferred(None, 401)
    try:
        article = prepare_next(store)
    except NaverPreSubmitPhotoUnavailable:
        if muse_handoff.enabled():
            raise
        # Brief second *pre-submit* preparation on this same fresh source.
        # A different public image response may succeed; never retry once
        # the actual Naver submit button may have been touched.
        print("NAVER_PHOTO_PRE_SUBMIT_RETRY_AFTER_SECONDS=7")
        time.sleep(7)
        article = prepare_next(store)
    if article is None:
        return None if with_receipt else 0
    source_id = article["source_id"]
    if claim_before_publish(store, source_id, article=article) is True:
        return {"source_id": source_id, "skipped_duplicate": True} if with_receipt else 0
    # Any crash or uncertain confirmation leaves the claim locked. Never
    # automatically retry a second click or repeat that source ID.
    from gh_only.naver_blog_deal_publisher import (
        NaverPreSubmitTitleError, NaverPreSubmitEditorAccessError, submit_one,
    )
    from naver_blog_one_shot import NaverPublicationUncertain
    try:
        url = submit_one(article, os.environ.get("NAVER_BLOG_STORAGE_STATE_JSON", ""),
                         publish=True)
    except quota.NaverDailyQuotaReached as exc:
        if exc.attempted:
            checkpoint_uncertain_publication(store, source_id)
        else:
            release_quota_claim(store, source_id)
        raise
    except NaverPublicationUncertain as exc:
        checkpoint_uncertain_publication(store, source_id)
        raise NaverUncertainPostQuarantined(source_id) from exc
    except NaverPreSubmitEditorAccessError as exc:
        checkpoint_pre_submit_editor_access(store, source_id, exc.status)
        raise NaverPreSubmitEditorDeferred(source_id, exc.status) from exc
    except NaverPreSubmitTitleError as exc:
        # This exception is raised strictly before any Naver publish click.
        # Release only this precise same-run claim; other failures stay
        # locked for manual review to prevent a second submission.
        status = checkpoint_pre_submit_title_failure(store, source_id)
        raise NaverPreSubmitTitleDeferred(source_id, status) from exc
    checkpoint_published(store, source_id, url)
    print("NAVER_BLOG_PUBLISHED " + json.dumps({
        "source_id": source_id, "url": url,
        "unissued_affiliate_candidate": article["unissued_link"]
    }, ensure_ascii=False))
    # Only reveal a receipt to batch after checkpoint_published succeeded.
    return {"source_id": source_id, "url": url} if with_receipt else 0


def wait_for_batch_checkpoint(store: Store, source_id: int, url: str, *,
                              max_reads: int = BATCH_COMMIT_VISIBILITY_READS) -> bool:
    """Wait for an already-committed post to become visible via GitHub GET.

    This function is READ ONLY. It never clicks Naver publish and never PUTs.
    When consistency lags beyond the bounded window, stop the current batch
    successfully; a future trigger can scan the durable state safely.
    """
    from naver_blog_one_shot import publication_log_number
    if (type(source_id) is not int or source_id <= 0
            or publication_log_number(url) is None
            or type(max_reads) is not int or not 1 <= max_reads <= 20):
        raise ValueError("NAVER_BATCH_CHECKPOINT_ARGUMENT_INVALID")
    key = str(source_id)
    for attempt in range(max_reads):
        observed, _ = store.read()
        persisted = observed["published"].get(key)
        if persisted is not None:
            if persisted.get("url") != url:
                raise RuntimeError("NAVER_BATCH_RECEIPT_CONFLICT_STOP")
            if (any(p["id"] == source_id for p in observed["pending"])
                    or observed["in_flight"] is not None):
                raise RuntimeError("NAVER_BATCH_RECEIPT_STATE_INCONSISTENT_STOP")
            if attempt:
                print("NAVER_BATCH_CHECKPOINT_VISIBLE_AFTER_READS=" + str(attempt + 1))
            return True
        if key in observed["skipped"]:
            raise RuntimeError("NAVER_BATCH_RECEIPT_AUDIT_CONFLICT_STOP")
        claim = observed["in_flight"]
        if claim is not None and claim.get("id") != source_id:
            raise RuntimeError("NAVER_BATCH_FOREIGN_CLAIM_STOP")
        if attempt + 1 < max_reads:
            time.sleep(BATCH_COMMIT_VISIBILITY_SLEEP_SECONDS)
    print("NAVER_BATCH_CHECKPOINT_VISIBILITY_DEFERRED_SAFE_STOP " +
          json.dumps({"source_id": source_id, "reads": max_reads}))
    return False


def expire_unclaimed_before_next(store: Store) -> int:
    """Skip stale unclaimed sources before the next queued batch item."""
    for attempt in range(5):
        state, sha = store.read()
        if state["in_flight"] is not None:
            raise RuntimeError("NAVER_PREVIOUS_SUBMIT_NEEDS_MANUAL_REVIEW")
        count = expire(state)
        if not count:
            return 0
        try:
            store.write(state, sha, "state: Naver batch discard expired unclaimed deals")
            print("NAVER_BATCH_EXPIRED_NO_POST=" + str(count))
            return count
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
    raise RuntimeError("NAVER_BATCH_EXPIRE_409_EXHAUSTED")


def checkpoint_muse_handoff(store: Store, source_id: int, exc) -> dict | None:
    """Archive the source once, before printing a Muse-consumable receipt.

    Only a known GitHub 409 is rebased. No repeat provider/API call and no
    publish claim, even when the state write fails or is not yet visible.
    """
    receipt = None
    for attempt in range(5):
        state, sha = store.read()
        if (state["in_flight"] is not None or not state["pending"]
                or state["pending"][0]["id"] != source_id):
            raise RuntimeError("NAVER_MUSE_HANDOFF_HEAD_CHANGED_NO_POST")
        row = state["pending"][0]
        previous = old.recent_product_publication(state["published"], exc.identity)
        if previous is not None:
            audit = {"reason": old.DUPLICATE_PRODUCT_REASON, "at": now_utc(),
                "source_post_url": row.get("source_post_url"),
                "product_id": exc.identity.get("product_id"), "item_id": exc.identity.get("item_id"),
                "previous_source_id": previous}
        else:
            if receipt is None:
                receipt = muse_handoff.build_receipt(row, exc)
            audit = {"reason": muse_handoff.SKIP_REASON, "at": now_utc(),
                "source_post_url": row.get("source_post_url"), "muse_handoff": receipt}
        state["pending"].pop(0)
        state["skipped"][str(source_id)] = audit
        try:
            store.write(state, sha, "state: archive unpublished Naver Muse draft; no Lowchart retry")
            break
        except NaverStateConflict:
            if attempt == 4:
                raise
            _after_known_conflict(attempt)
    for _ in range(BATCH_COMMIT_VISIBILITY_READS):
        observed, _ = store.read()
        if (observed["skipped"].get(str(source_id)) == audit
                and observed["in_flight"] is None
                and not any(p["id"] == source_id for p in observed["pending"])):
            if audit.get("muse_handoff"):
                muse_handoff.emit(receipt, DRAFT_DIR / str(source_id))
                return receipt
            print("NAVER_DUPLICATE_PRODUCT_SKIPPED source_id=" + str(source_id))
            return None
        time.sleep(BATCH_COMMIT_VISIBILITY_SLEEP_SECONDS)
    raise RuntimeError("NAVER_MUSE_HANDOFF_CHECKPOINT_NOT_VISIBLE_NO_POST")


def publish_batch(store: Store, *, max_posts: int = MAX_BATCH_POSTS,
                  rescan=None) -> int:
    """Publish the oldest fresh Telegram deals sequentially and with a hard cap.

    Reuse the existing claim/submit/receipt/checkpoint path for each item.
    Never retry a possibly submitted source; only a durable quarantine permits continuation.
    """
    if type(max_posts) is not int or not 1 <= max_posts <= MAX_BATCH_POSTS:
        raise ValueError("NAVER_BATCH_LIMIT_INVALID")
    from gh_only import naver_daily_quota as quota
    started = time.monotonic()
    published_ids = []
    uncertain_ids = set()
    rescanned = False
    print("NAVER_BATCH_BEGIN " + json.dumps({
        "max_posts": max_posts,
        "gap_seconds": BATCH_POST_GAP_SECONDS,
        "max_elapsed_seconds": BATCH_MAX_ELAPSED_SECONDS,
    }))
    identity_skips = set()
    parked_ids = set()
    muse_ids = set()
    # Allow bounded pre-submit identity retries without consuming the
    # six-success publication cap. A one-item manual batch is unchanged.
    for _ in range(max_posts * 2 if max_posts > 1 else 1):
        if len(published_ids) + len(uncertain_ids) >= max_posts:
            break
        elapsed = time.monotonic() - started
        if elapsed > BATCH_MAX_ELAPSED_SECONDS - BATCH_MIN_NEXT_POST_BUDGET_SECONDS:
            print("NAVER_BATCH_TIME_BUDGET_STOP")
            break
        if not quota.can_publish():
            print("NAVER_DAILY_QUOTA_BATCH_STOP")
            break
        if naver_auth_blocked(store.read()[0]):
            print("::warning::NAVER_AUTH_PAUSED_SESSION_REFRESH_REQUIRED")
            break
        expire_unclaimed_before_next(store)
        state, _ = store.read()
        if state["in_flight"] is not None:
            raise RuntimeError("NAVER_PREVIOUS_SUBMIT_NEEDS_MANUAL_REVIEW")
        if not state["pending"] and rescan is not None and not rescanned:
            # Catch arrivals during the previous publish without waiting for
            # another runner. This is bounded to one scan per live batch.
            rescanned = True
            result = rescan(store)
            if result.get("review") or result.get("quota"):
                break
            expire_unclaimed_before_next(store)
            state, _ = store.read()
            if state["in_flight"] is not None:
                raise RuntimeError("NAVER_PREVIOUS_SUBMIT_NEEDS_MANUAL_REVIEW")
        if not state["pending"]:
            break
        # Never reuse an older cached queue snapshot for the next article.
        # Every previous receipt in this run must still be visible.
        if any(str(i) not in state["skipped"] or any(p["id"] == i for p in state["pending"])
               for i in identity_skips | uncertain_ids):
            print("NAVER_IDENTITY_SKIP_NOT_VISIBLE_SAFE_STOP")
            break
        if any(str(i) not in state["published"] for i in published_ids):
            print("NAVER_BATCH_PREVIOUS_CHECKPOINT_NOT_VISIBLE_SAFE_STOP")
            break
        if published_ids or uncertain_ids:
            # Preserve the anti-burst interval even after a possibly successful post.
            time.sleep(BATCH_POST_GAP_SECONDS)
        if time.monotonic() - started > BATCH_MAX_ELAPSED_SECONDS - BATCH_MIN_NEXT_POST_BUDGET_SECONDS:
            print("NAVER_BATCH_TIME_BUDGET_STOP")
            break
        oldest_id = state["pending"][0]["id"]
        if oldest_id in parked_ids:
            print("NAVER_DEFERRED_STALE_READ_SAFE_STOP")
            break
        print("NAVER_BATCH_NEXT " + json.dumps({
            "source_id": oldest_id,
            "completed_in_run": len(published_ids),
            "remaining_queue_before_post": len(state["pending"]),
        }))
        # publish_one has already clicked once, verified the Naver URL and
        # obtained a successful GitHub state PUT before returning this receipt.
        # The next GET may still show the old blob for a few seconds.
        try:
            receipt = publish_one(store, with_receipt=True)
        except quota.NaverDailyQuotaReached:
            print("NAVER_DAILY_QUOTA_BATCH_STOP")
            break
        except NaverUncertainPostQuarantined as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_UNCERTAIN_SOURCE_CHANGED")
            uncertain_ids.add(oldest_id)
            # A stale GET must never allow replay of the quarantined source.
            visible = False
            for _read in range(BATCH_COMMIT_VISIBILITY_READS):
                observed, _ = store.read()
                audit = observed["skipped"].get(str(oldest_id), {})
                if (audit.get("reason") == "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY"
                        and observed["in_flight"] is None
                        and not any(p["id"] == oldest_id for p in observed["pending"])):
                    visible = True
                    break
                time.sleep(BATCH_COMMIT_VISIBILITY_SLEEP_SECONDS)
            if not visible:
                print("NAVER_UNCERTAIN_CHECKPOINT_NOT_VISIBLE_SAFE_STOP")
                break
            continue
        except muse_handoff.LowchartHandoff as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_MUSE_SOURCE_CHANGED")
            if checkpoint_muse_handoff(store, oldest_id, exc) is not None:
                muse_ids.add(oldest_id)
            identity_skips.add(oldest_id)
            continue
        except retry_queue.DeferredLowchart as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_DEFERRED_SOURCE_CHANGED")
            if muse_handoff.enabled():
                handoff = muse_handoff.LowchartHandoff(oldest_id, exc.identity, "LOWCHART_ACCESS_UNAVAILABLE")
                if checkpoint_muse_handoff(store, oldest_id, handoff) is not None:
                    muse_ids.add(oldest_id)
                identity_skips.add(oldest_id)
                continue
            retry_queue.park_head(store, exc)
            parked_ids.add(oldest_id)
            continue
        except UnresolvedSourceIdentity as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_IDENTITY_SOURCE_CHANGED")
            status = checkpoint_pre_submit_identity_unavailable(store, oldest_id, reason=exc.reason)
            if status == "DEFERRED":
                if max_posts == 1 or len(state["pending"]) < 2:
                    break
                if old.await_identity_retry_checkpoint(store, oldest_id) is None:
                    break
                time.sleep(3)
                print("NAVER_IDENTITY_RETRY_WITH_BACKLOG source_id=" + str(oldest_id))
            else:
                identity_skips.add(oldest_id)
            continue
        except NaverPreSubmitPhotoUnavailable as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_PRE_SUBMIT_PHOTO_SOURCE_CHANGED")
            if muse_handoff.enabled():
                handoff = muse_handoff.LowchartHandoff(oldest_id, {}, "LOWCHART_PHOTO_UNAVAILABLE")
                if checkpoint_muse_handoff(store, oldest_id, handoff) is not None:
                    muse_ids.add(oldest_id)
                identity_skips.add(oldest_id)
                continue
            status = checkpoint_pre_submit_photo_unavailable(
                store, oldest_id)
            # Deferral is not a publish failure: preserve the fresh item
            # for next Oracle dispatch and avoid a misleading failed email.
            # After two independent failed runs, an audited skip unblocks
            # newer verified items. No article with missing photo is posted.
            if status == "DEFERRED":
                break
            if status == "SKIPPED_UNVERIFIABLE":
                continue
            raise RuntimeError("NAVER_PHOTO_PRE_SUBMIT_UNEXPECTED_AUDIT")
        except NaverPreSubmitEditorDeferred as exc:
            if exc.source_id is not None and exc.source_id != oldest_id:
                raise RuntimeError("NAVER_PRE_SUBMIT_EDITOR_SOURCE_CHANGED")
            # Stop this channel's batch without probing the same denied
            # editor for every queued item. Other channels are independent.
            break
        except NaverPreSubmitTitleDeferred as exc:
            if exc.source_id != oldest_id:
                raise RuntimeError("NAVER_PRE_SUBMIT_TITLE_SOURCE_CHANGED")
            if exc.status == "DEFERRED":
                # Another runner can attempt this STILL-FRESH item exactly
                # once. Do not retry a just-discarded editor in this run.
                break
            if exc.status == "SKIPPED_UNVERIFIABLE":
                # The same broken title must not block all later FIFO work.
                continue
            raise RuntimeError("NAVER_TITLE_PRE_SUBMIT_UNEXPECTED_AUDIT")
        except RuntimeError as exc:
            # A fresh item can cross the 60-minute expiry boundary during
            # slow photo/price enrichment or the second pre-submit attempt.
            # No claim or Naver submit exists yet: expire only the stale
            # unclaimed row, preserving the next fresh FIFO item.
            if str(exc) not in (
                "NAVER_OLDEST_POST_EXPIRED_RESCAN",
                "SOURCE_EXPIRED_OR_UNTIMED",
            ):
                raise
            latest, _ = store.read()
            if (latest["in_flight"] is not None
                    or not latest["pending"]
                    or latest["pending"][0]["id"] != oldest_id
                    or source_fresh(latest["pending"][0])):
                raise
            count = expire_unclaimed_before_next(store)
            if not count:
                raise RuntimeError("NAVER_EXPIRED_PRE_SUBMIT_AUDIT_MISSING")
            print("NAVER_EXPIRED_DURING_PREP_NO_POST " + json.dumps({
                "source_id": oldest_id, "expired_count": count,
                "submit_attempted": False,
            }))
            continue
        if (isinstance(receipt, dict) and receipt.get("source_id") == oldest_id
                and receipt.get("skipped_duplicate") is True):
            identity_skips.add(oldest_id)
            continue
        if (not isinstance(receipt, dict)
                or receipt.get("source_id") != oldest_id
                or not isinstance(receipt.get("url"), str)):
            raise RuntimeError("NAVER_BATCH_POST_RETURNED_NO_COMMITTED_RECEIPT")
        published_ids.append(oldest_id)
        if not wait_for_batch_checkpoint(store, oldest_id, receipt["url"]):
            # Never attempt another article against an unconfirmed snapshot,
            # and do not mark a confirmed publication as a failed job.
            break
    latest, _ = store.read()
    print("NAVER_BATCH_COMPLETE " + json.dumps({
        "published_count": len(published_ids),
        "source_ids": published_ids,
        "uncertain_count": len(uncertain_ids),
        "uncertain_source_ids": sorted(uncertain_ids),
        "muse_draft_count": len(muse_ids),
        "muse_source_ids": sorted(muse_ids),
        "pending_remaining": len(latest["pending"]),
    }))
    return 0


def preview_latest():
    """Manual non-publishing editor check of the newest recent Coupang deal.

    Use the latest up-to-24h source only for a manual read-only preview.
    Oracle's normal automatic source freshness window is unchanged.
    """
    from gh_only.naver_blog_latest_manual import latest_coupang, manual_source
    items = enrich_posts(fetch_public_html(), max_posts=100)
    latest = latest_coupang(items)
    if latest is None:
        print("NAVER_PREVIEW_NO_COUPANG_DEAL")
        return 0
    source = manual_source(latest)
    article = make_article(
        source, DRAFT_DIR,
        tag=os.environ.get("COUPANG_PARTNER_LPTAG", ""),
        manual_test_replay=True,
    )
    print("NAVER_PREVIEW_PREPARED " + json.dumps({
        "source_id": article["source_id"], "title_chars": len(article["title"]),
        "body_chars": len(article["body"]), "image": bool(article["image"]),
        "affiliate_candidate_unissued": article["unissued_link"],
    }))
    if os.getenv("NAVER_BLOG_STORAGE_STATE_JSON"):
        from gh_only.naver_blog_deal_publisher import submit_one
        submit_one(article, os.environ["NAVER_BLOG_STORAGE_STATE_JSON"],
                   publish=False)
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("preview", "scan", "post", "batch"))
    args = p.parse_args()
    if args.action == "preview":
        return preview_latest()
    if (os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"
            or os.getenv("GITHUB_REF") != "refs/heads/main"):
        raise RuntimeError("NAVER_UNSUPPORTED_RUN_CONTEXT")
    store = Store()
    if args.action == "scan":
        expected = int(os.getenv("JIRUM_EXPECTED_SOURCE_ID") or "0")
        result = scan_with_source_wait(store, expected)
        output = os.getenv("GITHUB_OUTPUT")
        if output:
            with open(output, "a", encoding="utf-8") as fh:
                fh.write("ready=" + ("true" if result.get("ready") else "false") + "\n")
        return 0
    if os.getenv("NAVER_BLOG_PUBLISH_ENABLED") != "true":
        print("NAVER_BLOG_PUBLISH_PAUSED")
        return 0
    if args.action == "batch":
        expected = int(os.getenv("JIRUM_EXPECTED_SOURCE_ID") or "0")
        return publish_batch(store, rescan=lambda current: scan_with_source_wait(current, expected))
    if muse_handoff.enabled():
        return publish_batch(store, max_posts=1)
    from gh_only import naver_daily_quota as quota
    try:
        return publish_one(store)
    except quota.NaverDailyQuotaReached:
        print("NAVER_DAILY_QUOTA_PAUSED_NO_NEW_POST")
        return 0
    except NaverPreSubmitEditorDeferred:
        print("NAVER_EDITOR_PAUSED_NO_NEW_POST")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
