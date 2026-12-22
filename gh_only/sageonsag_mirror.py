"""Exact copies of verified general Daangn posts; no independent enrichment or link issuance."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib import error, request
from urllib.parse import urlsplit
import zipfile

from gh_only.jirum_manual_publisher import DISCLOSURE, RESTORED_CAFE, SAGEONSAG_CAFE, restored_live_gate
from gh_only.coupang_partners_api import issued_link_url
from gh_only.jirum_manual_queue import GithubState

ROOT = Path("sageonsag-mirror-outbox")
LEDGER_PATH = "state/daangn_sageonsag_mirror.json"
ARTIFACT_PREFIX = "daangn-sageonsag-copy-"
SCHEMA = "sageonsag-exact-mirror-v1"
MAX_ASSET = 8_000_000
MAX_ARCHIVE = 80_000_000
ASSET_NAME = re.compile(r"(hero|chart)\.(jpg|jpeg|png|webp)")
VERIFIED = "POST_PUBLISHED_AND_FORMAT_VERIFIED"


def now():
    return datetime.now(timezone.utc)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except (AttributeError, ValueError, TypeError):
        return None


def fresh(article, reference=None):
    source_time = timestamp(article.get("posted_at_utc"))
    if not source_time:
        return False
    age = ((reference or now()) - source_time).total_seconds()
    return -300 <= age < 3600


def valid_post_url(url, cafe):
    if not isinstance(url, str):
        return False
    u = urlsplit(url)
    return (u.scheme == "https" and u.netloc == "cafe.daangn.com"
            and u.query in ("", "from=write") and not u.fragment
            and re.fullmatch(re.escape(urlsplit(cafe).path) + r"/posts/(?:[A-Za-z0-9_-]|%[0-9A-Fa-f]{2})+", u.path) is not None
            and not u.path.endswith("/new"))


def asset_info(file):
    raw = file.read_bytes()
    if not 0 < len(raw) <= MAX_ASSET:
        raise ValueError("SAGEONSAG_ASSET_SIZE_INVALID")
    return {"name": file.name, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def validate_payload(manifest, folder):
    if manifest.get("schema") != SCHEMA:
        raise ValueError("SAGEONSAG_SCHEMA_INVALID")
    a = manifest.get("article")
    if not isinstance(a, dict):
        raise ValueError("SAGEONSAG_ARTICLE_MISSING")
    sid = a.get("source_id")
    run = manifest.get("original_run_id")
    if (type(sid) is not int or sid <= 0 or not isinstance(run, str) or not run.isdecimal()
            or not valid_post_url(manifest.get("original_post_url"), RESTORED_CAFE)
            or not timestamp(a.get("posted_at_utc"))):
        raise ValueError("SAGEONSAG_ORIGINAL_RECEIPT_INVALID")
    title, body, link = a.get("title"), a.get("body"), a.get("candidate_url")
    receipt = a.get("official_link_receipt")
    if (not isinstance(title, str) or not title or len(title) > 150
            or not isinstance(body, str) or not body or len(body) > 9000
            or not body.endswith(DISCLOSURE)
            or not issued_link_url(link) or body.count(link) != 1
            or not isinstance(receipt, dict) or receipt.get("issued_by") != "COUPANG_PARTNERS_API"
            or "subid_requested" not in receipt or receipt["subid_requested"] is not None
            or receipt.get("partners_link") != link
            or receipt.get("status") != "LINK_READY"
            or receipt.get("telegram_message_id") != sid
            or receipt.get("product_id") != a.get("product_id")
            or receipt.get("item_id") != a.get("item_id")):
        raise ValueError("SAGEONSAG_EXACT_COPY_INVALID")
    result = dict(a)
    for kind in ("hero", "chart"):
        spec = manifest.get(kind)
        if spec is None and kind == "chart":
            result["chart_image"] = None
            continue
        if not isinstance(spec, dict):
            raise ValueError("SAGEONSAG_ASSET_MISSING")
        name = spec.get("name")
        if not isinstance(name, str) or not ASSET_NAME.fullmatch(name) or not name.startswith(kind + "."):
            raise ValueError("SAGEONSAG_ASSET_NAME_INVALID")
        file = folder / name
        if not file.is_file() or file.is_symlink() or asset_info(file) != spec:
            raise ValueError("SAGEONSAG_ASSET_HASH_MISMATCH")
        result["image" if kind == "hero" else "chart_image"] = file
    result["mirror_exact_assets"] = True
    return result


def export_verified(article, outcome, run_id, *, root=ROOT):
    """Called only after the general cafe's durable verified checkpoint."""
    if (outcome.get("status") != VERIFIED or not outcome.get("submit_attempted")
            or not valid_post_url(outcome.get("post_url"), RESTORED_CAFE)
            or not isinstance(outcome.get("published_title"), str)
            or not fresh(article)):
        raise ValueError("SAGEONSAG_ORIGINAL_NOT_VERIFIED")
    sid = article["source_id"]
    manifest = {"schema": SCHEMA, "original_run_id": str(run_id),
                "original_post_url": outcome["post_url"],
                "article": {k: article.get(k) for k in (
                    "source_id", "body", "candidate_url", "official_link_receipt",
                    "posted_at_utc", "product_id", "item_id", "vendor_item_id")}}
    manifest["article"]["title"] = outcome["published_title"]
    root.mkdir(parents=True, exist_ok=True)
    destination = root / str(sid)
    if destination.exists():
        raise ValueError("SAGEONSAG_DUPLICATE_LOCAL_EXPORT")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / str(sid)
        folder.mkdir()
        for kind, field in (("hero", "image"), ("chart", "chart_image")):
            source = article.get(field)
            if source is None and kind == "chart":
                manifest[kind] = None
                continue
            source = Path(source)
            target = folder / (kind + source.suffix.lower())
            if not ASSET_NAME.fullmatch(target.name):
                raise ValueError("SAGEONSAG_ASSET_EXTENSION_INVALID")
            shutil.copyfile(source, target)
            manifest[kind] = asset_info(target)
        validate_payload(manifest, folder)
        (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        folder.rename(destination)
    print("SAGEONSAG_EXACT_EXPORT source_id=" + str(sid))


def extract_archive(raw, folder):
    if len(raw) > MAX_ARCHIVE:
        raise ValueError("SAGEONSAG_ARCHIVE_TOO_LARGE")
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 300 or sum(x.file_size for x in entries) > MAX_ARCHIVE:
            raise ValueError("SAGEONSAG_ARCHIVE_LIMIT")
        seen = set()
        for entry in entries:
            if entry.is_dir():
                if not re.fullmatch(r"[1-9]\d*/", entry.filename):
                    raise ValueError("SAGEONSAG_ARCHIVE_PATH_INVALID")
                continue
            if not re.fullmatch(r"[1-9]\d*/(?:manifest\.json|(?:hero|chart)\.(?:jpg|jpeg|png|webp))", entry.filename):
                raise ValueError("SAGEONSAG_ARCHIVE_PATH_INVALID")
            if entry.filename in seen or not 0 < entry.file_size <= MAX_ASSET:
                raise ValueError("SAGEONSAG_ARCHIVE_ENTRY_INVALID")
            seen.add(entry.filename)
            target = folder / entry.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(entry))


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download_artifact(store, ident):
    if type(ident) is not int or ident <= 0:
        raise ValueError("SAGEONSAG_ARTIFACT_ID_INVALID")
    url = f"https://api.github.com/repos/{store.repo}/actions/artifacts/{ident}/zip"
    req = request.Request(url, headers={"Authorization": f"Bearer {store.token}",
        "Accept": "application/vnd.github+json", "User-Agent": "SageonsagMirror/1.0"})
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=30) as resp:
            return resp.read(MAX_ARCHIVE + 1)
    except error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        target = exc.headers.get("Location", "")
        exc.close()
        if urlsplit(target).scheme != "https":
            raise ValueError("SAGEONSAG_ARTIFACT_REDIRECT_INVALID")
    # Signed download URL: never forward the Github token to another host.
    with request.urlopen(target, timeout=45) as resp:
        return resp.read(MAX_ARCHIVE + 1)


