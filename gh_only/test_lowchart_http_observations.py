import io,json,unittest
from collections import Counter
from unittest.mock import patch
from urllib.error import HTTPError
from gh_only import lowchart_denial_diagnostics as d
from gh_only.lowchart_product_photo import lookup_exact_item_photo
from gh_only.test_lowchart_product_photo import MockResponse, ITEM, NAME, BASE_HTML, PID, IID
from gh_only.lowchart_price_reference import build_url,fetch_one

class HTTPObservationTests(unittest.TestCase):
    def setUp(self):
        self.state=patch.multiple(d,_counts=Counter(),_last_start=None,_first_start=None,
            _last_status=None,_denial_streak=0,_successes=0,_last_success_start=None,
            _cooldown_until=0)
        self.state.start()
        self.addCleanup(self.state.stop)
    def events(self, log):
        return [json.loads(c.args[0].split(" ",1)[1]) for c in log.call_args_list
                if c.args and isinstance(c.args[0],str) and c.args[0].startswith("LOWCHART_HTTP_OBSERVATION ")]
    def test_real_200_then_403_same_process_no_extra_request(self):
        calls=[]
        def opener(req,timeout):
            calls.append(req.full_url)
            if len(calls)==1:
                response=MockResponse(req.full_url,BASE_HTML.encode())
                response.headers={"server":"cloudflare","cf-ray":"1234-IAD","set-cookie":"SECRET"}
                return response
            raise HTTPError(req.full_url,403,"Forbidden",{"Server":"cloudflare","CF-Ray":"abcd-IAD",
                "CF-Mitigated":"challenge","Set-Cookie":"SECRET"},
                io.BytesIO(b"<title>Error 1020</title>Cloudflare Access Denied SECRET"))
        with patch.dict("os.environ",{"JIRUM_LOWCHART_403_RETRY_ENABLED":"false"}),patch("builtins.print") as log:
            first=lookup_exact_item_photo(ITEM,NAME,opener=opener)
            second=lookup_exact_item_photo(ITEM,NAME,opener=opener)
        self.assertEqual(first["http_status"],200)
        self.assertEqual(second["http_status"],403)
        self.assertEqual(len(calls),2)
        rows=self.events(log)
        self.assertEqual([x["http_status"] for x in rows],[200,403])
        self.assertEqual([x["seq"] for x in rows],[1,2])
        self.assertEqual(rows[1]["successes_before"],1)
        self.assertEqual(rows[1]["previous_status"],200)
        self.assertEqual(rows[1]["cloudflare_colo"],"IAD")
        self.assertEqual(rows[1]["cloudflare_error_code"],"1020")
        self.assertEqual(rows[1]["headers"]["CF-Mitigated"],"challenge")
        self.assertEqual(rows[0]["runner_key"],rows[1]["runner_key"])
        self.assertNotIn("SECRET",str(log.call_args_list))
    def test_price_404_and_network_failure(self):
        calls=[]
        def opener(req,timeout):
            calls.append(req.full_url)
            if len(calls)==1:
                raise HTTPError(req.full_url,404,"missing",{"Server":"test"},io.BytesIO(b""))
            raise TimeoutError("sensitive value")
        with patch("builtins.print") as log:
            self.assertEqual(fetch_one(PID,IID,(),1000,opener=opener)["http_status"],404)
            self.assertEqual(fetch_one(PID,IID,(),1000,opener=opener)["reason"],"NETWORK_ERROR")
        rows=self.events(log)
        self.assertEqual([x["http_status"] for x in rows],[404,None])
        self.assertEqual(rows[1]["error_type"],"TimeoutError")
        self.assertNotIn("sensitive value",str(log.call_args_list))
    def test_no_unlabelled_cf_code_or_raw_body(self):
        self.assertIsNone(d._body_markers("product 1020")["cloudflare_error_code"])
        self.assertEqual(d._body_markers("Error code: 1015")["cloudflare_error_code"],"1015")
    def test_denial_classification_uses_official_header_and_static_hints(self):
        headers = {"Server": "cloudflare", "CF-Mitigated": "challenge"}
        unknown = d._body_markers("<title>Just a moment...</title><script>secret_checkbox_token</script>", headers)
        self.assertEqual(unknown["denial_kind"], "CHALLENGE_TYPE_UNKNOWN")
        self.assertTrue(unknown["cf_challenge_header"])
        self.assertFalse(unknown["checkbox_markup_hint"])
        interactive = d._body_markers(
            '<title>Just a moment...</title><p>Verify you are human</p><input type="checkbox">',
            headers)
        self.assertEqual(interactive["denial_kind"], "CHALLENGE_INTERACTIVE_HINT")
        self.assertTrue(interactive["human_prompt_hint"])
        self.assertTrue(interactive["checkbox_markup_hint"])
        browser = d._body_markers(
            "<title>Just a moment...</title><p>Performing security verification</p>", headers)
        self.assertEqual(browser["denial_kind"], "CHALLENGE_BROWSER_CHECK_HINT")
        self.assertTrue(browser["browser_check_hint"])

    def test_direct_block_ambiguous_and_conflict(self):
        direct = d._body_markers("<title>Error 1020</title>Cloudflare Access Denied")
        self.assertEqual(direct["denial_kind"], "DIRECT_BLOCK_SIGNAL")
        legacy = d._body_markers("<title>Attention Required! | Cloudflare</title><script>captcha</script>")
        self.assertEqual(legacy["denial_kind"], "CHALLENGE_OR_BLOCK_AMBIGUOUS")
        self.assertEqual(legacy["denial_title_category"], "ATTENTION_REQUIRED")
        self.assertFalse(legacy["human_prompt_hint"])
        denied = d._body_markers("<title>Forbidden</title>Cloudflare Access Denied")
        self.assertEqual(denied["denial_kind"], "ACCESS_DENIED_HINT")
        self.assertEqual(d._body_markers(
            "Cloudflare Error 1020", {"cf-mitigated": "challenge"})["denial_kind"],
            "CONFLICTING_SIGNALS")

    def test_denial_body_is_bounded_and_all_output_is_sanitized(self):
        # A live provider call is NOT needed: exercise the same HTTPError
        # handler using a mock response with markers beyond the old 4KiB limit.
        secret = "SECRET_CHALLENGE_TOKEN_12345"
        body = ('<title>' + secret + '</title><!--' + 'x' * 5000
                + '--><p>Verify you are human</p><input type="checkbox" value="' + secret
                + '"><script>' + secret + '</script>' + 'x' * d.DENIAL_BODY_LIMIT).encode()
        class BoundedStream(io.BytesIO):
            def read(self, size=-1):
                self.read_size = size
                return super().read(size)
        stream = BoundedStream(body)
        exc = HTTPError("https://www.lowchart.com/12345-67890", 403, "Forbidden",
                        {"server": "cloudflare", "cf-mitigated": "challenge", "Set-Cookie": secret},
                        stream)
        with patch("builtins.print") as log:
            result = d.diagnose_denial(exc, "photo", d.begin_request("photo", PID, IID))
        self.assertEqual(stream.read_size, d.DENIAL_BODY_LIMIT + 1)
        event = self.events(log)[0]
        self.assertEqual(event["denial_kind"], "CHALLENGE_INTERACTIVE_HINT")
        self.assertTrue(event["denial_body_truncated"])
        self.assertEqual(event["denial_title_category"], "OTHER")
        self.assertNotIn(secret, str(log.call_args_list))
        self.assertNotIn("Set-Cookie", str(log.call_args_list))
        self.assertEqual(result, {"retry_after_seconds": None, "denial_category": "unknown"})

    def test_unrelated_checkbox_does_not_prove_challenge(self):
        out = d._body_markers('<title>Product form</title><input type="checkbox">')
        self.assertEqual(out["denial_kind"], "UNCLASSIFIED_DENIAL")
        self.assertFalse(out["checkbox_markup_hint"])
        out = d._body_markers(
            '<title>Just a moment</title><script>verify you are human; "<input type=checkbox>"</script>',
            {"CF-Mitigated": "challenge"})
        self.assertEqual(out["denial_kind"], "CHALLENGE_TYPE_UNKNOWN")
        self.assertFalse(out["human_prompt_hint"])
        self.assertFalse(out["checkbox_markup_hint"])
    def test_diagnostics_fail_open(self):
        with patch("builtins.print",side_effect=OSError("broken stdout")):
            d.record_response(d.begin_request("photo",PID,IID),200,{})
