import unittest
import json
from gh_only.lowchart_option_recovery import (
    recover_identity, exact_title, route_ids, search_queries, indexed_queries,
    _index_records, _merchant_vendors, _candidate_routes,
)
P="9436907925"
V="85068699317"
I="28593998764"
T="삼양 까르보불닭소스, 2개, 200g"
class RecoveryTests(unittest.TestCase):
    def test_title_order_and_mismatch(self):
        self.assertTrue(exact_title(T,"삼양 까르보불닭소스, 200g, 2개 - 6,880원 - 로우차트 - 쿠팡 가격 변동 추적"))
        self.assertTrue(exact_title(T,"삼양 까르보불닭소스, 200g, 2개 쿠팡 가격 추이 · 6,880원 | 로우차트"))
        self.assertFalse(exact_title(T,"삼양 까르보불닭소스, 200g, 6개 쿠팡 가격 추이 · 6,880원 | 로우차트"))
        self.assertFalse(exact_title(T,"삼양 까르보불닭소스, 200g, 6개"))
        self.assertFalse(exact_title(T,"삼양 불닭소스, 200g, 2개"))
        self.assertFalse(exact_title("상품명","상품명"))
    def test_actual_vendor_seed_after_403(self):
        identity={"status":"EXACT_ITEM_ID_MISSING","product_id":P,"item_id":None,"vendor_item_id":V}
        r=recover_identity(identity,"https://link.coupang.com/a/jaS4vZ8Nhc",T,
                           lowchart=lambda *a:([],"LOWCHART_SEARCH_HTTP_403"), indexed=lambda *a:[])
        self.assertEqual(r["item_id"],I)
        self.assertEqual(r["vendor_item_id"],V)
    def test_no_unverified_vendor_or_ambiguous_item(self):
        identity={"status":"EXACT_ITEM_ID_MISSING","product_id":"123456","item_id":None,"vendor_item_id":"987654"}
        candidate={"item_id":"1234567","title":T,"vendor_item_id":None,"method":"LOWCHART_PUBLIC_SEARCH"}
        self.assertEqual(recover_identity(identity,"link",T,lowchart=lambda *a:([candidate],"OK"),indexed=lambda *a:[]),identity)
        c={**candidate,"vendor_item_id":"987654"}
        self.assertEqual(recover_identity(identity,"link",T,lowchart=lambda *a:([c,{**c,"item_id":"7654321"}],"OK"),indexed=lambda *a:[]),identity)
        self.assertEqual(recover_identity(identity,"link",T,lowchart=lambda *a:([c],"OK"),indexed=lambda *a:[])["item_id"],"1234567")
    def test_route(self):
        self.assertEqual(route_ids("https://www.lowchart.com/"+P+"-"+I),(P,I))
        self.assertIsNone(route_ids("https://evil.example/"+P+"-"+I))
        self.assertIsNone(route_ids("https://www.lowchart.com/"+P))
    def test_exact_existing_identity_never_searches(self):
        identity={"status":"EXACT_ITEM_IDENTIFIED","product_id":P,"item_id":I}
        self.assertEqual(recover_identity(identity,"link",T,lowchart=lambda *a:self.fail("must not search")),identity)


    def test_descriptive_clothing_search_requires_exact_vendor(self):
        title = "[쿠팡] 귀달이 방한모자 체크 트루퍼햇 남녀공용 (13,900원/무료)"
        name = "귀달이 방한모자 체크 트루퍼햇 남녀공용"
        identity = {"status":"EXACT_ITEM_ID_MISSING","product_id":"9812425006","item_id":None,"vendor_item_id":"123456789"}
        row = {"item_id":"1234567890","vendor_item_id":"123456789","title":name,"method":"PUBLIC_INDEXED_COUPANG_OPTION"}
        calls = []
        def search(link, title, pid):
            calls.append(title)
            return [], "OK"
        self.assertEqual(recover_identity(identity,"link",title,lowchart=search,indexed=lambda *a:[row])["item_id"],row["item_id"])
        self.assertEqual(calls,[name])
        self.assertEqual(recover_identity(identity,"link",title,lowchart=search,indexed=lambda *a:[{**row,"vendor_item_id":None}]),identity)
        no_vendor={**identity,"vendor_item_id":None}
        self.assertEqual(recover_identity(no_vendor,"link",title,lowchart=search,indexed=lambda *a:[row]),no_vendor)
        self.assertEqual(recover_identity(identity,"link",title,lowchart=search,indexed=lambda *a:[row,{**row,"item_id":"1234567891"}]),identity)
        self.assertFalse(exact_title(name,name+" 빨강"))
        self.assertTrue(exact_title("폰타나 수프 180g x 6개","폰타나 수프, 180g, 6개"))

    def test_product_id_only_queries_and_unique_exact_numeric_option(self):
        source={"status":"EXACT_ITEM_ID_MISSING","product_id":"123456","item_id":None,"vendor_item_id":None}
        link="https://www.coupang.com/vp/products/123456"
        self.assertEqual(search_queries(link,T,"123456"),[link,"123456",T])
        row={"product_id":"123456","item_id":"1234567","vendor_item_id":None,
             "title":T,"method":"LOWCHART_PUBLIC_SEARCH"}
        self.assertEqual(recover_identity(source,link,T,lowchart=lambda *a:([row],"LOWCHART_SEARCH_COMPLETE"),
                                        indexed=lambda *a:[])["item_id"],"1234567")
        self.assertEqual(recover_identity(source,link,T,lowchart=lambda *a:([row],"LOWCHART_SEARCH_PARTIAL"),
                                        indexed=lambda *a:[]),source)
        self.assertEqual(recover_identity(source,link,T,lowchart=lambda *a:([row,{**row,"item_id":"1234568"}],"OK"),
                                        indexed=lambda *a:[]),source)

    def test_cross_pid_recovery_requires_exact_original_vendor_and_name(self):
        source={"status":"EXACT_ITEM_ID_MISSING","product_id":"8674824737",
                "item_id":None,"vendor_item_id":"94725692405"}
        name="로지텍 GPW5 프로 X2 슈퍼 스트라이크 무선마우스"
        # Synthetic item ID fixture; not a production mapping.
        row={"product_id":"9358157916","item_id":"1234567890","vendor_item_id":source["vendor_item_id"],
             "title":name,"method":"PUBLIC_INDEXED_COUPANG_OPTION"}
        result=recover_identity(source,"link",name,lowchart=lambda *a:([],"LOWCHART_SEARCH_HTTP_403"),
                                indexed=lambda *a:[row])
        self.assertEqual((result["product_id"],result["item_id"]),("9358157916","1234567890"))
        for bad in ({**row,"vendor_item_id":None},{**row,"vendor_item_id":"1111111111"},
                    {**row,"title":name+" 다른 모델"},{**row,"item_id":None}):
            self.assertEqual(recover_identity(source,"link",name,lowchart=lambda *a:([],"OK"),
                                             indexed=lambda *a:[bad]),source)
        self.assertEqual(recover_identity(source,"link",name,lowchart=lambda *a:([],"OK"),
                         indexed=lambda *a:[row,{**row,"product_id":"9358157917"}]),source)
        self.assertEqual(recover_identity({**source,"vendor_item_id":None},"link",name,
                         lowchart=lambda *a:([row],"OK"),indexed=lambda *a:[])["status"],
                         "EXACT_ITEM_ID_MISSING")

    def test_partial_vendor_mapping_is_search_hint_not_proof(self):
        source={"status":"EXACT_ITEM_ID_MISSING","product_id":"8674824737","item_id":None,"vendor_item_id":V}
        hint={"product_id":P,"item_id":None,"vendor_item_id":V,"title":T,"method":"PUBLIC_INDEXED_COUPANG_OPTION"}
        calls=[]
        candidate={"product_id":P,"item_id":I,"vendor_item_id":V,"title":T,"method":"LOWCHART_PUBLIC_SEARCH"}
        def search(link,title,pid):
            calls.append((link,pid))
            return [candidate],"OK"
        result=recover_identity(source,"original-link",T,lowchart=search,indexed=lambda *a:[hint])
        self.assertEqual(result["product_id"],P)
        self.assertEqual(result["item_id"],I)
        self.assertEqual(calls,[("https://www.coupang.com/vp/products/"+P+"?vendorItemId="+V,P)])
        self.assertEqual(recover_identity(source,"link",T,lowchart=lambda *a:([dict(candidate,vendor_item_id=None)],"OK"),
                         indexed=lambda *a:[hint]),source)

    def test_vendor_only_index_discovery_and_no_identity_guard(self):
        source={"status":"EXACT_ITEM_ID_MISSING","product_id":None,"item_id":None,"vendor_item_id":V}
        result=recover_identity(source,"link",T,lowchart=lambda *a:([],"OK"),
                         indexed=lambda *a:[{"product_id":P,"item_id":I,"vendor_item_id":V,"title":T,"method":"PUBLIC_INDEXED_COUPANG_OPTION"}])
        self.assertEqual(result["product_id"],P)
        self.assertEqual(result["item_id"],I)
        empty={**source,"vendor_item_id":None}
        self.assertEqual(recover_identity(empty,"link",T,lowchart=lambda *a:self.fail("no IDs"),
                                        indexed=lambda *a:self.fail("no IDs")),empty)

    def test_index_parser_keeps_explicit_product_and_vendor_hints(self):
        def record(pid,iid,vid,title=T):
            query=(("itemId="+iid+"&") if iid else "")+"vendorItemId="+vid
            return {"title":title,"link":"https://www.coupang.com/vp/products/"+pid+"?"+query}
        raw=[record(P,I,V),record("1234567890",None,V),record("1234567891",I,"11111111"),
             record("1234567892",I,V,T+" 다른 상품")]
        html="items: "+json.dumps(raw,ensure_ascii=False)
        rows=_index_records(html,T,"8674824737",V)
        self.assertEqual({(r["product_id"],r["item_id"]) for r in rows},{(P,I),("1234567890",None)})
        self.assertEqual(_index_records(html,T,"8674824737",None),[])
        self.assertIn("쿠팡 "+V,indexed_queries(T,"8674824737",V))
        self.assertTrue(exact_title(T,"<b>삼양</b> 까르보불닭소스, 200g, 2개"))

    def test_lowchart_current_route_vendor_proof_and_candidate_priority(self):
        urls=["https://www.coupang.com/vp/products/"+P+"?itemId="+I+"&vendorItemId="+V,
              "https://www.coupang.com/vp/products/"+P+"?vendorItemId=12345678",
              "https://www.coupang.com/vp/products/12345678?itemId="+I+"&vendorItemId=12345678",
              "https://evil.example/vp/products/"+P+"?itemId="+I+"&vendorItemId=12345678"]
        self.assertEqual(_merchant_vendors(urls,P,I),{V})
        other="https://www.lowchart.com/12345678-1234567890"
        broad="https://www.lowchart.com/"+P+"-1234567890"
        exact="https://www.lowchart.com/"+P+"-"+I
        cards=[{"url":broad,"names":["다른 상품"]},{"url":other,"names":[T]},
               {"url":exact,"names":[T]}]
        self.assertEqual([u for u,_ in _candidate_routes("https://www.lowchart.com/",cards,P,T,V)],
                         [exact,other,broad])
        self.assertEqual([u for u,_ in _candidate_routes("https://www.lowchart.com/",cards,P,T)],
                         [exact,broad])
