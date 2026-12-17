import unittest
from gh_only.lowchart_option_recovery import recover_identity, exact_title, route_ids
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
