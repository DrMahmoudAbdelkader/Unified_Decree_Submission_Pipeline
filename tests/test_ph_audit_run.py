import unittest, datetime as dt
import pandas as pd
import ph_audit_run as R

class Fake:
    """in-memory stand-in for the REST layer"""
    def __init__(s, disp, billed, mp=(), pt=(), runs=None, manual=()):
        s.t = {'pha_dispensings': list(disp), 'audit_sf_service_lines': list(billed), 'pharmacy_patient_code_mapping': list(mp), 'patients': list(pt), 'pha_runs': list(runs or []),
               'pha_billed_item_map': list(manual), 'pha_findings': [], 'pha_events': [], 'pha_med_keys': []}; s.log = []
    def get_all(s, path, keyset=None, page=1000):
        tb = path.split('?')[0]; rows = s.t[tb]
        if tb == 'pha_runs': return sorted(rows, key=lambda r: -r['id'])[:1]
        if tb == 'audit_sf_service_lines':
            import re; a, b = re.search(r'service_date=gte\.([\d-]+)', path).group(1), re.search(r'service_date=lte\.([\d-]+)', path).group(1); return [r for r in rows if a <= r['service_date'] <= b]
        return rows
    def post(s, table, rows, on_conflict=None, batch=1000):
        if table == 'pha_runs': rows = [{**r, 'id': len(s.t['pha_runs']) + 1} for r in rows]
        if on_conflict and table == 'pha_findings':
            ks = on_conflict.split(',')
            for r in rows:
                old = next((o for o in s.t[table] if all(o[k] == r[k] for k in ks)), None)
                if old: old.update(r)
                else: s.t[table].append({'status': 'open', 'note': None, **r})
        else: s.t[table] += rows
    def patch(s, table, filt, body):
        for r in s.t[table]:
            if filt.startswith('id=eq.') and str(r['id']) != filt[6:]: continue
            if filt.startswith('or=') and r.get('run_id') == int(filt.split('neq.')[1].rstrip(')')): continue
            r.update(body)
    def delete(s, table, filt): s.t[table] = []

def D(i, code, nid, unique, date, total, ph='Daycare'): return {'id': i, 'patient_code': code, 'national_id': nid, 'patient_name': 'P' + code, 'unique_name': unique, 'quantity': 1, 'disp_date': date, 'pharmacy': ph, 'total': total}
def L(k, nid, item, date, v): return {'line_key': k, 'piece_no': 0, 'patient_id': nid, 'item_name': item, 'service_date': date, 'value': v}
N1, N2 = '29001010101011', '29002020202022'

class Run(unittest.TestCase):
    def test_end_to_end_findings_mapping_and_review_marks_survive(self):
        disp = [D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), D(2, '10', N1, 'CARBOPLATIN 150MG', '2026-06-01', 500), D(3, '11', '0', 'TRAMADOL 50MG', '2026-05-01', 90),
                D(4, '12', '0', 'PACLITAXEL', '2026-05-01', 300)]
        billed = [L('a', N1, 'Carboplatin 450mg vial', '2026-05-03', 500), L('b', N1, 'Zofran', '2026-05-03', 10)]
        db = Fake(disp, billed, mp=[{'patient_code': '11', 'patient_id': 7, 'national_id_raw': ''}], pt=[{'id': 7, 'national_id': N2}], runs=[{'id': 1, 'status': 'requested'}])
        st = R.run(db); f = db.t['pha_findings']
        self.assertEqual([(x['national_id'], x['med_key'], x['unbilled_value']) for x in f], [(N1, 'CARBOPLATIN', 500.0)])        # June is unbilled; N2 has no SF billing so is out of scope
        self.assertEqual(st['unidentified_lines'], 1); self.assertEqual(st['billed_unmapped_lines'], 1); self.assertEqual(db.t['pha_runs'][0]['status'], 'done')
        self.assertEqual(len(db.t['pha_events']), 1); self.assertEqual(db.t['pha_events'][0]['disp_date'], '2026-06-01')
        f[0].update(status='justified', note='ok'); db.t['pha_runs'].append({'id': 2, 'status': 'requested'}); R.run(db)
        self.assertEqual((f[0]['status'], f[0]['note']), ('justified', 'ok'))                                                    # reviewer's decision is never overwritten
    def test_bconnect_code_and_missing_unique_name(self):
        disp = [D(1, '20', '0', 'CARBOPLATIN 150MG', '2026-05-01', 500), dict(D(2, '20', '0', None, '2026-05-01', 900), unique_name=None)]
        billed = [L('b', N1, 'Zofran', '2026-05-03', 10)]
        db = Fake(disp, billed, pt=[{'id': 9, 'national_id': N1, 'bconnect_id': '20'}], runs=[{'id': 1, 'status': 'requested'}])
        st = R.run(db)
        self.assertEqual([(x['national_id'], x['med_key']) for x in db.t['pha_findings']], [(N1, 'CARBOPLATIN')])      # code 20 found through patients.bconnect_id; the nameless row makes no 'NAN' finding
        self.assertEqual(st['no_unique_name_lines'], 1)
    def test_manual_mapping_is_used(self):
        disp = [D(1, '10', N1, 'DOXORUBICIN 50MG', '2026-05-01', 400)]; billed = [L('a', N1, 'Adricin 50', '2026-05-02', 400), L('b', N1, 'x', '2026-05-02', 1)]
        db = Fake(disp, billed, runs=[{'id': 1, 'status': 'requested'}], manual=[{'item_name': 'Adricin 50', 'med_key': 'DOXORUBICIN', 'source': 'manual'}]); R.run(db); self.assertEqual(db.t['pha_findings'], [])
    def test_empty_inputs_never_wipe_findings(self):
        db = Fake([D(1, '10', N1, 'X DRUG', '2026-05-01', 500)], [], runs=[{'id': 1, 'status': 'requested'}]); db.t['pha_findings'].append({'national_id': N1, 'med_key': 'X', 'active': True})
        with self.assertRaises(RuntimeError): R.run(db)
        self.assertTrue(db.t['pha_findings'][0]['active']); self.assertEqual(db.t['pha_runs'][0]['status'], 'error')
    def test_fresh_running_run_blocks_a_second_one(self):
        now = dt.datetime.utcnow().isoformat(); self.assertIsNone(R.run(Fake([], [], runs=[{'id': 1, 'status': 'running', 'started_at': now}])))
    def test_poll_without_request_skips_when_a_fresh_run_exists(self):
        db = Fake([D(1, '10', N1, 'X DRUG', '2026-05-01', 500)], [L('a', N1, 'y', '2026-05-01', 1)], runs=[{'id': 1, 'status': 'done', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z'}])
        self.assertIsNone(R.run(db, 'schedule')); self.assertEqual(len(db.t['pha_runs']), 1)
if __name__ == '__main__': unittest.main()
