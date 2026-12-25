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

    def test_spellings_and_arabic_names_reach_one_key(self):
        keys = ['PERTUZUMAB TRASTUZUMAB', 'TRASTUZUMAB', 'ADO TRASTUZUMAB EMTANSINE', 'GOSERELIN', 'ACETATE', 'ANASTROZOL', 'PPI', 'SODIUM CHLORIDE']
        want = {'Trastuzumab 600- Pertzumab': 'PERTUZUMAB TRASTUZUMAB', 'ترستوزماب 600- برتازماب420': 'PERTUZUMAB TRASTUZUMAB', 'Ado - Trastuzumab': 'ADO TRASTUZUMAB EMTANSINE',
                'أدو - تراستوزوماب': 'ADO TRASTUZUMAB EMTANSINE', 'تراستزيوماب 440 مجم': 'TRASTUZUMAB', 'Goserolin Acetate 10.8 mg': 'GOSERELIN', 'جاسرولين اسيتات': 'GOSERELIN',
                'Anastrozole 1 mg': 'ANASTROZOL', 'Pantoprazole 40 mg': 'PPI', 'NORMAL SALINE 0.9% 50ml': 'SODIUM CHLORIDE', 'ملح 3% 500مل': 'SODIUM CHLORIDE', 'بيرتوزوماب/تراستوزوماب 1200مجم': 'PERTUZUMAB TRASTUZUMAB'}
        self.assertEqual(C.map_billed_names(list(want), keys), want)
        self.assertEqual(C.med_key('GOSERELIN ACETATE 10.8MG'), 'GOSERELIN')
    def test_a_combination_is_never_matched_to_one_of_its_drugs(self):
        self.assertEqual(C.map_billed_names(['Trastuzumab 600- Pertzumab'], ['TRASTUZUMAB']), {'Trastuzumab 600- Pertzumab': None})
    def test_a_vague_key_does_not_catch_longer_names(self):
        self.assertEqual(C.map_billed_names(['Medroxyprogesterone Acetate'], ['ACETATE']), {'Medroxyprogesterone Acetate': None})
    def test_a_saved_mapping_to_an_old_spelling_follows_the_key(self):
        self.assertEqual(C.map_billed_names(['x'], ['GOSERELIN'], {'x': 'GOSERELIN ACETATE'}), {'x': 'GOSERELIN'})

class Doubtful(unittest.TestCase):
    def test_anaesthetic_gas_goes_to_review(self):
        f = run([('SEVOFLURANE', '2026-05-01', 10, 500)], [('SEVOFLURANE', '2026-05-01', 1, 50)])[1]['SEVOFLURANE']
        self.assertEqual(f['unbilled_value'], 0.0); self.assertGreater(f['review_value'], 0)
    def test_no_claim_of_any_drug_nearby_goes_to_review(self):
        f = run([('X', '2026-03-01', 10, 500)], [('X', '2026-05-01', 0.001, 0.1)])[1]['X']
        self.assertEqual((f['unbilled_value'], f['review_value']), (0.0, 500.0))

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
        self.assertEqual(f['detail']['disp'][0]['doubts'], ['no drug at all is claimed for this patient within 30 days: bill not submitted, not yet extracted, or another payer', 'no claimed item is mapped to this medication'])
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
class Pooled(unittest.TestCase):
    def run_line(s, disp, lines):
        D = pd.DataFrame([dict(nid='1', med_key='X', date=d, value=q * 100, quantity=q, pharmacy='A', patient_name='P', patient_code='1') for d, q in disp])
        B = []
        for i, (kind, qty, pieces) in enumerate(lines):
            for d, part in pieces:
                B.append(dict(nid='1', med_key='X', date=d, value=part * 100, qty=part if qty else 0, item='X', receipt='R', line_key=f'k{i}', kind=kind, line_qty=qty, line_value=qty * 100 if qty else 3000))
        um = pd.DataFrame([dict(nid='2', date='2026-11-01', value=1, qty=1, item='z', receipt='z')])
        fi = C.audit(D, pd.DataFrame(B), um, today='2026-12-24')[1].to_dict('records')
        return fi[0] if fi else None
    def gone(s, f): return [(e['date'][5:], e['unclaimed_qty'], e['confirmed']) for e in f['detail']['disp'] if e['unclaimed_qty']]
    eq = lambda s, q, *dates: ('dates', q, [(d, q / len(dates)) for d in dates])
    two = ('2026-11-12', '2026-12-03')
    def test_equal_parts_match(s):
        s.assertIsNone(s.run_line([('2026-11-12', 2), ('2026-12-03', 2)], [s.eq(4, *s.two)]))
    def test_uneven_pharmacy_quantities_are_flagged(s):
        f = s.run_line([('2026-11-12', 3), ('2026-12-03', 1)], [s.eq(4, *s.two)])
        s.assertEqual((f['outcome'], f['unbilled_value'], f['review_value']), ('date_split', 0.0, 0.0))
    def test_missing_date_is_named(s):
        f = s.run_line([('2026-05-01', 30), ('2026-05-10', 30), ('2026-05-20', 30), ('2026-05-28', 30)], [s.eq(90, '2026-05-01', '2026-05-10', '2026-05-20')])
        s.assertEqual(s.gone(f), [('05-28', 30.0, True)])
    def test_parts_that_are_not_whole_units_stay_pooled(s):
        s.assertIsNone(s.run_line([('2026-05-01', 1), ('2026-05-10', 2)], [s.eq(3, '2026-05-01', '2026-05-10')]))
    def test_old_date_in_the_note_takes_no_quantity(s):
        s.assertIsNone(s.run_line([('2026-05-01', 30), ('2026-05-10', 30)], [('dates', 60, [('2025-09-03', 20), ('2026-05-01', 20), ('2026-05-10', 20)])]))
    def test_line_without_quantity_does_not_hide_a_gap(s):
        f = s.run_line([('2026-05-01', 30), ('2026-05-10', 30), ('2026-05-20', 30)], [('none', 30, [('2026-05-01', 30)]), ('none', 0, [('2026-05-10', 30)])])
        s.assertEqual(f['outcome'], 'unclaimed'); s.assertEqual(f['unbilled_value'], 0.0); s.assertGreater(f['review_value'], 0)
if __name__ == '__main__': unittest.main()


class ClaimedQuantityNotSaved(unittest.TestCase):
    def test_a_missing_claimed_quantity_is_never_counted_as_zero(self):
        import pandas as pd, ph_audit_core as C
        who = dict(nid='1', med_key='X')
        d = pd.DataFrame([{**who, 'date': f'2026-05-0{i}', 'value': 1000, 'quantity': 1, 'pharmacy': 'A', 'patient_name': 'n', 'patient_code': 'c'} for i in (1, 8)])
        b = pd.DataFrame([{**who, 'date': '2026-05-01', 'value': 1000, 'qty': 1}, {**who, 'date': '2026-05-08', 'value': 1000, 'qty': None}])
        ev, fi = C.audit(d, b)
        self.assertEqual((len(fi), ev.unbilled.sum(), ev.review.sum()), (0, 0.0, 0.0))
