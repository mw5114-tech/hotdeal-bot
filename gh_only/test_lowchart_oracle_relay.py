"""Offline tests using production enrichment and the existing deal fixtures."""
from contextlib import nullcontext
from io import BytesIO
import json
import secrets
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import pytest

from gh_only import lowchart_oracle_relay as relay, lowchart_oracle_server as server
from gh_only.default_deal_automation import enrich_deal, get_title_tokens
from gh_only.lowchart_product_photo import download_exact_photo
from gh_only.naver_muse_handoff import LowchartHandoff
from gh_only.test_default_deal_automation import DEAL, IDENTITY
from gh_only.test_lowchart_product_photo import MockResponse
from gh_only.test_lowchart_shared_bundle import CDN, TITLE, chart_bytes, photo_bytes

HTML = f"""<title>{TITLE} - 31,340원 - 로우차트</title>
<body>productId=9217210892 itemId=27232840915
<img src="{CDN}" alt="{TITLE}">
{TITLE}의 쿠팡 현재가는 31,340원이며, 로우차트가 관측한 역대 최저가는
20,820원, 최고가는 48,590원입니다. 최근 3주 평균 34,575원보다 9% 저렴합니다.
</body>"""
DATA = {
    "product_id": IDENTITY["product_id"], "item_id": IDENTITY["item_id"],
    "vendor_item_id": IDENTITY["vendor_item_id"], "telegram_title": TITLE,
    "expected_tokens": list(get_title_tokens(TITLE)), "deal_price": DEAL["sale_price_krw"],
    "source_id": DEAL["source_message_id"],
}
NETWORK = {"status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR", "error_type": "TimeoutError"}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for key in ("JIRUM_LOWCHART_BUNDLE_ENABLED", "JIRUM_LOWCHART_CACHE_FIRST_ENABLED",
                "JIRUM_LOWCHART_CHART_IMAGE_ENABLED", "JIRUM_LOWCHART_ORACLE_RELAY_ENABLED",
                "NAVER_LOWCHART_MUSE_HANDOFF_ENABLED"):
        monkeypatch.setenv(key, "true")
    monkeypatch.setenv('COUPANG_PARTNER_LPTAG', 'test')
    monkeypatch.setattr(relay, "_attempted", set())
    monkeypatch.setattr(server.pacing, "_page_cache", {})
    monkeypatch.setattr(server, "deadline", lambda _: nullcontext())
    monkeypatch.setattr("gh_only.lowchart_shared_bundle.recover_bundle", Mock(return_value=None))
    monkeypatch.setattr("gh_only.lowchart_shared_bundle.publish_bundle", Mock(return_value=True))
    monkeypatch.setattr("gh_only.lowchart_shared_bundle.prepare_native_chart", Mock(return_value=None))
    monkeypatch.setattr("gh_only.default_deal_automation.lookup_exact_item_photo", Mock(return_value=NETWORK))
    monkeypatch.setattr(relay, "_bounded_exchange", Mock(side_effect=AssertionError))
    monkeypatch.setattr(server, "fetch", Mock(side_effect=[HTML.encode(), chart_bytes()]))


def enrich(folder, photo=None):
    def download(*args):
        return download_exact_photo(*args, opener=lambda req, timeout: photo or
                                    MockResponse(CDN, photo_bytes(), "image/jpeg"))
    return enrich_deal(DEAL, folder, resolver=lambda _: IDENTITY, photo_downloader=download)


def test_same_deal_direct_and_relay(tmp_path, monkeypatch):
    from gh_only import default_deal_automation as automation, lowchart_shared_bundle as bundle
    expected = server.collect(DATA)
    assert expected["reason"] == "OK"
    assert server.fetch.call_count == 2
    photo, png = relay.decode(DATA, expected)
    assert expected["history"]["observed_average_krw"] == 34575
    assert photo["og_image"] == CDN
    direct_chart = tmp_path / "direct.png"
    direct_chart.write_bytes(png)
    bundle.prepare_native_chart.return_value = direct_chart
    automation.lookup_exact_item_photo.return_value = photo
    direct = enrich(tmp_path)
    relay._bounded_exchange.assert_not_called()
    automation.lookup_exact_item_photo.return_value = NETWORK
    relay._bounded_exchange.side_effect = None
    relay._bounded_exchange.return_value = json.dumps(expected).encode()
    actual = enrich(tmp_path)
    relay._bounded_exchange.assert_called_once()
    assert actual == direct
    assert bundle.publish_bundle.call_count == 2
    assert bundle.publish_bundle.call_args.args[-1].read_bytes() == png
    with pytest.raises(LowchartHandoff):
        enrich(tmp_path)
    relay._bounded_exchange.assert_called_once()


@pytest.mark.parametrize("code", [401, 403, 429, 451])
def test_restrictions_go_directly_to_muse(tmp_path, code):
    from gh_only import default_deal_automation as automation
    automation.lookup_exact_item_photo.return_value = {**NETWORK, "http_status": code}
    with pytest.raises(LowchartHandoff, match=f"LOWCHART_HTTP_{code}"):
        enrich(tmp_path)
    relay._bounded_exchange.assert_not_called()


def test_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("JIRUM_LOWCHART_ORACLE_RELAY_ENABLED", "false")
    with pytest.raises(LowchartHandoff):
        enrich(tmp_path)
    relay._bounded_exchange.assert_not_called()


