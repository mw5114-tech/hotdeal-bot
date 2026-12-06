"""Persistent pre-submit 403 deferral; all writes remain under channel job locks."""
from datetime import datetime, timezone
from pathlib import Path
import argparse, copy, math, os, re, tempfile, time

KEY = "lowchart_deferred"
MARK = "lowchart_retry"
WAIT_SECONDS = 300

class DeferredLowchart(RuntimeError):
    def __init__(self, source_id, identity, retry_after=0):
        self.source_id = source_id
        self.identity = exact_identity(identity)
        self.retry_after = retry_after if type(retry_after) is int and retry_after > 0 else 0
        super().__init__("LOWCHART_PRE_SUBMIT_403_OR_CACHE_WAIT")

def enabled():
    return os.getenv("JIRUM_LOWCHART_DEFERRED_ENABLED") == "true"

def exact_identity(identity):
    if not isinstance(identity, dict) or identity.get("status") != "EXACT_ITEM_IDENTIFIED":
        raise ValueError("LOWCHART_DEFERRED_INVALID_IDENTITY")
    result = {"status": "EXACT_ITEM_IDENTIFIED", "url_kind": identity.get("url_kind")}
    for key in ("product_id", "item_id", "vendor_item_id"):
        value = identity.get(key)
        if value is None and key == "vendor_item_id":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,18}", value):
            raise ValueError("LOWCHART_DEFERRED_INVALID_IDENTITY")
        result[key] = value
    return result

def validate(state):
    rows = state.get(KEY, [])
    pending = state["pending"]
    if not isinstance(rows, list) or len(rows) > 300:
        raise ValueError("LOWCHART_DEFERRED_BAD_QUEUE")
    ids = [r["id"] for r in pending]
    archived = state.get("archived_through_id", 0)
    audits = ("published", "skipped", "skipped_expired", "skipped_unverifiable", "skipped_busan_discount")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("LOWCHART_DEFERRED_BAD_ROW")
        sid = row.get("id")
        if (type(sid) is not int or not archived < sid <= state["last_scanned_id"]
                or sid in ids or any(str(sid) in state.get(k, {}) for k in audits)
                or MARK not in row):
            raise ValueError("LOWCHART_DEFERRED_DUPLICATE_OR_REPLAY")
        ids.append(sid)
    for row in rows + pending:
        if MARK not in row:
            continue
        m = row[MARK]
        if (not isinstance(m, dict) or m.get("phase") not in ("retry", "cache")
                or type(m.get("not_before")) is not int or m["not_before"] <= 0
                or not isinstance(m.get("run_id"), str)):
            raise ValueError("LOWCHART_DEFERRED_BAD_MARKER")
        exact_identity(m.get("identity"))

def cached_bundle(row, folder):
    """Cache only: never fetch the provider's HTML, search, CDN or chart."""
    from gh_only.lowchart_shared_bundle import recover_bundle
    from gh_only.lowchart_sku_cache import recover_sku_bundle
    m = row[MARK]
    identity = exact_identity(m["identity"])
    sid = row["id"]
    return (recover_bundle(sid, identity, folder, wait=False, require_chart=True)
            or recover_sku_bundle(sid, identity, folder, after_403=True))

def cache_ready(row):
    with tempfile.TemporaryDirectory() as path:
        return cached_bundle(row, Path(path)) is not None

def promote(state, *, fresh, expire_row, max_pending, now=None, probe=None):
    """Activate eligible rows only; parked rows do not occupy the FIFO head."""
    if not state.get(KEY) or state["in_flight"] is not None:
        return False
    now = time.time() if now is None else now
    probe = probe or cache_ready
    changed = False
    keep = []
    for row in state[KEY]:
        if not fresh(row):
            expire_row(state, row)
            changed = True
            continue
        marker = row[MARK]
        ready = (marker["phase"] == "retry" and now >= marker["not_before"])
        # Cache recovery is allowed even before the direct retry deadline;
        # when a cache hit is used the provider must not be contacted.
        if not ready:
            try:
                ready = probe(row)
            except (OSError, ValueError, RuntimeError):
                ready = False
            if ready and marker["phase"] != "cache":
                row[MARK]["phase"] = "cache"
                changed = True
        if ready and len(state["pending"]) < max_pending:
            state["pending"].append(row)
            changed = True
        else:
            keep.append(row)
    state[KEY] = keep
    state["pending"].sort(key=lambda r: r["id"])
    return changed

