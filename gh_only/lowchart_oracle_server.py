"""Single-process HTTPS service for operator-authorized public exact-item reads."""
import base64
from contextlib import contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import signal
import ssl
import time
from urllib import error, request

from gh_only import lowchart_pacing as pacing
from gh_only.lowchart_browser_page import is_challenge_page
from gh_only.lowchart_chart_capture import _native_chart_url
from gh_only.lowchart_oracle_relay import (
    IDS, MAX_REQUEST, MAX_RESPONSE, PATH, evidence, validate_input,
)
from gh_only.lowchart_price_reference import build_url
from gh_only.lowchart_product_photo import MAX_HTML_BYTES, PAGE_HEADERS, StopRedirect
from gh_only.lowchart_shared_bundle import MAX_CHART_BYTES


class Deadline(Exception):
    pass


@contextmanager
def deadline(seconds):
    """POSIX main thread only. Bound slow headers, DNS and streaming reads."""
    def expire(*_):
        raise Deadline

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def fetch(url, mime, limit):
    pacing.wait_for_slot()
    req = request.Request(url, headers={**PAGE_HEADERS, "Accept": mime})
    opener = request.build_opener(request.ProxyHandler({}), StopRedirect())
    with deadline(8), opener.open(req, timeout=6) as response:
        if response.headers.get("CF-Mitigated") or response.headers.get("Retry-After"):
            raise error.HTTPError(url, 403, "RESTRICTED", response.headers, None)
        if (response.status != 200 or response.geturl() != url
                or response.headers.get_content_type() != mime):
            raise ValueError
        content = response.read(limit + 1)
        if not 0 < len(content) <= limit:
            raise ValueError
        return content


def collect(data):
    validate_input(data)
    pid, iid = data["product_id"], data["item_id"]
    result = {key: data[key] for key in IDS}
    result.update(http_status=200, history=None, photo_url=None, html=None,
                  chart_url=None, chart_png=None, reason="UNAVAILABLE")
    try:
        html = pacing.cached_page(pid, iid)
        if html is None:
            html = fetch(build_url(pid, iid), "text/html", MAX_HTML_BYTES).decode()
        if is_challenge_page(html) or "access denied" in html[:20000].lower():
            return dict(result, http_status=403, reason="CHALLENGE")
        photo, history = evidence(data, html)
        if history is None:
            reason = photo["status"] if not photo.get("og_image") else "NO_VERIFIED_3_WEEK_MEAN"
            return dict(result, reason=reason)
        pacing.store_page(pid, iid, html, max_entries=8)
        url = _native_chart_url(pid, iid)
        chart = fetch(url, "image/png", MAX_CHART_BYTES)
        if not chart.startswith(b"\x89PNG\r\n\x1a\n"):
            return dict(result, reason="INVALID_CHART")
        return dict(result, reason="OK", history=history, html=html,
                    photo_url=photo["og_image"], chart_url=url,
                    chart_png=base64.b64encode(chart).decode("ascii"))
    except error.HTTPError as exc:
        exc.close()
        return dict(result, http_status=exc.code, reason="HTTP_ERROR")
    except (Deadline, TimeoutError):
        return dict(result, http_status=None, reason="TIMEOUT")
    except Exception:
        return dict(result, http_status=None, reason="UPSTREAM_ERROR")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle(self):
        self.source = self.product = "-"
        self.outcome = "REJECTED"
        self.payload = None
        start = time.monotonic()
        try:
            super().handle()
        except Exception:
            self.outcome = "CONNECTION_ERROR"
        finally:
            print(f"source_id={self.source} product_id={self.product} "
                  f"status={self.outcome} ms={int((time.monotonic()-start)*1000)}", flush=True)

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        if len(body) > MAX_RESPONSE:
            status, body = 502, b'{"reason":"RESPONSE_TOO_LARGE"}'
        self.outcome = f"{status}_{data['reason']}"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def parse_request(self):
        # Bound the full header block, including duplicate headers.
        reader = self.rfile
        budget = 8192 - len(self.raw_requestline)

        class Headers:
            def readline(self, size):
                nonlocal budget
                line = reader.readline(min(size, max(1, budget + 1)))
                budget -= len(line)
                if budget < 0:
                    raise ValueError
                return line

        self.rfile = Headers()
        try:
            return super().parse_request()
        finally:
            self.rfile = reader

    def handle_one_request(self):
        with deadline(4):
            super().handle_one_request()
        if self.payload is not None:
            result = collect(self.payload)
            with deadline(5):
                self.reply(200, result)

    def do_POST(self):
        auth = self.headers.get_all("Authorization") or []
        if len(auth) != 1 or not hmac.compare_digest(
                auth[0].encode(), b"Bearer " + self.server.secret):
            return self.reply(401, {"reason": "UNAUTHORIZED"})
        if self.path != PATH:
            return self.reply(404, {"reason": "NOT_FOUND"})
        sizes = self.headers.get_all("Content-Length") or []
        if (len(sizes) != 1 or not re.fullmatch("[0-9]{1,8}", sizes[0])
                or self.headers.get("Transfer-Encoding")
                or self.headers.get_content_type() != "application/json"):
            return self.reply(400, {"reason": "INVALID_REQUEST"})
        size = int(sizes[0])
        if size > MAX_REQUEST:
            return self.reply(413, {"reason": "TOO_LARGE"})
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            data = json.loads(raw.decode())
            validate_input(data)
        except (ValueError, RecursionError):
            return self.reply(400, {"reason": "INVALID_REQUEST"})
        self.source, self.product = data["source_id"], data["product_id"]
        self.payload = data


class RelayServer(HTTPServer):
    request_queue_size = 1

    def handle_error(self, request, client_address):
        print("source_id=- product_id=- status=CONNECTION_ERROR ms=0", flush=True)

    def get_request(self):
        connection, address = super().get_request()
        try:
            with deadline(4):
                connection.settimeout(4)
                return self.context.wrap_socket(connection, server_side=True), address
        except Exception:
            connection.close()
            raise OSError from None


def main():
    secret = os.environ["ORACLE_LOWCHART_RELAY_SECRET"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret)
            or os.getenv("LOWCHART_OPERATOR_AUTHORIZED") != "true"):
        raise SystemExit("Missing authorization or invalid configuration")
    os.environ["JIRUM_LOWCHART_MIN_GAP_SECONDS"] = "1.2"
    os.environ["JIRUM_LOWCHART_GAP_JITTER_SECONDS"] = "0.8"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(os.environ["LOWCHART_TLS_CERT"], os.environ["LOWCHART_TLS_KEY"])
    with RelayServer(("0.0.0.0", 8443), Handler) as server:
        server.secret = secret.encode()
        server.context = context
        server.serve_forever()


if __name__ == "__main__":
    main()
