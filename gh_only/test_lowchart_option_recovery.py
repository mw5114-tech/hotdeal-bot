import unittest
from gh_only.lowchart_option_recovery import recover_identity, exact_title, route_ids
P="9436907925"
V="85068699317"
I="28593998764"
T="삼양 까르보불닭소스, 2개, 200g"
class RecoveryTests(unittest.TestCase):
    def test_title_order_and_mismatch(self):
        self.assertTrue(exact_title(T,"삼양 까르보불닭소스, 200g, 2개 - 6,880원 - 로우차트 - 쿠팡 가격 변동 추적"))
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
