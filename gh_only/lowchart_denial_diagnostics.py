"""Minimal public HTTP denial diagnostics; never log raw body, cookies or credentials."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import re
import time

_cooldown_until = 0.0

def cooldown_remaining():
    return max(0, int(_cooldown_until-time.monotonic()+0.999))

def diagnose_denial(exc, operation):
    global _cooldown_until
    if exc.code not in (403,429):
        return {}
    headers=exc.headers or {}
    allowed={}
    for key in ("Server","Via","CF-Ray","X-Cache","Retry-After","Content-Type","X-Request-ID"):
        val=headers.get(key)
        if isinstance(val,str) and re.fullmatch(r"[A-Za-z0-9 .,:;_=/()+-]{1,160}",val):
            allowed[key]=val
    raw=headers.get("Retry-After")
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
        body=exc.read(4096).decode("utf-8","replace").casefold()
    except (AttributeError, OSError, ValueError, TypeError):
        body=""
    marker=next((m for m in ("cloudflare","access denied","too many requests","rate limit","forbidden","captcha","request blocked","akamai") if m in body),"unknown")
    print("LOWCHART_HTTP_DENIAL "+json.dumps({"operation":operation,"http_status":exc.code,"headers":allowed,"body_category":marker,"retry_after_seconds":seconds}))
    return {"retry_after_seconds":seconds,"denial_category":marker}
