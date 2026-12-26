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
if __name__ == "__main__": unittest.main()
