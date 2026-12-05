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
    def test_diagnostics_fail_open(self):
        with patch("builtins.print",side_effect=OSError("broken stdout")):
            d.record_response(d.begin_request("photo",PID,IID),200,{})
