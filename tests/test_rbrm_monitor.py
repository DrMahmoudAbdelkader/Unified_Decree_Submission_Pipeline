import unittest, rbrm_core as C, rbrm_monitor as M
N = ["الالتزام بااسعار الللائحة المالية للموسسة العلاجية 2017"]
K = C.catalog([{"code": "1", "name": "CBC", "price_2017": 50}])
B = {"lines_count": 1, "reduction": 100}
def D(name, price): return lambda: {"items": [{"Item_Name": name, "Quantity": "1", "Price": price}]}
class T(unittest.TestCase):
    def test_judge(self):
        self.assertEqual(M.judge(B, "R01", N, D("CBC", 150), K), "OUTSTANDING")
        self.assertEqual(M.judge(B, "R01", N, D("CBC", 50), K), "REPRICED_AWAITING_RESUBMIT")
        self.assertEqual(M.judge(B, "R01", N, D("unknown", 50), K), "OUTSTANDING")
        self.assertIsNone(M.judge(B, "R01", N, lambda: None, K))
        self.assertEqual(M.judge(B, "M1", [], None, K), "APPROVED")
    def test_out_of_scope_service_is_not_unknown(self):
        oos = frozenset({C.norm("unknown", False)})
        it = lambda *x: (lambda: {"items": [{"Item_Name": n, "Quantity": "1", "Price": p} for n, p in x]})
        b = lambda red: dict(B, reduction=red)
        self.assertEqual(M.judge(b(100), "R01", N, it(("CBC", 50), ("unknown", 50)), K, oos), "REPRICED_AWAITING_RESUBMIT")   # the only blocker was the out-of-scope service
        self.assertEqual(M.judge(b(0), "R01", N, it(("CBC", 50), ("unknown", 50)), K, oos), "ALREADY_COMPLIANT")
        self.assertEqual(M.judge(b(100), "R01", N, it(("CBC", 50), ("unknown", 50)), K), "OUTSTANDING")                          # still stuck when not declared
        self.assertEqual(M.judge(b(100), "R01", N, it(("CBC", 50), ("unknown", 50), ("other", 9)), K, oos), "OUTSTANDING")       # a second, undeclared service still blocks
        self.assertEqual(M.judge(b(100), "R01", N, it(("CBC", 150), ("unknown", 50)), K, oos), "OUTSTANDING")                    # and a line above the list still needs repricing
if __name__ == "__main__": unittest.main()
