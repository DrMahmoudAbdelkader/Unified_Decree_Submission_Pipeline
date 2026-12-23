import unittest
import pandas as pd
import ph_audit_core as C

def D(rows): return pd.DataFrame(rows, columns=['nid', 'med_key', 'date', 'value', 'quantity', 'pharmacy']).assign(patient_name='P', patient_code='1')
def B(rows): return pd.DataFrame(rows, columns=['nid', 'med_key', 'date', 'value'])
def run(d, b): e = C.compute(D(d), B(b) if b else B([])); return e.unbilled.tolist(), e.review.tolist()

class Keys(unittest.TestCase):
    def test_med_key(self):
        self.assertEqual(C.med_key('SULFMETHOXAZOLE+TRIMETHOPRIME TABLETS'), 'SULFMETHOXAZOLE TRIMETHOPRIME'); self.assertEqual(C.med_key('SODIUM CHLORIDE 0.9% 100 ml'), 'SODIUM CHLORIDE')
        self.assertEqual(C.med_key('Meropenem Vial'), 'MEROPENEM'); self.assertEqual(C.med_key('ACYCLOVIR 400MG TABLET'), 'ACYCLOVIR'); self.assertIsNone(C.med_key('500 MG'))
    def test_missing_unique_name_is_not_a_key(self):
        import numpy as np
        for v in (None, np.nan, float('nan'), ''): self.assertIsNone(C.med_key(v))
    def test_billed_names_whole_words_longest_key_wins_manual_first(self):
        m = C.map_billed_names(['Carboplatin 450mg vial', 'GLUCOSE 5% + SODIUM CHLORIDE 0.9%', 'Glucose 5% 500ml', 'Adricin 50', 'CARBOPLATINUM X'], ['CARBOPLATIN', 'GLUCOSE', 'GLUCOSE SODIUM', 'DOXORUBICIN'], {'Adricin 50': 'DOXORUBICIN'})
        self.assertEqual(m['Carboplatin 450mg vial'], 'CARBOPLATIN'); self.assertEqual(m['GLUCOSE 5% + SODIUM CHLORIDE 0.9%'], 'GLUCOSE SODIUM'); self.assertEqual(m['Glucose 5% 500ml'], 'GLUCOSE')
        self.assertEqual(m['Adricin 50'], 'DOXORUBICIN'); self.assertIsNone(m['CARBOPLATINUM X'])      # near spelling is never guessed

class Matching(unittest.TestCase):
    def test_billed_in_window_and_unbilled(self):
        self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('1', 'X', '2026-05-10', 100)]), ([0.0], [0.0]))
        self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], []), ([100.0], [0.0]))
    def test_bill_before_dispensing_counts(self): self.assertEqual(run([('1', 'X', '2026-05-20', 100, 1, 'A')], [('1', 'X', '2026-05-01', 100)])[0], [0.0])
    def test_review_when_bill_is_15_to_60_days_away(self): self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('1', 'X', '2026-06-10', 100)]), ([100.0], [100.0]))
    def test_bill_beyond_60_days_is_unbilled(self): self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('1', 'X', '2026-08-10', 100)]), ([100.0], [0.0]))
    def test_two_month_bill_covers_two_months(self):
        u, _ = run([('1', 'X', '2026-05-01', 100, 1, 'A'), ('1', 'X', '2026-06-01', 100, 1, 'A')], [('1', 'X', '2026-05-02', 200)]); self.assertEqual(u, [0.0, 0.0])
    def test_one_bill_is_never_used_twice(self):
        u, _ = run([('1', 'X', '2026-05-01', 100, 1, 'A'), ('1', 'X', '2026-05-03', 100, 1, 'A')], [('1', 'X', '2026-05-02', 100)]); self.assertEqual(u, [0.0, 100.0])
    def test_tolerance_and_partial(self):
        self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('1', 'X', '2026-05-02', 96)])[0], [0.0]); self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('1', 'X', '2026-05-02', 60)])[0], [40.0])
    def test_other_patient_or_medication_does_not_cover(self):
        self.assertEqual(run([('1', 'X', '2026-05-01', 100, 1, 'A')], [('2', 'X', '2026-05-02', 100), ('1', 'Y', '2026-05-02', 100)])[0], [100.0])
    def test_findings_threshold_is_cumulative_per_patient_and_medication(self):
        d = D([('1', 'X', f'2026-0{m}-01', 120, 1, 'A') for m in range(1, 5)] + [('2', 'X', '2026-01-01', 150, 1, 'A')])
        e = C.compute(d, B([])); f = C.findings(e, B([])); self.assertEqual(list(f.nid), ['1']); self.assertEqual(f.unbilled_value.iloc[0], 480.0)     # four small ones add up; 150 stays below 200
    def test_order_of_input_rows_is_irrelevant(self):
        d = [('1', 'X', '2026-06-01', 100, 1, 'A'), ('1', 'X', '2026-05-01', 100, 1, 'A')]; self.assertEqual(sorted(run(d, [('1', 'X', '2026-05-02', 100)])[0]), [0.0, 100.0])
    def test_a_shortfall_is_reported_once_not_on_every_later_dispensing(self):
        d = [('1', 'X', f'2026-0{m}-01', 100, 1, 'A') for m in range(1, 6)]
        b = [('1', 'X', '2026-01-01', 60)] + [('1', 'X', f'2026-0{m}-01', 100) for m in (2, 4, 5)]
        self.assertEqual(run(d, b)[0], [40.0, 0.0, 100.0, 0.0, 0.0])

class MissingValues(unittest.TestCase):
    def test_finding_survives_a_missing_pharmacy(self):
        # REGRESSION: sorted(set(...)) over a mix of text and NaN raised TypeError and the whole audit crashed
        d = D([('1', 'X', '2026-06-01', 500, 1, None), ('1', 'X', '2026-06-09', 500, 1, 'Daycare'), ('1', 'X', '2026-06-20', 500, 1, float('nan'))])
        f = C.findings(C.compute(d, B([])), B([])); self.assertEqual(f.pharmacies.iloc[0], 'Daycare'); self.assertEqual(f.unbilled_value.iloc[0], 1500.0)
        allnone = D([('2', 'Y', '2026-06-01', 500, 1, None)]); self.assertEqual(C.findings(C.compute(allnone, B([])), B([])).pharmacies.iloc[0], '')
if __name__ == '__main__': unittest.main()
