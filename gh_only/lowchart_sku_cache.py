"""Exact SKU index of already verified original media; no new provider requests."""
from __future__ import annotations
import base64
import json
import os
from datetime import datetime, timezone, timedelta
from urllib import error
from gh_only.lowchart_shared_reference import CACHE_BRANCH, _time, MAX_AGE_SECONDS
from gh_only.lowchart_price_reference import build_url

PREFIX = "state/verified_lowchart_sku"
SKU_MAX_AGE = 6 * 3600

def _path(pid, iid):
    build_url(pid, iid)
    return f"{PREFIX}/{pid}-{iid}.json"

def _read_index(pid, iid, token):
    from gh_only.lowchart_shared_bundle import _http_json
    path = "contents/" + _path(pid, iid) + "?ref=" + CACHE_BRANCH
    try:
        obj = _http_json(path, token, max_bytes=5000)
    except error.HTTPError as exc:
        if exc.code == 404:
            return None, None
        raise
    if not isinstance(obj, dict) or obj.get("type") != "file":
        raise ValueError("SKU_CACHE_INDEX_INVALID")
    raw = base64.b64decode(obj["content"].replace("\n", ""), validate=True)
    if len(raw) > 1500:
        raise ValueError("SKU_CACHE_INDEX_TOO_LARGE")
    return json.loads(raw), obj["sha"]

def _pointer_valid(row, pid, iid, now, age):
    if (not isinstance(row, dict) or row.get("schema") != "lowchart-sku-index-v1"
            or row.get("product_id") != pid or row.get("item_id") != iid
            or type(row.get("source_id")) is not int or not 0 < row["source_id"] < 2**31):
        return False
    at = _time(row.get("observed_at_utc"))
    return bool(at and -30 <= (now-at).total_seconds() <= age)

def index_verified_manifest(manifest, token):
    """CAS update only after a complete immutable manifest was stored."""
    from gh_only.lowchart_shared_bundle import _http_json, _manifest_read, _manifest_valid
    try:
        pid, iid, sid = manifest["product_id"], manifest["item_id"], manifest["source_id"]
        observed = manifest["price_record"]["observed_at_utc"]
        at = _time(observed)
        if (not at or not isinstance(manifest.get("chart"), dict)
                or not _manifest_valid(manifest, sid, pid, iid)
                or _manifest_read(sid, token) != manifest):
            return False
        pointer = {"schema":"lowchart-sku-index-v1","product_id":pid,"item_id":iid,
                   "source_id":sid,"observed_at_utc":observed}
        for _ in range(3):
            previous, sha = _read_index(pid, iid, token)
            prev_at = _time(previous.get("observed_at_utc")) if isinstance(previous, dict) else None
            if prev_at and prev_at >= at:
                return True
            payload = {"message":"state: exact SKU Lowchart snapshot index [skip ci]",
                       "branch":CACHE_BRANCH,
                       "content":base64.b64encode(json.dumps(pointer).encode()).decode()}
            if sha:
                payload["sha"] = sha
            try:
                if _http_json("contents/"+_path(pid,iid),token,method="PUT",payload=payload,max_bytes=5000):
                    print("LOWCHART_SKU_CACHE_INDEXED "+pid+"-"+iid)
                    return True
            except error.HTTPError as exc:
                if exc.code not in (409,422):
                    raise
        return False
    except (OSError, ValueError, TypeError, KeyError, error.URLError):
        print("LOWCHART_SKU_INDEX_WRITE_UNAVAILABLE")
        return False

def recover_sku_bundle(source_id, identity, folder, *, after_403=False, token=None,
                       index_reader=None, bundle_reader=None, now=None):
    """Recover original bytes; never refresh the old observation timestamp."""
    from gh_only.lowchart_shared_bundle import recover_bundle
    token = token if token is not None else os.getenv("GH_STATE_TOKEN","")
    if not token or identity.get("status") != "EXACT_ITEM_IDENTIFIED":
        return None
    try:
        pid,iid=identity["product_id"],identity["item_id"]
        age=SKU_MAX_AGE if after_403 else MAX_AGE_SECONDS
        pointer,_=(index_reader or _read_index)(pid,iid,token)
        if not _pointer_valid(pointer,pid,iid,now or datetime.now(timezone.utc),age):
            return None
        if pointer["source_id"] == source_id:
            return None
        result=(bundle_reader or recover_bundle)(source_id,identity,folder,token=token,
            wait=False,manifest_source_id=pointer["source_id"],max_age_seconds=age,require_chart=True)
        if (not result or result.get("observed_at_utc") != pointer["observed_at_utc"]
                or result.get("observed_source_id") != pointer["source_id"]
                or not result.get("chart_path")):
            return None
        history=dict(result["history"])
        if history.get("product_id") != pid or history.get("item_id") != iid:
            return None
        history["sku_cache_observed_at_utc"]=pointer["observed_at_utc"]
        history["sku_cache_original_source_id"]=pointer["source_id"]
        history["sku_cache_after_403"]=after_403
        # Never reuse the old Telegram deal-specific percentage.
        history["reference_discount_vs_average_pct"]=None
        print("LOWCHART_SKU_CACHE_HIT "+json.dumps({"source_id":source_id,"original_source_id":pointer["source_id"],"product_id":pid,"item_id":iid,"after_403":after_403,"observed_at_utc":pointer["observed_at_utc"]}))
        return {**result,"history":history}
    except (OSError, ValueError, TypeError, KeyError, error.URLError):
        return None

def observation_notice(draft):
    history=draft.get("history") or {}
    raw=history.get("sku_cache_observed_at_utc")
    if raw is None:
        return ""
    at=_time(raw)
    if at is None:
        raise ValueError("LOWCHART_SKU_CACHE_TIMESTAMP_INVALID")
    kst=at.astimezone(timezone(timedelta(hours=9)))
    return ("※ 가격 비교 및 차트는 "+kst.strftime("%m/%d %H:%M")+
            " (한국시간) 로우차트 관측 자료입니다. 현재 판매가는 구매 페이지에서 확인해 주세요.")
