import unittest, rbrm_core as C
N = "حسن يوسف82: الالتزام بااسعار الللائحة المالية للموسسة العلاجية 2017"
K = C.catalog([{"code": "1", "name": "CBC", "price_2017": 50}, {"code": "2", "name": "FSH", "price_2017": 60}, {"code": "3", "name": "fsh", "price_2017": 70}])
class T(unittest.TestCase):
    def test_note(self): self.assertEqual(C.classify(N), C.PL)
    def test_price(self):
        r = C.price_bill([("CBC", 2, 160), ("CBC", 1, 40), ("FSH", 1, 90)], K)
        self.assertEqual((r["reduction"], r["unmapped"]), (60, ["FSH"]))
    def test_pt_ptt(self): self.assertEqual(len(C.catalog([{"code": "4", "name": "PT", "price_2017": 1}, {"code": "5", "name": "PTT", "price_2017": 2}])), 2)
    def test_states(self):
        self.assertEqual(C.state("R00", [N], 60), "OUTSTANDING")
        self.assertEqual(C.state("R00", [N], 0, 60), "REPRICED_AWAITING_RESUBMIT")
        self.assertEqual(C.state("R00", [N, "x"], 60), "REFUSED_OTHER_REASON")
        self.assertEqual(C.state("A01", [N], 0), "RESUBMITTED")
        self.assertEqual(C.state("M1", [], 0), "APPROVED")
        self.assertIsNone(C.state("Z9", [], 0))
if __name__ == "__main__": unittest.main()
