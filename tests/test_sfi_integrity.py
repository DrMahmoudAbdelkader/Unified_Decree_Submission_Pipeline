# -*- coding: utf-8 -*-
"""Tests of the integrity / quality-review layer: parser v2.1, explained differences, empty pages, manual overrides, parallel planning."""
import datetime as dt, json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
import sf_service_ledger as SL, sf_sync_audit as A, sf_ledger_incremental as L, sf_receipt_sync as S

D = dt.date

class Parser(unittest.TestCase):
    def dates(self, note, main):
        a = SL.analyse(note, main); return [d for d, _ in a['toks']], a
    def test_day_label_is_not_a_frequency(self):
        ds, _ = self.dates('يوم 21/12 يوم 11/1', D(2026, 1, 11))
        self.assertIn(D(2025, 12, 21), ds); self.assertIn(D(2026, 1, 11), ds)
    def test_star_separator(self):
        ds, _ = self.dates('22/6 * 23/6 * 24/6', D(2026, 6, 22))
        self.assertEqual(ds, [D(2026, 6, 22), D(2026, 6, 23), D(2026, 6, 24)])
    def test_fractions_and_doses_still_ignored(self):
        for n in ('1/2', '1.5', '1/2 VIAL', '2/3', '3/4 amp'):
            ds, a = self.dates(n, D(2026, 3, 1)); self.assertEqual(ds, [], n)
    def test_unit_after_token_still_skipped_but_flagged(self):
        ds, a = self.dates('5/10 mg', D(2026, 3, 1))
        self.assertEqual(ds, []); self.assertIn('token_skipped_as_dose', a['flags'])
    def test_regression_known_good(self):
        ds, _ = self.dates('21,28/2/2026', D(2026, 2, 14)); self.assertEqual(ds, [D(2026, 2, 21), D(2026, 2, 28)])
        a = SL.analyse('عدد 3 ( 7/1 )', D(2026, 1, 7)); self.assertEqual(a['kind'], 'qty')

class Classify(unittest.TestCase):
    def test_unread(self): self.assertEqual(A.classify_difference(100, None, {})[0], 'UNREAD')
    def test_unread_after_reset(self): self.assertEqual(A.classify_difference(100, {'items_count': None}, {})[0], 'UNREAD')
    def test_empty_page_is_explained(self):
        k, _ = A.classify_difference(100, {'items_count': 0, 'items_value': 0, 'receipt_value': 100}, {}); self.assertEqual(k, 'EMPTY_PAGE')
    def test_empty_page_with_old_lines_is_explained_too(self):
        k, w = A.classify_difference(100, {'items_count': 0, 'items_value': 0, 'receipt_value': 100}, {'lines': 2, 'value': 80}); self.assertEqual(k, 'EMPTY_PAGE'); self.assertIn('earlier', w)
    def test_smc_internal(self):
        k, _ = A.classify_difference(100, {'items_count': 2, 'items_value': 90, 'receipt_value': 100}, {'lines': 2, 'value': 90}); self.assertEqual(k, 'SMC_INTERNAL')
    def test_our_fault_page_not_equal_ledger(self):
        k, _ = A.classify_difference(100, {'items_count': 2, 'items_value': 100, 'receipt_value': 100}, {'lines': 1, 'value': 60}); self.assertEqual(k, 'LEDGER_GAP')
    def test_changed_since_read_never_explained(self):
        k, _ = A.classify_difference(150, {'items_count': 0, 'items_value': 0, 'receipt_value': 100}, {}); self.assertEqual(k, 'LEDGER_GAP')
    def test_explained_not_counted_in_gap(self):
        cards = {'P': {'missing': 3, 'mismatched': 2, 'explained_missing': 3, 'explained_mismatched': 1}}
        self.assertEqual(A._gap({'cards': cards}), (0, 1))

def mkctx(tmp):
    a = S.parse_args(['--store', 'local', '--state-dir', tmp]); ctx = S.new_ctx(a); ctx.write = True; ctx.site = 'new'; ctx.log = lambda s: None
    return a, ctx

