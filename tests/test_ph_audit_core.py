import unittest
import pandas as pd
import ph_audit_core as C

def run(d, b, loose=(), today='2026-12-01'):
    D = pd.DataFrame([dict(nid='1', med_key=k, date=dt, value=v, quantity=q, pharmacy='A', patient_name='P', patient_code='1') for k, dt, q, v in d])
    mk = lambda rows: pd.DataFrame([dict(nid='1', med_key=k, date=dt, value=v, qty=q, item=k, receipt='R') for k, dt, q, v in rows], columns=['nid', 'med_key', 'date', 'value', 'qty', 'item', 'receipt'])
    # a later claim of an unrelated drug, so that the test dispensings are due
    ev, fi = C.audit(D, mk(list(b) + [('ZZ', '2026-07-30', 1, 1)]), mk(loose), today=today)
    return ev, {r['med_key']: r for r in fi.to_dict('records')}

class Keys(unittest.TestCase):
    def test_med_key(self):
        self.assertEqual(C.med_key('ACYCLOVIR 400MG TABLET'), 'ACYCLOVIR'); self.assertIsNone(C.med_key(float('nan')))
    def test_billed_names(self):
        m = C.map_billed_names(['Glucose 5% 500ml', 'CARBOPLATINUM X'], ['CARBOPLATIN', 'GLUCOSE'])
        self.assertEqual(m, {'Glucose 5% 500ml': 'GLUCOSE', 'CARBOPLATINUM X': None})

class Audit(unittest.TestCase):
    def test_quantity_and_value_match_within_100(self):
        self.assertEqual(run([('X', '2026-05-01', 10, 1000)], [('X', '2026-05-03', 10, 1100)])[1], {})
    def test_quantity_match_value_differs(self):
        f = run([('X', '2026-05-01', 10, 1000)], [('X', '2026-05-01', 10, 850)])[1]['X']
        self.assertEqual((f['outcome'], f['value_gap'], f['unbilled_value']), ('value_diff', 150.0, 0.0)); self.assertEqual(f['detail']['disp'][0]['value_diff'], 150.0)
    def test_wrong_quantity_value_agrees(self):
        f = run([('X', '2026-05-01', 10, 1000)], [('X', '2026-05-01', 9, 950)])[1]['X']; self.assertEqual((f['outcome'], f['unbilled_value']), ('wrong_qty', 0.0))
    def test_the_exact_unclaimed_dispensing_is_named(self):
        ev, f = run([('X', '2026-05-01', 10, 500), ('X', '2026-05-10', 10, 500), ('X', '2026-05-20', 10, 500)], [('X', '2026-05-03', 10, 500), ('X', '2026-05-19', 10, 500)])
        gone = [e for e in f['X']['detail']['disp'] if e['confirmed']]
        self.assertEqual([(e['date'], e['unclaimed_qty'], e['unclaimed_value']) for e in gone], [('2026-05-10', 10.0, 500.0)]); self.assertEqual(ev.unbilled.tolist(), [0.0, 500.0, 0.0])
    def test_late_claim_still_counts_in_the_total(self):
        self.assertEqual(run([('X', '2026-05-01', 10, 500)], [('X', '2026-05-25', 10, 500)])[1], {})
    def test_nothing_claimed_is_unclaimed_even_when_cheap(self):
        f = run([('X', '2026-05-01', 2, 60)], [], today='2026-12-01')[1]['X']; self.assertEqual(f['outcome'], 'unclaimed')
        self.assertEqual(f['detail']['disp'][0]['doubts'], ['no claimed item is mapped to this medication'])
    def test_claimed_under_another_item(self):
        f = run([('X', '2026-05-01', 10, 1000), ('Y', '2026-05-01', 5, 300)], [('Y', '2026-05-01', 5, 300), ('W', '2026-05-02', 3, 950), ('X', '2026-03-01', 1, 1)])[1]
        self.assertEqual((f['X']['outcome'], f['X']['unbilled_value']), ('wrong_item', 0.0)); self.assertEqual(f['X']['detail']['disp'][0]['wrong_item']['item'], 'W')
    def test_different_units_are_never_confirmed(self):
        f = run([('X', '2026-05-01', 30, 3000)], [('X', '2026-05-01', 2, 2000)])[1]['X']
        self.assertEqual((f['unbilled_value'], f['unbilled_events']), (0.0, 0)); self.assertGreater(f['review_value'], 0)
    def test_overclaimed(self):
        self.assertEqual(run([('X', '2026-05-01', 1, 500)], [('X', '2026-05-01', 2, 1000)])[1]['X']['outcome'], 'overclaimed')
    def test_return_reduces_the_dispensing(self):
        self.assertEqual(run([('X', '2026-05-01', 10, 1000), ('X', '2026-05-02', -5, -500)], [('X', '2026-05-01', 5, 500)])[1], {})
    def test_recent_dispensing_is_not_confirmed(self):
        f = run([('X', '2026-07-29', 10, 500), ('X', '2026-05-01', 10, 500)], [('X', '2026-05-01', 10, 500)])[1]['X']
        self.assertEqual((f['unbilled_value'], f['review_value']), (0.0, 500.0))
if __name__ == '__main__': unittest.main()


class ClaimedQuantityNotSaved(unittest.TestCase):
    def test_a_missing_claimed_quantity_is_never_counted_as_zero(self):
        import pandas as pd, ph_audit_core as C
        who = dict(nid='1', med_key='X')
        d = pd.DataFrame([{**who, 'date': f'2026-05-0{i}', 'value': 1000, 'quantity': 1, 'pharmacy': 'A', 'patient_name': 'n', 'patient_code': 'c'} for i in (1, 8)])
        b = pd.DataFrame([{**who, 'date': '2026-05-01', 'value': 1000, 'qty': 1}, {**who, 'date': '2026-05-08', 'value': 1000, 'qty': None}])
        ev, fi = C.audit(d, b)
        self.assertEqual((len(fi), ev.unbilled.sum(), ev.review.sum()), (0, 0.0, 0.0))