def _read_visible(store, predicate, sleeper=None):
    sleeper = sleeper or time.sleep
    for i in range(12):
        state, _ = store.read()
        if predicate(state):
            return state
        if i < 11:
            sleeper(1)
    raise RuntimeError("LOWCHART_DEFERRED_CHECKPOINT_NOT_VISIBLE_NO_POST")

def park_head(store, exc, *, now=None, sleeper=None):
    """Called only for a proven pre-submit 403 or an unavailable cached bundle."""
    now = time.time() if now is None else now
    state, sha = store.read()
    sid = exc.source_id
    if state["in_flight"] is not None or not state["pending"] or state["pending"][0]["id"] != sid:
        raise RuntimeError("LOWCHART_DEFERRED_HEAD_CHANGED_NO_POST")
    row = state["pending"].pop(0)
    old = row.get(MARK)
    if old and exact_identity(old["identity"]) != exc.identity:
        raise RuntimeError("LOWCHART_DEFERRED_IDENTITY_CHANGED_NO_POST")
    phase = "cache" if old else "retry"
    due = math.ceil(now + max(WAIT_SECONDS, exc.retry_after))
    row[MARK] = {"phase": phase, "not_before": due, "identity": exc.identity,
                 "run_id": os.getenv("GITHUB_RUN_ID", "")}
    row["photo_prepare_failure_count"] = 1
    state.setdefault(KEY, []).append(row)
    store.write(state, sha, "state: park pre-submit Lowchart " + phase)
    observed = _read_visible(store, lambda s: (
        s["in_flight"] is None and not any(r["id"] == sid for r in s["pending"])
        and any(r["id"] == sid and r.get(MARK) == row[MARK] for r in s.get(KEY, []))), sleeper)
    print("LOWCHART_DEFERRED_PARKED source_id=%s phase=%s not_before=%s" % (sid, phase, due), flush=True)
    return observed

def reserve_retry(store, state, *, sleeper=None, now=None):
    """Consume the second direct round BEFORE any HTTP, so crashes cannot replay it.
    The caller receives the original retry snapshot for one attempt only.
    """
    if not state["pending"]:
        return state
    head = state["pending"][0]
    m = head.get(MARK)
    if not m or m["phase"] != "retry":
        return state
    now = time.time() if now is None else now
    if now < m["not_before"]:
        raise RuntimeError("LOWCHART_RETRY_NOT_DUE_NO_REQUEST")
    sid = head["id"]
    latest, sha = store.read()
    if (latest["in_flight"] is not None or not latest["pending"]
            or latest["pending"][0] != head):
        raise RuntimeError("LOWCHART_RETRY_RESERVATION_CHANGED_NO_REQUEST")
    original = copy.deepcopy(latest)
    latest["pending"][0][MARK]["phase"] = "cache"
    store.write(latest, sha, "state: consume second Lowchart round before network")
    _read_visible(store, lambda s: (s["in_flight"] is None and s["pending"]
        and s["pending"][0]["id"] == sid
        and s["pending"][0].get(MARK, {}).get("phase") == "cache"), sleeper)
    return original

def wakeups(state, run_id):
    """Only new first-round deferrals created by this job need timer dispatch."""
    out = set()
    for row in state.get(KEY, []):
        m = row[MARK]
        if m["phase"] != "retry" or m["run_id"] != run_id:
            continue
        try:
            expiry = datetime.fromisoformat(row["posted_at_utc"].replace("Z", "+00:00")).timestamp()+3600
        except (ValueError, TypeError, KeyError):
            continue
        if m["not_before"] < expiry:
            out.add(m["not_before"])
    return sorted(out)

def main():
    p = argparse.ArgumentParser()
    p.add_argument("channel", choices=("naver", "cafe", "busan"))
    args = p.parse_args()
    if args.channel == "naver":
        from gh_only.naver_blog_jirum import Store
        store = Store()
    else:
        from gh_only.jirum_manual_queue import GithubState
        if args.channel == "busan":
            os.environ["DAANGN_BUSAN_CAFE_MODE"] = "true"
        store = GithubState()
    state, _ = store.read()
    due = wakeups(state, os.getenv("GITHUB_RUN_ID", ""))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        f.write("due=" + " ".join(map(str, due)) + "\n")

if __name__ == "__main__":
    main()
