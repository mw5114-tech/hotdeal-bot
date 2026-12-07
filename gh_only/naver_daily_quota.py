"""Shared daily Naver publishing ceiling. No bypass, no retry on a quota denial.

All live writers using the common editor reserve one slot before the first
publish click. An uncertain or aborted click still consumes its slot.
The ledger is shared through GitHub Contents CAS, not per-run memory.
"""
from datetime import datetime, timedelta, timezone
import base64
import json
import os
from urllib import error, request

KST = timezone(timedelta(hours=9))
DAILY_LIMIT = 100
PATH = "state/naver_daily_publish_quota.json"
REPO = "mw5114-tech/hotdeal-bot"


class NaverDailyQuotaReached(RuntimeError):
    def __init__(self, *, attempted=False):
        self.attempted = attempted
        super().__init__("NAVER_DAILY_QUOTA_REACHED_STOP_TODAY")


def kst_day(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(KST).date().isoformat()


def daily_limit_message(value):
    text = "".join(str(value).split())
    return any(phrase in text for phrase in (
        "일발행가능개수를초과", "일일발행가능개수를초과",
        "하루에등록할수있는게시글수를초과",
        "일일게시글등록한도초과", "하루발행한도를초과",
    ))


def normalized(row, day):
    if (not isinstance(row, dict) or row.get("schema") != 1
            or not isinstance(row.get("day"), str)
            or type(row.get("used")) is not int or row["used"] < 0
            or type(row.get("blocked")) is not bool):
        raise RuntimeError("NAVER_QUOTA_LEDGER_INVALID")
    if row["day"] > day:
        raise RuntimeError("NAVER_QUOTA_CLOCK_REGRESSION")
    if row["day"] < day:
        return {"schema": 1, "day": day, "used": 0, "blocked": False}
    return dict(row)


def allowed(row, day):
    current = normalized(row, day)
    return not current["blocked"] and current["used"] < DAILY_LIMIT


def _token():
    return (os.getenv("GH_STATE_TOKEN") or os.getenv("API_RADAR_GITHUB_TOKEN")
            or os.getenv("GROWTH_LAB_GITHUB_TOKEN") or os.getenv("GH_TOKEN"))


def enabled():
    # Offline CI tests have no write token and never publish.
    return os.getenv("GITHUB_ACTIONS") == "true" and bool(_token())


def _api(method, payload=None):
    token = _token()
    if not token or os.getenv("GITHUB_REPOSITORY") != REPO:
        raise RuntimeError("NAVER_QUOTA_STATE_CREDENTIALS_MISSING")
    url = f"https://api.github.com/repos/{REPO}/contents/{PATH}"
    req = request.Request(url, method=method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "NaverDailyQuota/1.0",
                 "Cache-Control": "no-cache",
                 "Content-Type": "application/json"})
    with request.urlopen(req, timeout=15) as response:
        return json.load(response)


def _read():
    raw = _api("GET")
    return json.loads(base64.b64decode(raw["content"])), raw["sha"]


def _write(row, sha):
    data = base64.b64encode((json.dumps(row, indent=2) + "\n").encode()).decode()
    _api("PUT", {"message": "state: shared Naver daily quota",
                 "content": data, "sha": sha, "branch": "main"})


def can_publish():
    if not enabled():
        return True
    row, _ = _read()
    return allowed(row, kst_day())


def reserve():
    # No network during local offline tests; a live Actions writer must
    # supply its authorized state token rather than silently bypass the cap.
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    for _ in range(5):
        row, sha = _read()
        day = kst_day()
        current = normalized(row, day)
        if not allowed(current, day):
            raise NaverDailyQuotaReached()
        current["used"] += 1
        try:
            _write(current, sha)
            print("NAVER_DAILY_QUOTA_RESERVED day=" + day + " used=" + str(current["used"]))
            return
        except error.HTTPError as exc:
            if exc.code != 409:
                raise
    raise RuntimeError("NAVER_QUOTA_RESERVATION_CONFLICT")


def block_today():
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    for _ in range(5):
        row, sha = _read()
        day = kst_day()
        current = normalized(row, day)
        if current["blocked"]:
            return
        current["blocked"] = True
        try:
            _write(current, sha)
            print("::warning::NAVER_DAILY_QUOTA_BLOCKED day=" + day)
            return
        except error.HTTPError as exc:
            if exc.code != 409:
                raise
    raise RuntimeError("NAVER_QUOTA_BLOCK_CONFLICT")
