
# -*- coding: utf-8 -*-
import datetime as dt, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pbm_core as C

D = dt.date
NOW = dt.datetime(2026, 12, 14, 12, 0)
ASOF = dt.datetime(2026, 12, 14, 2, 0)          # ledger synced 10h ago


def piece(canon, date, qty, value, receipt="R1", decree="D1", lk=None, no=0):
    return C.Piece(lk or f"{receipt}-{canon}-{date}-{no}", no, receipt, decree, canon, canon, date, date, value, qty)


def item(canon, date, qty, value, oid=1, iid=None, conf="mapped"):
    return C.Item(oid, iid or oid * 10, canon, qty, value, date, canon, conf)


def run(pending, done, pieces, nid=True, created=dt.datetime(2026, 12, 10), asof=ASOF, decree="D1"):
    C.evaluate_patient(pending, done, pieces)
    by = {}
    for it in pending:
        by.setdefault(it.order_id, []).append(it)
    return {oid: C.summarize_order(its, has_nid=nid, created_at=created, ledger_asof=asof, now=NOW, order_decree=decree)
            for oid, its in by.items()}


class Key(unittest.TestCase):
    def test_same(self):
        self.assertEqual(C.item_key("Pantoprazole 40 mg"), C.item_key("PANTOPRAZOLE 40MG TAB"))
        self.assertEqual(C.item_key("Paclitaxel 1 g"), C.item_key("paclitaxel 1000 mg"))
        self.assertEqual(C.item_key("Letrozole 2.5 mg"), "letrozole|2.5mg")

    def test_different(self):
        self.assertNotEqual(C.item_key("NORMAL SALINE 0.9% 100ml"), C.item_key("NORMAL SALINE 3% 100ml"))
        self.assertNotEqual(C.item_key("Anastrozole 1 mg"), C.item_key("Anastrozole 2 mg"))

    def test_arabic(self):
        self.assertEqual(C.item_key("كرياتنين"), C.item_key("كرياتنين "))
        self.assertEqual(C.item_key("وظائف كلى"), C.item_key("وظائف كلي"))      # ى / ي

    def test_cluster(self):
        rep = C.cluster_keys({C.item_key("AlfaCalcidol 0.5 mcg"): 100, C.item_key("Alpha-Calcidol 0.5 mcg"): 5,
                              C.item_key("Alfacalcidol 1 mcg"): 7})
        self.assertEqual(rep[C.item_key("Alpha-Calcidol 0.5 mcg")], C.item_key("AlfaCalcidol 0.5 mcg"))
        self.assertNotEqual(rep[C.item_key("Alfacalcidol 1 mcg")], rep[C.item_key("AlfaCalcidol 0.5 mcg")])


class Qty(unittest.TestCase):
    def test_single(self):
        self.assertEqual(C.derive_piece_quantities([{"piece_no": 0, "quantity": 4, "value": 40, "line_value": 40}]), [4])

    def test_split_by_value_share(self):
        r = C.derive_piece_quantities([{"piece_no": 0, "quantity": 6, "value": 20, "line_value": 60},
                                       {"piece_no": 1, "quantity": None, "value": 40, "line_value": 60}])
        self.assertEqual([round(x, 3) for x in r], [2.0, 4.0])

    def test_unknown(self):
        self.assertEqual(C.derive_piece_quantities([{"piece_no": 0, "quantity": None, "value": 5, "line_value": 5}]), [None])


