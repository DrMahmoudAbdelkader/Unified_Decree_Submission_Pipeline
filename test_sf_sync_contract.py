# -*- coding: utf-8 -*-
"""Runs one real sync worker (sf_receipt_sync -> sf_ledger_incremental -> local store) against a fake SMC.
Guards the contract between those files: on 12-12-2026 one was replaced by an older copy and every session died with KeyError: 'rid'."""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sf_receipt_sync as S
import sf_ledger_incremental as L

class FakeSMC:
    requests_made = 0
    def __init__(self): self.price, self.present = 500.0, True
    def receipts_list(self, decree):
        if not self.present: return []
        return [{'receipt_id': '900001', 'value': self.price, 'status': 'P', 'status_text': 'P', 'claim_no': '', 'registered_at': '2026-12-01'}]
    def receipt_details(self, rid):
        return {'patient_id': '1', 'decree': '202600000001',
                'items': [{'Item_Name': 'TEST DRUG 10 MG', 'Quantity': 2, 'Unit': 'tab', 'Price': self.price,
                           'Dispensing_Date': '2026-12-01', 'Notes': '8/12/2026'}]}

class SyncContract(unittest.TestCase):
    def test_new_edit_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            smc = FakeSMC(); plan = os.path.join(tmp, 'plan.json')
            def work(run_id):
                with open(plan, 'w') as fh:
                    json.dump({'run_id': run_id, 'batches': [[['202600000001', {'sig': 's', 'card': 'P'}]]], 'recheck': []}, fh)
                res = os.path.join(tmp, f'r{run_id}.json')
                a = S.parse_args(['--phase', 'work', '--store', 'local', '--state-dir', tmp, '--plan', plan, '--batch', '0', '--result', res, '--stagger', '0'])
                rc = S.run(a, smc=smc)
                with open(res, encoding='utf-8') as fh: out = json.load(fh)
                self.assertEqual((rc, out['status'], out['error']), (0, 'ok', None))
                return out, L.MemoryStore(tmp)

            out, st = work(1)
            self.assertEqual(out['n_new'], 1)
            self.assertEqual(len(st.lines), 2)                                   # main date + notes date
            self.assertEqual(float(st.lines[st.lines.piece_no == 0].quantity.iloc[0]), 2.0)
            self.assertAlmostEqual(float(st.lines.value.astype(float).sum()), 500.0)

            smc.price = 600.0
            out, st = work(2)
            self.assertEqual((out['n_new'], out['n_removed']), (1, 1))         # the price is part of the line key: old line out, new line in

            smc.present = False
            out, st = work(3)
            self.assertEqual(out['n_removed'], 1)
            self.assertEqual([x['action'] for x in st.actions], ['new', 'changed', 'removed'])


class PlanPhase(unittest.TestCase):
    """19-12-2026: select_decrees used `store` without receiving it -> NameError in every plan phase, no run reached the workers."""
    def test_select_decrees_with_default_rereads(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = S.parse_args(['--phase', 'plan', '--store', 'local', '--state-dir', tmp])
            self.assertGreater(a.rule_reread_max, 0)                           # the default path is the one that crashed
            ctx = S.new_ctx(a)
            store = L.MemoryStore(tmp); reg = S.LocalRegistry(tmp, 'new')
            old = S.scan_cards
            S.scan_cards = lambda smc, a_, c_: {'202600000001': {'sig': 's', 'card': 'P'}}
            try:
                decrees, todo, skipped = S.select_decrees(a, ctx, None, reg, store)
            finally: S.scan_cards = old
            self.assertEqual([d for d, _ in todo], ['202600000001'])

if __name__ == '__main__':
    unittest.main()
