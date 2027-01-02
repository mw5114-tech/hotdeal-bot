"""Opt-in exact-item relay. Only transport failures qualify for a lookup."""
import base64
import json
import os
import re
from pathlib import Path
import ssl
import subprocess
import sys
from urllib import request
from urllib.parse import urlsplit

from gh_only.default_deal_format import validated_history
from gh_only.lowchart_browser_page import is_challenge_page
from gh_only.lowchart_chart_capture import _inspect_native_png, _native_chart_url
from gh_only.lowchart_price_reference import build_url, parse_reference
from gh_only.lowchart_product_photo import (
    MAX_HTML_BYTES, _photo_result_from_html, is_coupang_cdn_url,
)
from gh_only.lowchart_shared_bundle import MAX_CHART_BYTES
from gh_only.stop_redirect import StopRedirect

PATH = "/lowchart/lookup"
MAX_REQUEST = 8192
MAX_RESPONSE = 8_388_608
IDS = ("product_id", "item_id", "vendor_item_id", "source_id")
_attempted = set()


def validate_input(data):
    if type(data) is not dict or set(data) != {
        *IDS, "telegram_title", "expected_tokens", "deal_price"
    }:
        raise ValueError
    for key in IDS[:3]:
        value = data[key]
        if key == "vendor_item_id" and value is None:
            continue
        if type(value) is not str or not re.fullmatch("[0-9]{5,18}", value):
            raise ValueError
    if type(data["source_id"]) is not int or not 0 < data["source_id"] < 10**18:
        raise ValueError
    if type(data["deal_price"]) is not int or not 0 < data["deal_price"] <= 100_000_000:
        raise ValueError
    title, tokens = data["telegram_title"], data["expected_tokens"]
    if type(title) is not str or not title.strip() or len(title) > 512:
        raise ValueError
    if type(tokens) is not list or len(tokens) > 8 or any(
        type(t) is not str or not 0 < len(t) <= 128 for t in tokens
    ):
        raise ValueError


def evidence(data, html):
    """Both ends independently apply the original exact-item parsers."""
    pid, iid = data["product_id"], data["item_id"]
    url = build_url(pid, iid)
    identity = {"status": "EXACT_ITEM_IDENTIFIED", "product_id": pid, "item_id": iid}
    photo = _photo_result_from_html(html, identity, data["telegram_title"], url)
    if photo.get("status") != "LOWCHART_EXACT_ITEM_IMAGE":
        return photo, None
    history = parse_reference(html, url, pid, iid, tuple(data["expected_tokens"]),
                              data["deal_price"])
    if (history["history_window"] != "recent_3_weeks"
            or validated_history(history, pid, iid, photo["og_title"]) is None):
        return photo, None
    return photo, {"http_status": 200, **history}


def decode(data, result):
    if type(result) is not dict or set(result) != {
        *IDS, "http_status", "reason", "history", "photo_url", "html", "chart_url", "chart_png"
    }:
        raise ValueError
    if any(type(result[k]) is not type(data[k]) or result[k] != data[k] for k in IDS):
        raise ValueError
    if (type(result["http_status"]) is not int or result["http_status"] != 200
            or result["reason"] != "OK"):
        raise ValueError
    html = result["html"]
    if (type(html) is not str or len(html.encode()) > MAX_HTML_BYTES
            or is_challenge_page(html) or "access denied" in html[:20000].lower()):
        raise ValueError
    photo, history = evidence(data, html)
    if (history is None or type(result["history"]) is not dict
            or json.dumps(history, sort_keys=True) != json.dumps(result["history"], sort_keys=True)
            or not is_coupang_cdn_url(result["photo_url"])
            or result["photo_url"] != photo["og_image"]):
        raise ValueError
    if result["chart_url"] != _native_chart_url(data["product_id"], data["item_id"]):
        raise ValueError
    encoded = result["chart_png"]
    if type(encoded) is not str or len(encoded) > 4 * ((MAX_CHART_BYTES + 2) // 3):
        raise ValueError
    png = base64.b64decode(encoded, validate=True)
    if not _inspect_native_png(png):
        raise ValueError
    return photo, png


def relay_opener():
    certificate = Path(__file__).with_name("lowchart_relay_cert.crt")
    context = ssl.create_default_context(cafile=str(certificate) if certificate.is_file() else None)
    context.hostname_checks_common_name = False
    return request.build_opener(request.ProxyHandler({}), StopRedirect(),
                                request.HTTPSHandler(context=context))


def _exchange(body):
    endpoint = os.environ["ORACLE_LOWCHART_RELAY_URL"]
    secret = os.environ["ORACLE_LOWCHART_RELAY_SECRET"]
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.path != PATH or url.query or url.fragment
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret)):
        raise ValueError
    req = request.Request(endpoint, body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + secret,
    })
    opener = relay_opener()
    with opener.open(req, timeout=25) as response:
        if response.status != 200 or response.geturl() != endpoint:
            raise ValueError
        if response.headers.get_content_type() != "application/json":
            raise ValueError
        size = int(response.headers["Content-Length"])
        if not 0 < size <= MAX_RESPONSE:
            raise ValueError
        raw = response.read(size)
        if len(raw) != size:
            raise ValueError
        return raw


def _bounded_exchange(body):
    # A socket timeout alone cannot bound DNS or a slow stream of bytes.
    # The worker receives no publisher credentials and emits only bounded JSON.
    allowed = ("SYSTEMROOT", "PYTHONPATH", "ORACLE_LOWCHART_RELAY_URL",
               "ORACLE_LOWCHART_RELAY_SECRET")
    worker = subprocess.run(
        [sys.executable, "-m", "gh_only.lowchart_oracle_relay"],
        env={key: os.environ[key] for key in allowed if key in os.environ},
        input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=30, check=True,
    )
    return worker.stdout


def lookup(direct, identity, title, tokens, sale, source_id):
    if os.getenv("JIRUM_LOWCHART_ORACLE_RELAY_ENABLED") != "true":
        return None
    if (direct.get("status") != "LOWCHART_IMAGE_PAGE_REQUEST_ERROR"
            or direct.get("http_status") is not None or direct.get("retry_after_seconds")
            or direct.get("provider_cooldown")
            or direct.get("transport_error", direct.get("error_type")) not in {
                "TimeoutError", "ConnectionResetError", "ConnectionRefusedError",
                "RemoteDisconnected", "gaierror",
            }):
        return None
    data = {key: identity.get(key) for key in IDS[:3]}
    data.update(source_id=source_id, telegram_title=title,
                expected_tokens=list(tokens), deal_price=sale)
    try:
        validate_input(data)
        key = (data["product_id"], data["item_id"])
        if key in _attempted:
            return None
        _attempted.add(key)
        body = json.dumps(data, ensure_ascii=False).encode()
        if len(body) > MAX_REQUEST:
            raise ValueError
        raw = _bounded_exchange(body)
        if len(raw) > MAX_RESPONSE:
            raise ValueError
        result = decode(data, json.loads(raw))
    except Exception:
        print("LOWCHART_ORACLE_RELAY_FAILED source_id=" + str(source_id))
        return None
    print("LOWCHART_ORACLE_RELAY_VERIFIED source_id=" + str(source_id))
    return result


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(_exchange(sys.stdin.buffer.read(MAX_REQUEST + 1)))
    except Exception:
        sys.exit(1)

