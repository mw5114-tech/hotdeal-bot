"""Observe existing public Lowchart requests; no extra network calls or raw secrets."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from collections import Counter
from hashlib import sha256
from html.parser import HTMLParser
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

# Bound the already received error body. Never persist its HTML, cookies,
# scripts, challenge tokens, arbitrary text or unrecognized titles.
DENIAL_BODY_LIMIT = 32_768

class _DenialHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.text_parts = []
        self.in_title = False
        self.skip = []
        self.checkbox_markup = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.skip.append(tag)
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        if tag == "input" and any(
            k == "type" and isinstance(v, str) and v.casefold() == "checkbox"
            for k, v in attrs
        ):
            self.checkbox_markup = True

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if not self.skip:
            (self.title_parts if self.in_title else self.text_parts).append(data)

def _body_markers(body, headers=None):
    body = body[:DENIAL_BODY_LIMIT] if isinstance(body, str) else ""
    lower = body.casefold()
    # Only explicit error labels, never arbitrary digits (product IDs etc.).
    m = re.search(r"\b(?:error\s*(?:code\s*)?[:#]?\s*|cf-error-code[^>]*>\s*)(10(?:06|07|08|09|10|12|15|16|20))\b", lower)
    code = m.group(1) if m else None
    markers = [m for m in ("cloudflare", "access denied", "too many requests",
        "rate limit", "forbidden", "captcha", "request blocked", "akamai",
        "just a moment", "attention required", "challenge-platform") if m in lower]

    parsed = _DenialHTML()
    try:
        parsed.feed(body)
        parsed.close()
    except Exception:
        pass
    title = " ".join(" ".join(parsed.title_parts).casefold().split())
    visible = " ".join(" ".join(parsed.text_parts).casefold().split())
    if "attention required" in title:
        title_kind = "ATTENTION_REQUIRED"
    elif "just a moment" in title:
        title_kind = "JUST_A_MOMENT"
    elif any(x in title for x in ("access denied", "forbidden", "error 1020", "blocked")):
        title_kind = "ACCESS_DENIED"
    else:
        title_kind = "OTHER" if title else "ABSENT"

    challenge_header = (_header(headers, "CF-Mitigated") or "").strip().casefold() == "challenge"
    cf_context = (challenge_header or "cloudflare" in markers
                  or "cloudflare" in (_header(headers, "Server") or "").casefold())
    human_prompt = any(x in visible for x in (
        "verify you are human", "verify that you are human", "confirm you are human",
        "check the box to verify", "check the box below", "complete the security check"))
    browser_check = any(x in visible for x in (
        "checking your browser", "performing security verification",
        "enable javascript and cookies to continue", "verifying your browser"))
    block_text = any(x in visible for x in (
        "access denied", "sorry, you have been blocked", "you are unable to access",
        "request blocked", "access to this page has been denied"))
    explicit_block = code == "1020" and cf_context
    checkbox_hint = bool(cf_context and parsed.checkbox_markup)
    interactive_hint = bool(cf_context and (human_prompt or checkbox_hint))
    browser_hint = bool(cf_context and browser_check)
    if challenge_header and (explicit_block or block_text):
        kind = "CONFLICTING_SIGNALS"
    elif explicit_block:
        kind = "DIRECT_BLOCK_SIGNAL"
    elif challenge_header:
        kind = ("CHALLENGE_INTERACTIVE_HINT" if interactive_hint else
                "CHALLENGE_BROWSER_CHECK_HINT" if browser_hint else "CHALLENGE_TYPE_UNKNOWN")
    elif interactive_hint and block_text:
        kind = "CONFLICTING_SIGNALS"
    elif interactive_hint:
        kind = "INTERACTIVE_CHALLENGE_HINT"
    elif browser_hint and not block_text:
        kind = "BROWSER_CHECK_HINT"
    elif cf_context and (block_text or title_kind == "ACCESS_DENIED"):
        kind = "ACCESS_DENIED_HINT"
    elif cf_context and ("captcha" in markers or "challenge-platform" in markers
                         or title_kind in ("ATTENTION_REQUIRED", "JUST_A_MOMENT")):
        kind = "CHALLENGE_OR_BLOCK_AMBIGUOUS"
    else:
        kind = "UNCLASSIFIED_DENIAL"

    # Static HTML cannot prove that a checkbox is actually rendered or
    # whether a managed challenge will become interactive in a browser.
    return {"cloudflare_error_code": code, "body_markers": markers,
            "body_category": markers[0] if markers else "unknown",
            "denial_kind": kind, "denial_title_category": title_kind,
            "cf_challenge_header": challenge_header,
            "checkbox_markup_hint": checkbox_hint, "human_prompt_hint": bool(cf_context and human_prompt),
            "browser_check_hint": browser_hint, "access_denied_text_hint": bool(cf_context and block_text)}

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
        # Add only fixed categories/booleans; never copy raw HTML or arbitrary title text.
        for key in ("denial_kind", "denial_title_category", "cf_challenge_header",
                    "checkbox_markup_hint", "human_prompt_hint", "browser_check_hint",
                    "access_denied_text_hint", "denial_body_truncated"):
            if key in markers:
                event[key] = markers[key]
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
        raw_body = exc.read(DENIAL_BODY_LIMIT + 1)
        truncated = len(raw_body) > DENIAL_BODY_LIMIT
        body = raw_body[:DENIAL_BODY_LIMIT].decode("utf-8", "replace")
    except (AttributeError, OSError, ValueError, TypeError):
        body = ""
        truncated = False
    details = _body_markers(body, headers)
    details["denial_body_truncated"] = truncated
    print("LOWCHART_HTTP_DENIAL "+json.dumps({"operation":operation,"http_status":exc.code,"headers":allowed,**details,"retry_after_seconds":seconds}))
    record_response(context,exc.code,headers,body_info=details)
    return {"retry_after_seconds":seconds,"denial_category":details["body_category"]}