def recent_artifacts(store):
    endpoint = f"https://api.github.com/repos/{store.repo}/actions/artifacts?per_page=100"
    for page in range(1, 4):
        data = store.api("GET", url=endpoint + f"&page={page}")
        rows = data.get("artifacts", [])
        for row in rows:
            created = timestamp(row.get("created_at"))
            if created is None or (now() - created).total_seconds() >= 3600:
                continue
            run = row.get("workflow_run") or {}
            run_id = run.get("id")
            if (row.get("expired") is not False or type(run_id) is not int
                    or run.get("head_branch") != "main"
                    or run.get("head_repository_id") != run.get("repository_id")
                    or row.get("name") != ARTIFACT_PREFIX + str(run_id)):
                continue
            yield row["id"], str(run_id)
        if len(rows) < 100:
            break


class Ledger:
    def __init__(self, store):
        self.store = store
        self.url = f"https://api.github.com/repos/{store.repo}/contents/{LEDGER_PATH}"

    def read(self):
        raw = self.store.api("GET", url=self.url)
        value = json.loads(base64.b64decode(raw["content"]))
        if value.get("schema") != SCHEMA or not isinstance(value.get("receipts"), dict):
            raise ValueError("SAGEONSAG_LEDGER_INVALID")
        return value, raw["sha"]

    def change(self, fn):
        for _ in range(6):
            state, sha = self.read()
            result = fn(state)
            if result is None:
                return None
            payload = {"message": "state: Sageonsag mirror checkpoint [skip ci]", "sha": sha,
                       "branch": "main", "content": base64.b64encode(
                           (json.dumps(state, ensure_ascii=False) + "\n").encode()).decode()}
            try:
                self.store.api("PUT", payload, url=self.url)
            except error.HTTPError as exc:
                if exc.code == 409:
                    time.sleep(0.5)
                    continue
                raise
            # Confirm the write before any submit. A crash or ambiguous response
            # preserves the claim rather than causing a second click.
            for _ in range(8):
                observed, _ = self.read()
                if observed == state:
                    return result
                time.sleep(1)
            raise RuntimeError("SAGEONSAG_LEDGER_CHECKPOINT_NOT_VISIBLE")
        raise RuntimeError("SAGEONSAG_LEDGER_CONFLICT")

    def claim(self, manifest, execution_id):
        sid = str(manifest["article"]["source_id"])
        def update(state):
            receipts = state["receipts"]
            old = receipts.get(sid)
            if old is not None and old.get("status") != "ABORTED_BEFORE_SUBMIT":
                return None
            for key in list(receipts):
                archived_at = timestamp(receipts[key].get("at"))
                if archived_at and now() - archived_at > timedelta(days=3):
                    receipts.pop(key)
            claim = {"status": "CLAIMED", "original_post_url": manifest["original_post_url"],
                     "original_run_id": manifest["original_run_id"],
                     "claim_run_id": execution_id, "at": now().isoformat()}
            receipts[sid] = claim
            return claim
        return self.change(update)

    def finish(self, sid, claim, outcome):
        def update(state):
            if state["receipts"].get(str(sid)) != claim:
                raise RuntimeError("SAGEONSAG_CLAIM_LOST_NO_REPOST")
            status = outcome.get("status")
            post_url = outcome.get("post_url")
            if status == VERIFIED and valid_post_url(post_url, SAGEONSAG_CAFE):
                status = "PUBLISHED_VERIFIED"
            elif status == "ABORTED_BEFORE_SUBMIT" and outcome.get("submit_attempted") is False:
                post_url = None
            else:
                status = "REVIEW_REQUIRED"
            state["receipts"][str(sid)] = {**claim, "status": status,
                "post_url": post_url if valid_post_url(post_url, SAGEONSAG_CAFE) else None,
                "at": now().isoformat()}
            return status
        return self.change(update)


