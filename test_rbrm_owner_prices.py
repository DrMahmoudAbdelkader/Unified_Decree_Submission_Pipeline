import unittest
import rbrm_core as C
import rbrm_owner_prices as O

CAT = O.apply(C.catalog([{"code": "495", "name": "صورة دم كاملة", "price_2017": 55.0}]))
item = lambda n, price, qty=1: {"Item_Name": n, "Quantity": qty, "Price": price, "Dispensing_Date": "01/03/2026"}
rec = lambda n, code, unit, new: {"line_no": 1, "dispensing_date": "2026-03-01", "item_name": n, "service_code": code, "qty": 1, "unit_2023": unit, "price_2017": new}


class T(unittest.TestCase):
    def test_new_line_is_added_even_when_the_record_is_not_smaller(self):
        lines, changed = O.merge([rec("صورة دم كاملة", "495", 90, 55)], [item("صورة دم كاملة", 55), item("كريتانيين بالسيروم", 40)], CAT)
        self.assertTrue(changed)
        self.assertEqual([(l["service_code"], l["price_2017"]) for l in lines], [("495", 55), ("514", 25.0)])

    def test_unchanged_record_stays_unchanged(self):
        self.assertFalse(O.merge([rec("صورة دم كاملة", "495", 90, 55)], [item("صورة دم كاملة", 90)], CAT)[1])

    def test_caps_and_exclusions(self):
        items = [item("ماموجرام على الثديين", 300), item("موجات صوتية على الثدى", 400), item("عينه صغرى", 1000), item("صبغ مناعى", 1350)]
        self.assertEqual([(l["item_name"], l["price_2017"]) for l in O.merge([], items, CAT)[0]], [("موجات صوتية على الثدى", 310.0)])
        self.assertTrue(all(C.norm(n, False) not in CAT for n in O.EXCLUDED))


if __name__ == "__main__": unittest.main()