class VerifyEndToEnd(unittest.TestCase):
    def test_sigma_identity_and_green_when_only_smc_side(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, ctx = mkctx(tmp); store = L.MemoryStore(tmp); reg = S.LocalRegistry(tmp, 'new')
            # receipt 1: fully in the ledger. receipt 2: SMC page empty. receipt 3: SMC page sums to 90 although the list says 100 (ledger holds the 90)
            rows = [{'ID_Number': '1', 'Decree_Number': 'D', 'Receipt_ID': r, 'Item_Name': 'X', 'Quantity': 1, 'Unit': 'tab', 'Price': p, 'Dispensing_Date': '2026-12-01', 'Notes': None}
                    for r, p in (('1', 100.0), ('3', 90.0))]
            A_, _ = L.load_lines([pd.DataFrame(rows)]); P, info, _ = L.build_pieces(A_)
            store.insert([{**p, 'first_seen': '2026-12-02', 'run_id': 1, 'removed_at': None, 'source_site': 'new', 'card_flag': 'P'} for p in P])
            reg.upsert_receipts([{'receipt_id': '1', 'decree_number': 'D', 'receipt_value': 100.0, 'items_count': 1, 'items_value': 100.0, 'status': 'P'},
                                 {'receipt_id': '2', 'decree_number': 'D', 'receipt_value': 50.0, 'items_count': 0, 'items_value': 0.0, 'status': 'P'},
                                 {'receipt_id': '3', 'decree_number': 'D', 'receipt_value': 100.0, 'items_count': 1, 'items_value': 90.0, 'status': 'P'}])
            ctx.dash = {r: {'card': 'P', 'decree': 'D', 'total': t} for r, t in (('1', 100.0), ('2', 50.0), ('3', 100.0))}
            cards, verified, diff = S.verify(ctx, store, reg, [])
            self.assertTrue(verified); self.assertEqual(diff, 0.0); self.assertEqual(ctx.bad, [])
            self.assertEqual(cards['_explained']['by_class'], {'EMPTY_PAGE': 1, 'SMC_INTERNAL': 1})
            diffs = store.diffs['new']; self.assertEqual({d['receipt_id'] for d in diffs}, {'2', '3'})
            dash_sum = 250.0; led = 190.0; ex = sum(d['dash_total'] - d['ledger_value'] for d in diffs)
            self.assertAlmostEqual(dash_sum, led + ex)                       # Σ dashboard = Σ ledger + Σ explained
    def test_unread_stays_red(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, ctx = mkctx(tmp); store = L.MemoryStore(tmp); reg = S.LocalRegistry(tmp, 'new')
            reg.upsert_receipts([{'receipt_id': '9', 'decree_number': 'D', 'receipt_value': None, 'items_count': None, 'status': 'P'}])
            ctx.dash = {'9': {'card': 'P', 'decree': 'D', 'total': 77.0}}
            cards, verified, diff = S.verify(ctx, store, reg, [])
            self.assertFalse(verified); self.assertEqual(ctx.bad, ['9']); self.assertEqual(diff, 77.0)

class FakeSMC:
    requests_made = 0
    def __init__(self, n=0): self.n = n
    def receipts_list(self, d):
        self.requests_made += 1
        return [{'receipt_id': f'{d}1', 'value': 10.0, 'status': 'P', 'status_text': 'P', 'claim_no': '', 'registered_at': '2026-12-01'}]

class EmptyPageWorker(unittest.TestCase):
    def test_empty_page_keeps_lines_and_is_remembered(self):
        class SMC2(FakeSMC):
            empty = False
            def receipt_details(self, rid):
                if self.empty: return {'patient_id': '1', 'decree': 'D1', 'items': []}
                return {'patient_id': '1', 'decree': 'D1', 'items': [{'Item_Name': 'X', 'Quantity': 1, 'Unit': 'tab', 'Price': 10.0, 'Dispensing_Date': '2026-12-01', 'Notes': None}]}
        with tempfile.TemporaryDirectory() as tmp:
            smc = SMC2(); plan = os.path.join(tmp, 'plan.json')
            def work(i):
                json.dump({'run_id': i, 'batches': [[['D1', {'sig': 's%d' % i, 'card': 'P'}]]], 'recheck': ['D11']}, open(plan, 'w'))
                a = S.parse_args(['--phase', 'work', '--store', 'local', '--state-dir', tmp, '--plan', plan, '--batch', '0', '--result', os.path.join(tmp, 'r.json'), '--stagger', '0'])
                return S.run(a, smc=smc)
            self.assertEqual(work(1), 0)
            smc.empty = True
            smc.receipts_list = lambda d: [{'receipt_id': 'D11', 'value': 25.0, 'status': 'P', 'status_text': 'P', 'claim_no': '', 'registered_at': '2026-12-01'}]  # total changed
            self.assertEqual(work(2), 0)
            st = L.MemoryStore(tmp); self.assertEqual(int(st.lines.removed_at.isna().sum()), 1)       # stored line kept
            reg = S.LocalRegistry(tmp, 'new').receipts['new|D11']; self.assertEqual(reg['items_count'], 0); self.assertEqual(reg['receipt_value'], 25.0)

class Overrides(unittest.TestCase):
    def tearDown(self): L.set_overrides({})
    def test_override_wins_and_changes_hash(self):
        df = pd.DataFrame([{'ID_Number': '1', 'Decree_Number': 'D', 'Receipt_ID': '5', 'Item_Name': 'X', 'Quantity': 2, 'Unit': 'tab', 'Price': 100.0, 'Dispensing_Date': '2026-12-01', 'Notes': '8/12'}])
        A1, _ = L.load_lines([df]); P1, i1, _ = L.build_pieces(A1); k = A1.line_key[0]
        self.assertEqual(sorted({p['service_date'] for p in P1}), ['2026-12-01', '2026-12-08'])
        L.set_overrides({k: [(D(2026, 12, 3), None), (D(2026, 12, 10), None)]})
        A2, _ = L.load_lines([df]); P2, i2, _ = L.build_pieces(A2)
        self.assertEqual(A2.line_key[0], k)                                 # same line key: the line is the same line
        self.assertNotEqual(i1[k]['hash'], i2[k]['hash'])                   # different hash: the sync sees it as CHANGED and rewrites it
        self.assertEqual(sorted({p['service_date'] for p in P2}), ['2026-12-01', '2026-12-03', '2026-12-10'])
        self.assertAlmostEqual(sum(p['value'] for p in P2), 100.0, places=2)
        self.assertIn('manual_override', i2[k]['flags'])
    def test_no_override_hash_unchanged(self):
        h_old = L._h('1', 'D', '8/12', 'tab', '', n=16)
        self.assertEqual(L._content_hash('k', '1', 'D', '8/12', 'tab', None), h_old)

class Undated(unittest.TestCase):
    def test_unreadable_date_goes_to_registration_date(self):
        class SMC3(FakeSMC):
            def receipt_details(self, rid): return {'patient_id': '1', 'decree': 'D1', 'items': [{'Item_Name': 'X', 'Quantity': 1, 'Unit': 'tab', 'Price': 30.0, 'Dispensing_Date': '10/06/0001', 'Notes': None}]}
        with tempfile.TemporaryDirectory() as tmp:
            a, ctx = mkctx(tmp)
            df, info = S.investigate(SMC3(), [('D1', {}, {'receipt_id': 'R', 'value': 30.0, 'registered_at': '2026-12-05'}, 'NEW')], ctx)
            A_, st = L.load_lines([df]); P, inf, _ = L.build_pieces(A_)
            self.assertEqual(st['no_date'], 0); self.assertEqual(P[0]['service_date'], '2026-12-05'); self.assertIn('undated_fallback', inf[A_.line_key[0]]['flags'])

class ParallelPlanning(unittest.TestCase):
    def test_prefetch_equals_serial(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, ctx = mkctx(tmp); a.plan_sessions = 4; a.site = 'new'
            S.EXTRA_SESSION_FACTORY = lambda: FakeSMC()
            try:
                ds = [f'{i:03d}' for i in range(200)]; main = FakeSMC()
                got = S.prefetch_lists(a, ctx, main, ds)
            finally: S.EXTRA_SESSION_FACTORY = None
            ser = {d: FakeSMC().receipts_list(d) for d in ds}
            self.assertEqual(got, ser); self.assertEqual(main.requests_made, 200)      # every list read exactly once, counted on the main session

if __name__ == '__main__': unittest.main()
