import datetime as dt, os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sf_service_ledger as S
import sf_reparse_notes as R
import pandas as pd
import ph_audit_run as A
D = dt.date


def dates(note, main):
    r = S.analyse(note, main)
    return [d for d, _ in r['toks']], r['flags']


class Notes(unittest.TestCase):
    def test_day_equals_month(self):
        for n in range(1, 13):
            self.assertEqual(dates(f'{n}/{n}/2026', D(2026, n, 20))[0], [D(2026, n, n)])

    def test_screenshot_rows(self):
        self.assertEqual(dates('8/8/2026 29/8/2026', D(2026, 9, 19))[0], [D(2026, 8, 8), D(2026, 8, 29)])
        self.assertIn(D(2026, 9, 9), dates('7/10/2026 30/9/2026 23/9/2026 16/9/2026 9/9/2026', D(2026, 9, 2))[0])

    def test_far_date_counted_and_flagged(self):
        d, f = dates('1/2/2026', D(2026, 9, 2))
        self.assertEqual(d, [D(2026, 2, 1)]); self.assertIn('far_date_review', f); self.assertNotIn('far_or_invalid_dropped', f)

    def test_impossible_date_reported(self):
        d, f = dates('31/9/2026 9/9/2026', D(2026, 9, 2))
        self.assertEqual(d, [D(2026, 9, 9)]); self.assertIn('far_or_invalid_dropped', f)

    def test_resplit_stored_line(self):
        old = [{'line_key': 'k', 'piece_no': 0, 'service_date': '2026-09-19', 'value': 90.0, 'line_value': 90.0, 'quantity': 3.0}]
        new, _ = R.resplit(old, '8/8/2026 29/8/2026', D(2026, 9, 19))
        self.assertEqual([p['service_date'] for p in new], ['2026-08-08', '2026-08-29', '2026-09-19'])
        self.assertEqual([p['quantity'] for p in new], [3.0, 0.0, 0.0])
        self.assertAlmostEqual(sum(p['value'] for p in new), 90.0)
        self.assertIsNone(R.resplit(new, '8/8/2026 29/8/2026', D(2026, 9, 19))[0])


    def test_audit_quantity_when_first_piece_is_outside_period(self):
        class Db:
            def get_all(self, path, keyset=None): return [{'line_key': 'k', 'piece_no': 0, 'quantity': 6}]
        rows = [{'line_key': 'k', 'piece_no': i, 'quantity': 0, 'value': 30, 'line_value': 90} for i in (1, 2)]
        self.assertEqual(list(A.piece_qty(pd.DataFrame(A.with_line_qty(Db(), rows)))), [2.0, 2.0])


if __name__ == '__main__':
    unittest.main()
