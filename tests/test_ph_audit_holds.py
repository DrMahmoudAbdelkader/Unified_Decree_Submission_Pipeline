import unittest
import pandas as pd
import ph_audit_core as C

ICU = {'nid': 'n', 'unit': 'icu', 'start': '2026-08-10', 'end': '2026-08-20'}


def run(disp_days, claim_days=(), stays=(ICU,)):
    d = pd.DataFrame([{'nid': 'n', 'med_key': 'MEROPENEM', 'date': x, 'value': 500.0, 'quantity': 1, 'pharmacy': 'p', 'patient_name': 'a', 'patient_code': '1'} for x in disp_days])
    b = pd.DataFrame([{'nid': 'n', 'med_key': 'MEROPENEM', 'date': x, 'value': 500.0, 'qty': 1} for x in claim_days], columns=['nid', 'med_key', 'date', 'value', 'qty'])
    return C.audit(C.mark_holds(d, stays), b, today='2026-12-25')


class Holds(unittest.TestCase):
    def test_stay_dispensing_is_not_a_finding(self):
        ev, fi = run(['2026-08-12'])
        self.assertEqual(len(fi), 0); self.assertEqual(float(ev.unbilled.sum() + ev.review.sum()), 0)

    def test_only_the_outside_part_counts(self):
        ev, fi = run(['2026-08-01', '2026-08-12'])
        self.assertEqual(fi.value_gap.iat[0], 500.0); self.assertEqual(float(ev.unbilled.iat[1] + ev.review.iat[1]), 0)

    def test_held_line_does_not_take_the_outside_claim(self):
        self.assertEqual(len(run(['2026-08-01', '2026-08-12'], ['2026-08-05'])[1]), 0)

    def test_admission_rules(self):
        d = pd.DataFrame({'nid': ['n'], 'date': ['2026-12-01']})
        hold = lambda unit, end: C.mark_holds(d, [{'nid': 'n', 'unit': unit, 'start': '2026-11-01', 'end': end}]).hold.iat[0]
        self.assertEqual(hold('bmt', None), 'bmt_admitted'); self.assertEqual(hold('icu', None), 'icu_admitted')
        self.assertIsNone(hold('bmt', '2026-12-10')); self.assertEqual(hold('icu', '2026-12-10'), 'icu_stay')


if __name__ == '__main__':
    unittest.main()