@pytest.mark.parametrize("failure", [401, 403, "timeout", "connection", "json"])
def test_failure_and_redaction(tmp_path, capsys, failure):
    secret = secrets.token_urlsafe(32)
    errors = {401: HTTPError("", 401, secret, {}, None), 403: HTTPError("", 403, secret, {}, None),
              "timeout": TimeoutError(secret), "connection": URLError(secret)}
    relay._bounded_exchange.side_effect = errors.get(failure)
    relay._bounded_exchange.return_value = b"{"
    with pytest.raises(LowchartHandoff) as exc:
        enrich(tmp_path)
    assert secret not in str(exc.value) + str(capsys.readouterr())


@pytest.mark.parametrize("key,value", [
    ("product_id", "12345"), ("item_id", "12345"), ("source_id", True),
    ("photo_url", "https://invalid.example/a.jpg"), ("chart_url", CDN),
    ("chart_png", "!!!!"), ("chart_png", "AAAA"), ("http_status", 403),
    ("history", {}), ("html", HTML.replace("3주", "4주")),
])
def test_reject_invalid_response(tmp_path, key, value):
    reply = server.collect(DATA)
    reply[key] = value
    relay._bounded_exchange.side_effect = None
    relay._bounded_exchange.return_value = json.dumps(reply).encode()
    with pytest.raises(LowchartHandoff):
        enrich(tmp_path)


@pytest.mark.parametrize("photo", [
    MockResponse(CDN, b"abc", "image/jpeg"),
    MockResponse(CDN, b"\xff\xd8\xff" + b"a"*2000, "image/jpeg"),
    MockResponse("https://invalid.example/a.jpg", photo_bytes(), "image/jpeg"),
])
def test_invalid_photo(tmp_path, photo):
    relay._bounded_exchange.side_effect = None
    relay._bounded_exchange.return_value = json.dumps(server.collect(DATA)).encode()
    with pytest.raises(LowchartHandoff, match="LOWCHART_PHOTO_UNAVAILABLE"):
        enrich(tmp_path, photo)


@pytest.mark.parametrize("html,reason", [
    ("<p>등록되지 않은 상품입니다</p>", "LOWCHART_CONFIRMED_UNLISTED_200"),
    ("<title>Just a moment</title>", "CHALLENGE"),
    (HTML.replace("3주", "4주"), "NO_VERIFIED_3_WEEK_MEAN"),
])
def test_no_chart_after_unavailable_page(html, reason):
    server.fetch.side_effect = [html.encode()]
    reply = server.collect(DATA)
    assert reply["reason"] == reason and reply["history"] is None
    server.fetch.assert_called_once()


def test_upstream_denial():
    server.fetch.side_effect = HTTPError("", 403, "", {}, None)
    reply = server.collect(DATA)
    assert reply["http_status"] == 403 and reply["history"] is None
    server.fetch.assert_called_once()


@pytest.mark.parametrize("kind,status", [
    ("missing", 401), ("wrong", 401), ("bad_id", 400), ("url", 400), ("large", 413),
    ("valid", 200),
])
def test_http_handler(kind, status, capsys):
    secret = secrets.token_urlsafe(32)
    body = json.dumps({**DATA, **({"product_id": "abc"} if kind == "bad_id" else {}),
                       **({"url": CDN} if kind == "url" else {})}).encode()
    if kind == "large":
        body += b" " * 8192
    auth = "" if kind == "missing" else f"Authorization: Bearer {secret}\r\n"
    if kind == "wrong":
        auth = auth.replace(secret, secret + "x")
    line = (f"POST {relay.PATH} HTTP/1.0\r\n{auth}Content-Length: {len(body)}\r\n"
            "Content-Type: application/json\r\n\r\n")
    stream = BytesIO()
    socket = Mock()
    socket.makefile.return_value = BytesIO(line.encode() + body)
    socket.sendall.side_effect = stream.write
    server.Handler(socket, ("127.0.0.1", 1), SimpleNamespace(secret=secret.encode()))
    assert stream.getvalue().startswith(f"HTTP/1.0 {status}".encode())
    if kind == "valid":
        assert server.fetch.call_count == 2
        assert json.loads(stream.getvalue().split(b"\r\n\r\n", 1)[1])["reason"] == "OK"
    assert secret not in capsys.readouterr().out
    if status != 200:
        server.fetch.assert_not_called()


def test_failed_relay_records_one_muse_receipt(tmp_path):
    from gh_only import test_naver_blog_jirum as queue
    fixture = queue.MuseHandoffTests()
    state = queue.state()
    queue.ingest(state, [fixture.source()])
    store = queue.ConflictStore(initial=state, conflicts=1)
    relay._bounded_exchange.side_effect = TimeoutError()
    with patch("gh_only.naver_blog_jirum.DRAFT_DIR", tmp_path), \
         patch("gh_only.default_deal_automation.resolve_source", return_value=fixture.identity), \
         patch("gh_only.coupang_partners_api.create_product_deeplink", return_value=fixture.official()), \
         patch("gh_only.naver_blog_deal_publisher.submit_one") as submit, \
         patch("gh_only.naver_daily_quota.can_publish", return_value=True):
        assert queue.publish_batch(store, max_posts=1) == 0
        assert queue.publish_batch(store, max_posts=1) == 0
    relay._bounded_exchange.assert_called_once()
    submit.assert_not_called()
    receipt = store.current["skipped"]["95496"]["muse_handoff"]
    assert receipt["status"] == "MUSE_DRAFT_READY_NO_POST"
    assert not receipt["publish_attempted"] and not receipt["automatic_retry"]
    assert json.loads((tmp_path / "95496/muse_handoff.json").read_text(encoding="utf8")) == receipt
    assert "95496" not in store.current["published"]