def source_confirmed(manifest, state):
    a = manifest["article"]
    receipt = state.get("published", {}).get(str(a["source_id"]), {})
    return (receipt.get("status") == "PUBLISHED_VERIFIED"
            and receipt.get("post_url") == manifest["original_post_url"]
            and receipt.get("run_id") == manifest["original_run_id"]
            and receipt.get("posted_at_utc") == a.get("posted_at_utc")
            and receipt.get("product_id") == a.get("product_id")
            and receipt.get("item_id") == a.get("item_id"))


def mirror_one(manifest, article, store, ledger, execution_id, publisher):
    sid = article["source_id"]
    if not fresh(article) or not source_confirmed(manifest, store.read()[0]):
        return "SKIPPED_STALE_OR_UNVERIFIED"
    claim = ledger.claim(manifest, execution_id)
    if claim is None:
        return "SKIPPED_ALREADY_CLAIMED"
    # Publisher has the same formatting and exact original assets. In case of
    # a crash, do not repeat any uncertain submission.
    try:
        outcome = publisher(article)
    except Exception:
        outcome = {"status": "PUBLISH_EXCEPTION", "submit_attempted": None}
    status = ledger.finish(sid, claim, outcome)
    print("SAGEONSAG_MIRROR_RESULT", sid, status, outcome.get("failure_stage"),
          outcome.get("error_reason"))
    return status


