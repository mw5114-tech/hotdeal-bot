"""Observe existing public Lowchart requests; no extra network calls or raw secrets."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from collections import Counter
from hashlib import sha256
import json
import os
import re
import socket
import time

_cooldown_until = 0.0
_counts = Counter()
_last_start = None
_first_start = None
_last_status = None
_denial_streak = 0
_successes = 0
_last_success_start = None
_OPERATIONS = {"photo", "price", "chart_page", "chart_png"}
# A runner correlation key is NOT a public IP address. Never probe a third
# party, change a route, or log a raw hostname or private network address.
def _runner_key():
    try:
        raw = os.getenv("GITHUB_RUN_ID","local") + ":" + socket.gethostname()
        return sha256(raw.encode()).hexdigest()[:16]
    except Exception:
        return "unavailable"

def _safe_env(name):
    v=os.getenv(name,"")
    return v if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",v) else None

def cooldown_remaining():
    return max(0, int(_cooldown_until-time.monotonic()+0.999))

def _header(headers,key):
    try:
        val=headers.get(key)
        if val is None:
            val=headers.get(key.lower())
        return val if isinstance(val,str) else None
    except Exception:
        return None

def _safe_headers(headers):
    allowed={}
    for key in ("Server","Via","CF-Ray","CF-Cache-Status","CF-Mitigated",
                "X-Cache","Retry-After","Content-Type","X-Request-ID","Age"):
        val=_header(headers,key)
        if val and re.fullmatch(r"[A-Za-z0-9 .,:;_=/()+-]{1,160}",val):
            allowed[key]=val
    return allowed

def _body_markers(body):
    body=body[:8192].casefold() if isinstance(body,str) else ""
    # Only explicit error labels, never arbitrary digits (product IDs etc.).
    m=re.search(r"\b(?:error\s*(?:code\s*)?[:#]?\s*|cf-error-code[^>]*>\s*)(10(?:06|07|08|09|10|12|15|16|20))\b",body)
    code=m.group(1) if m else None
    markers=[m for m in ("cloudflare","access denied","too many requests",
        "rate limit","forbidden","captcha","request blocked","akamai",
        "just a moment","attention required","challenge-platform") if m in body]
    return {"cloudflare_error_code":code,"body_markers":markers,
            "body_category":markers[0] if markers else "unknown"}

def begin_request(operation, product_id=None, item_id=None):
    """Count only actual explicitly instrumented HTTP calls, not cache hits."""
    global _first_start,_last_start
    try:
        now=time.monotonic()
        if _first_start is None:
            _first_start=now
        previous=_last_start
        _last_start=now
        _counts["total"]+=1
        _counts[operation]+=1
        def sku_id(v):
            return v if isinstance(v,str) and re.fullmatch(r"\d{5,18}",v) else None
        return {"operation":operation if operation in _OPERATIONS else "other",
            "product_id":sku_id(product_id),"item_id":sku_id(item_id),
            "seq":_counts["total"],"operation_seq":_counts[operation],
            "started":now,"started_at_utc":datetime.now(timezone.utc).isoformat(),
            "elapsed_process_ms":round((now-_first_start)*1000),
            "since_previous_request_ms":round((now-previous)*1000) if previous is not None else None,
            "successes_before":_successes,
            "denial_streak_before":_denial_streak,"previous_status":_last_status,
            "since_last_success_ms":round((now-_last_success_start)*1000) if _last_success_start is not None else None}
    except Exception:
        return None

def record_response(context, status, headers=None, *, body_info=None, error_type=None):
    """Best-effort telemetry only: never influence publication or request policy."""
    global _last_status,_denial_streak,_successes,_last_success_start
    if not isinstance(context,dict):
        return
    try:
        status=status if type(status) is int and 100<=status<=599 else None
        safe=_safe_headers(headers)
        ray=safe.get("CF-Ray","")
        colo=re.search(r"-([A-Z]{3})$",ray)
        markers=body_info if isinstance(body_info,dict) else {}
        event={k:v for k,v in context.items() if k!="started"}
        event.update({"schema":"lowchart-http-v2","run_id":_safe_env("GITHUB_RUN_ID"),
            "run_attempt":_safe_env("GITHUB_RUN_ATTEMPT"),"job":_safe_env("GITHUB_JOB"),
            "runner_key":_runner_key(),"runner_os":_safe_env("RUNNER_OS"),
            "runner_arch":_safe_env("RUNNER_ARCH"),
            "http_status":status,"duration_ms":round((time.monotonic()-context["started"])*1000),
            "headers":safe,"cloudflare_colo":colo.group(1) if colo else None,
            "cloudflare_error_code":markers.get("cloudflare_error_code"),
            "body_markers":markers.get("body_markers",[]),
            "error_type":error_type if isinstance(error_type,str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}",error_type) else None})
        if status==200:
            _successes+=1
            _last_success_start=context["started"]
        _denial_streak=_denial_streak+1 if status in (403,429) else 0
        _last_status=status
        event["denial_streak_after"]=_denial_streak
        print("LOWCHART_HTTP_OBSERVATION "+json.dumps(event,separators=(",",":")),flush=True)
    except Exception:
        pass

def diagnose_denial(exc, operation, context=None):
    global _cooldown_until
    if exc.code not in (403,429):
        record_response(context,exc.code,exc.headers)
        return {}
    headers=exc.headers or {}
    allowed=_safe_headers(headers)
    raw=_header(headers,"Retry-After")
    seconds=None
    if isinstance(raw,str):
        try:
            seconds=int(raw) if raw.isdecimal() else int((parsedate_to_datetime(raw)-datetime.now(timezone.utc)).total_seconds()+1)
            if seconds>0:
                _cooldown_until=max(_cooldown_until,time.monotonic()+seconds)
            else:
                seconds=None
        except (ValueError, TypeError, OverflowError):
            seconds=None
    try:
        body=exc.read(4096).decode("utf-8","replace")
    except (AttributeError, OSError, ValueError, TypeError):
        body=""
    details=_body_markers(body)
    print("LOWCHART_HTTP_DENIAL "+json.dumps({"operation":operation,"http_status":exc.code,"headers":allowed,**details,"retry_after_seconds":seconds}))
    record_response(context,exc.code,headers,body_info=details)
    return {"retry_after_seconds":seconds,"denial_category":details["body_category"]}