class Match(unittest.TestCase):
    def test_exact_is_solid(self):
        r = run([item("let|2.5mg", D(2026, 12, 1), 30, 300)], [], [piece("let|2.5mg", D(2026, 12, 1), 30, 290)])
        self.assertEqual(r[1]["status"], "ALL_SOLID")

    def test_shifted_date_is_strong_not_solid(self):
        r = run([item("let|2.5mg", D(2026, 12, 1), 30, 300)], [], [piece("let|2.5mg", D(2026, 12, 3), 30, 300)])
        self.assertEqual(r[1]["status"], "ALL_MATCHED")
        self.assertIn("date_shifted", r[1]["reasons"])

    def test_outside_tolerance(self):
        r = run([item("let|2.5mg", D(2026, 12, 1), 30, 300)], [], [piece("let|2.5mg", D(2026, 12, 6), 30, 300)])
        self.assertEqual(r[1]["status"], "NOT_FOUND")

    def test_other_strength_never_matches(self):
        r = run([item("let|2.5mg", D(2026, 12, 1), 30, 300)], [], [piece("let|5mg", D(2026, 12, 1), 30, 300)])
        self.assertEqual(r[1]["status"], "NOT_FOUND")

    def test_completed_order_consumes_piece(self):
        done = [item("pac|300mg", D(2026, 12, 7), 1, 5000, oid=90)]
        done[0].done = True
        r = run([item("pac|300mg", D(2026, 12, 7), 1, 5000, oid=1)], done, [piece("pac|300mg", D(2026, 12, 7), 1, 5000)])
        self.assertEqual(r[1]["status"], "NOT_FOUND")

    def test_two_pieces_two_orders(self):
        done = [item("pac|300mg", D(2026, 12, 7), 1, 5000, oid=90)]
        r = run([item("pac|300mg", D(2026, 12, 7), 1, 5000, oid=1)], done,
                [piece("pac|300mg", D(2026, 12, 7), 1, 5000, receipt="R1"), piece("pac|300mg", D(2026, 12, 7), 1, 5000, receipt="R2")])
        self.assertEqual(r[1]["status"], "ALL_SOLID")

    def test_qty_covered_by_two_pieces(self):
        r = run([item("x|1mg", D(2026, 12, 1), 4, 40)], [], [piece("x|1mg", D(2026, 12, 1), 2, 20, receipt="A"), piece("x|1mg", D(2026, 12, 1), 2, 20, receipt="B")])
        self.assertEqual(r[1]["status"], "ALL_SOLID")

    def test_two_pending_share_one_piece(self):
        p = [item("x|1mg", D(2026, 12, 1), 1, 10, oid=1), item("x|1mg", D(2026, 12, 1), 1, 10, oid=2)]
        r = run(p, [], [piece("x|1mg", D(2026, 12, 1), 1, 10)])
        self.assertEqual(sorted(v["status"] for v in r.values()), ["ALL_SOLID", "NOT_FOUND"])

    def test_partial(self):
        r = run([item("x|1mg", D(2026, 12, 1), 4, 40)], [], [piece("x|1mg", D(2026, 12, 1), 2, 20)])
        self.assertEqual(r[1]["status"], "PARTLY_BILLED")

    def test_mixed_order(self):
        o = [item("a|1mg", D(2026, 12, 1), 1, 10, oid=1, iid=11), item("b|1mg", D(2026, 12, 1), 1, 10, oid=1, iid=12)]
        r = run(o, [], [piece("a|1mg", D(2026, 12, 1), 1, 10)])
        self.assertEqual(r[1]["status"], "PARTLY_BILLED")

    def test_unmapped_is_not_not_found(self):
        u = C.Item(1, 10, "mystery brand", 1, 10, D(2026, 12, 1), None, "unresolved")
        r = run([u], [], [])
        self.assertEqual(r[1]["status"], "CANNOT_EVALUATE")

    def test_too_new(self):
        r = run([item("x|1mg", D(2026, 12, 14), 1, 10)], [], [], created=dt.datetime(2026, 12, 14, 9))
        self.assertEqual(r[1]["status"], "TOO_NEW")

    def test_stale_ledger_cannot_prove_absence_but_can_prove_presence(self):
        old = dt.datetime(2026, 12, 10)
        r = run([item("x|1mg", D(2026, 12, 1), 1, 10)], [], [], asof=old)
        self.assertEqual(r[1]["status"], "CANNOT_EVALUATE")
        r = run([item("x|1mg", D(2026, 12, 1), 1, 10)], [], [piece("x|1mg", D(2026, 12, 1), 1, 10)], asof=old)
        self.assertEqual(r[1]["status"], "ALL_SOLID")

    def test_no_national_id(self):
        r = run([item("x|1mg", D(2026, 12, 1), 1, 10)], [], [], nid=False)
        self.assertEqual(r[1]["status"], "CANNOT_EVALUATE")

    def test_other_decree_is_explained_not_blocking(self):
        r = run([item("x|1mg", D(2026, 12, 1), 1, 10)], [], [piece("x|1mg", D(2026, 12, 1), 1, 10, decree="OTHER")], decree="D1")
        self.assertEqual(r[1]["status"], "ALL_SOLID")
        self.assertIn("other_decree", r[1]["reasons"])

    def test_price_wrong_but_quantity_date_right_still_solid(self):
        r = run([item("x|1mg", D(2026, 12, 1), 2, 50)], [], [piece("x|1mg", D(2026, 12, 1), 2, 80)])
        self.assertEqual(r[1]["status"], "ALL_SOLID")
        self.assertIn("value_differs", r[1]["reasons"])

    def test_unit_confusion_degrades_to_strong(self):
        r = run([item("x|1mg", D(2026, 12, 1), 2, 5)], [], [piece("x|1mg", D(2026, 12, 1), 2, 80)])
        self.assertEqual(r[1]["status"], "ALL_MATCHED")

    def test_unknown_receipt_quantity_caps_at_strong(self):
        r = run([item("x|1mg", D(2026, 12, 1), 2, 50)], [], [piece("x|1mg", D(2026, 12, 1), None, 50)])
        self.assertEqual(r[1]["status"], "ALL_MATCHED")

    def test_service_without_qty_uses_value(self):
        r = run([item("كرياتنين", D(2026, 12, 1), 0, 70)], [], [piece("كرياتنين", D(2026, 12, 1), 1, 70)])
        self.assertIn(r[1]["status"], ("ALL_MATCHED", "ALL_SOLID"))

    def test_signature_changes_with_evidence(self):
        a = [item("x|1mg", D(2026, 12, 1), 1, 10)]
        run(a, [], [piece("x|1mg", D(2026, 12, 1), 1, 10)])
        s1 = C.evidence_sig("ALL_SOLID", a)
        b = [item("x|1mg", D(2026, 12, 1), 1, 10)]
        run(b, [], [piece("x|1mg", D(2026, 12, 1), 1, 10, receipt="R9")])
        self.assertNotEqual(s1, C.evidence_sig("ALL_SOLID", b))


if __name__ == "__main__":
    unittest.main(verbosity=1)