def main():
    from gh_only.jirum_manual_publisher import SAGEONSAG_PUBLISH_PAUSED
    if SAGEONSAG_PUBLISH_PAUSED:
        print("SAGEONSAG_PAUSED_NO_SCAN_NO_POST")
        return 0
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1" or not restored_live_gate()
            or os.getenv("DAANGN_SAGEONSAG_MIRROR_MODE") != "true"):
        raise RuntimeError("SAGEONSAG_MIRROR_GATE_CLOSED")
    execution_id = os.environ["GITHUB_RUN_ID"]
    from gh_only.jirum_manual_publisher import publish_one
    store = GithubState()
    ledger = Ledger(store)
    errors = 0
    with tempfile.TemporaryDirectory() as tmp:
        folders = []
        for ident, run_id in recent_artifacts(store):
            dest = Path(tmp) / str(ident)
            dest.mkdir()
            try:
                extract_archive(download_artifact(store, ident), dest)
                for file in dest.glob("*/manifest.json"):
                    manifest = json.loads(file.read_text("utf-8"))
                    if (manifest.get("original_run_id") != run_id
                            or str(manifest.get("article", {}).get("source_id")) != file.parent.name):
                        raise ValueError("SAGEONSAG_ARTIFACT_ORIGIN_INVALID")
                    article = validate_payload(manifest, file.parent)
                    folders.append((article["source_id"], manifest, article))
            except Exception as exc:
                print("::warning::SAGEONSAG_ARTIFACT_REJECTED", ident, type(exc).__name__)
                errors += 1
        for _, manifest, article in sorted(folders, key=lambda row: row[0]):
            result = mirror_one(manifest, article, store, ledger, execution_id, publish_one)
            if result in ("REVIEW_REQUIRED", "ABORTED_BEFORE_SUBMIT"):
                errors += 1
                # Keep the primary channel isolated; the next scheduled mirror
                # may try fresh pre-submit failures, never uncertain ones.
                break
    print("SAGEONSAG_MIRROR_COMPLETE", "errors=" + str(errors))
    return 2 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
