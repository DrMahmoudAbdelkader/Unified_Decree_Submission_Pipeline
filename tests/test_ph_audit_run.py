import unittest, unittest.mock, json, datetime as dt
import numpy as np
import pandas as pd
import os
import ph_audit_run as R
os.environ['GITHUB_STEP_SUMMARY'] = os.devnull       # the workflow runs these tests: their fake patients must not appear on the run page

class Fake:
    """in-memory stand-in for the REST layer"""
    def __init__(s, disp, billed, mp=(), pt=(), runs=None, manual=(), scope=(), receipts=()):
        s.t = {'pha_dispensings': list(disp), 'audit_sf_service_lines': list(billed), 'pharmacy_patient_code_mapping': list(mp), 'patients': list(pt), 'pha_runs': list(runs or []),
               'pha_billed_item_map': list(manual), 'pha_findings': [], 'pha_events': [], 'pha_med_keys': [],
               'pha_category_scope': list(scope), 'audit_sf_receipts': list(receipts), 'pha_billed_item_stats': [], 'pha_coverage': [], 'pha_patients': [], 'pha_item_summary': [], 'pha_month_summary': []}; s.log = []; s.sch = None
    def get_all(s, path, keyset=None, page=1000):
        tb = path.split('?')[0]; rows = s.t[tb]
        if tb == 'pha_runs': return sorted(rows, key=lambda r: -r['id'])[:1]
        if tb == 'audit_sf_service_lines':
            import re; a, b = re.search(r'service_date=gte\.([\d-]+)', path).group(1), re.search(r'service_date=lte\.([\d-]+)', path).group(1); return [r for r in rows if a <= r['service_date'] <= b]
        return rows
    def schema(s): return s.sch
    def post(s, table, rows, on_conflict=None, batch=1000):
        rows = json.loads(R.wire(rows))        # exactly what goes over the wire: NaN must already be null, or this raises (as PostgREST answered 400)
        if table == 'pha_runs': rows = [{**r, 'id': len(s.t['pha_runs']) + 1} for r in rows]
        if on_conflict and table in ('pha_category_scope', 'pha_billed_item_stats'):
            ks = on_conflict.split(',')
            for r in rows:
                old = next((o for o in s.t[table] if all(o[k] == r[k] for k in ks)), None)
                if old: old.update(r)
                else: s.t[table].append(dict(r))
        elif on_conflict and table == 'pha_findings':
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
    def delete(s, table, filt):
        if table in ('pha_events', 'pha_coverage', 'pha_patients', 'pha_item_summary', 'pha_month_summary'): s.t[table] = []

def D(i, code, nid, unique, date, total, ph='Daycare'): return {'id': i, 'patient_code': code, 'national_id': nid, 'patient_name': 'P' + code, 'unique_name': unique, 'quantity': 1, 'disp_date': date, 'pharmacy': ph, 'total': total}
def L(k, nid, item, date, v): return {'line_key': k, 'piece_no': 0, 'patient_id': nid, 'item_name': item, 'service_date': date, 'value': v, 'quantity': 1, 'line_value': v}
N1, N2 = '29001010101011', '29002020202022'

class Run(unittest.TestCase):
    def test_end_to_end_findings_mapping_and_review_marks_survive(self):
        disp = [D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), D(2, '10', N1, 'CARBOPLATIN 150MG', '2026-06-01', 500), D(3, '11', '0', 'TRAMADOL 50MG', '2026-05-01', 90),
                D(4, '12', '0', 'PACLITAXEL', '2026-05-01', 300)]
        billed = [L('a', N1, 'Carboplatin 450mg vial', '2026-05-03', 500), L('b', N1, 'Zofran', '2026-08-10', 10)]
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
    def test_state_fund_patient_is_anyone_with_a_receipt(self):
        N3, N4 = '29003030303033', '29004040404044'
        pt = [{'id': 1, 'national_id': N1, 'financial_state': 'علاج على نفقة الدولة'}, {'id': 2, 'national_id': N2, 'financial_state': 'علاج على نفقة الدولة'},
              {'id': 3, 'national_id': N3, 'financial_state': 'خاص'}, {'id': 4, 'national_id': N4, 'financial_state': 'نفقة الدولة'}]     # N4: the NAME says State Fund, but it has no receipt
        disp = [D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), D(2, '11', N2, 'CARBOPLATIN 150MG', '2026-05-01', 500),     # N2: has receipts but NO drug billed -> still tested
                D(3, '12', N3, 'CARBOPLATIN 150MG', '2026-05-01', 400, 'Outpatient'), D(4, '13', N4, 'CARBOPLATIN 150MG', '2026-05-01', 400), D(5, '14', '0', 'CARBOPLATIN 150MG', '2026-05-01', 50)]
        billed = [L('a', N1, 'Carboplatin 450mg vial', '2026-05-03', 100), L('c', N1, 'Zofran', '2026-07-10', 10)]
        receipts = [{'patient_id': N1, 'removed_at': None}, {'patient_id': N2, 'removed_at': None}, {'patient_id': N2 + '', 'removed_at': None}, {'patient_id': None}]
        db = Fake(disp, billed, pt=pt, receipts=receipts, runs=[{'id': 1, 'status': 'requested'}])
        st = R.run(db); f = {x['national_id']: x for x in db.t['pha_findings']}
        self.assertEqual(sorted(f), [N1, N2]); self.assertEqual((f[N2]['unbilled_value'], f[N2]['review_value']), (0.0, 500.0)); self.assertEqual((f[N1]['outcome'], f[N1]['value_gap'], f[N1]['unbilled_value']), ('value_diff', 400.0, 0.0))
        self.assertEqual((f[N2]['billed_lines'], f[N2]['dispensed_lines']), (0, 1)); self.assertEqual(f[N1]['last_billed_date'], '2026-05-03')
        self.assertEqual(st['out_of_scope_patients'], 2); self.assertEqual(st['dispensed_non_sf_value'], 800.0); self.assertEqual(st['sf_patients_without_drug_billing'], 1); self.assertEqual(st['sf_patients_known'], 2)
        cov = {(c['category'], c['status']): c for c in db.t['pha_coverage']}
        self.assertEqual(cov[('خاص', 'out_of_scope')]['value'], 400.0); self.assertEqual(cov[('نفقة الدولة', 'out_of_scope')]['patients'], 1)      # category is information only
        self.assertIn(('غير معرّف الهوية', 'unidentified'), cov); self.assertEqual(cov[('علاج على نفقة الدولة', 'audited')]['patients'], 2)
        self.assertEqual(db.t['pha_category_scope'], [])                                                                                        # nothing is written to the old switches table
        pats = {x['national_id']: x for x in db.t['pha_patients'] if x['national_id']}
        self.assertEqual((pats[N2]['scope'], pats[N2]['review_value'], pats[N2]['findings']), ('audited', 500.0, 1)); self.assertEqual((pats[N3]['scope'], pats[N4]['scope']), ('out_of_scope', 'out_of_scope'))
        self.assertEqual(pats[N1]['billed_value'], 100.0)
        self.assertEqual(db.t['pha_item_summary'][0]['med_key'], 'CARBOPLATIN'); self.assertEqual(db.t['pha_item_summary'][0]['findings'], 2)
        mo = [m for m in db.t['pha_month_summary'] if m['status'] == 'audited']; self.assertEqual(sum(m['review'] for m in mo), 500.0); self.assertEqual(mo[0]['month'], '2026-05-01')
        # a receipt for N3 appears later (next sync): the next run tests the patient - no switch to flip
        db.t['audit_sf_receipts'].append({'patient_id': N3, 'removed_at': None}); db.t['pha_runs'].append({'id': 2, 'status': 'requested'}); R.run(db)
        self.assertIn(N3, {x['national_id'] for x in db.t['pha_findings']}); self.assertNotIn(N4, {x['national_id'] for x in db.t['pha_findings']})
    def test_without_any_receipt_nothing_is_flagged_and_findings_are_kept(self):
        db = Fake([D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500)], [L('a', N2, 'Carboplatin 450mg vial', '2026-05-03', 100)], runs=[{'id': 1, 'status': 'requested'}])
        db.t['pha_findings'].append({'national_id': N1, 'med_key': 'X', 'active': True})
        with self.assertRaises(RuntimeError) as c: R.run(db)                                     # N1 has neither a receipt nor a billed drug line: no one is in scope
        self.assertIn('State Fund', str(c.exception)); self.assertTrue(db.t['pha_findings'][0]['active'])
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
    def test_missing_patient_code_pharmacy_and_quantity_never_break_the_payload(self):
        # REGRESSION (first production run, HTTP 400 'Empty or invalid json'): a patient identified by national id has no pharmacy patient code -> NaN -> invalid JSON
        disp = [dict(D(1, '0', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), patient_code=None, pharmacy=None, quantity=None), D(2, '10', N1, 'CARBOPLATIN 150MG', '2026-06-01', 500)]
        billed = [L('b', N1, 'Zofran', '2026-05-03', 10)]
        db = Fake(disp, billed, runs=[{'id': 1, 'status': 'requested'}]); db.t['audit_sf_service_lines'].append(L('c', N1, 'Carboplatin 450mg vial', '2026-04-01', 1))
        R.run(db); f = db.t['pha_findings']
        self.assertEqual(len(f), 1); self.assertEqual(db.t['pha_runs'][0]['status'], 'done')
        only_null = Fake([dict(D(1, '0', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), patient_code=None)], [L('c', N1, 'Carboplatin 450mg vial', '2026-04-01', 1)], runs=[{'id': 1, 'status': 'requested'}])
        R.run(only_null); self.assertIsNone(only_null.t['pha_findings'][0]['patient_code'])                  # null, not the text 'nan' and not a crash
    def test_wire_never_emits_nan_or_numpy(self):
        out = R.wire([{'a': float('nan'), 'b': np.int64(3), 'c': pd.NaT, 'd': np.float64('inf'), 'e': pd.NA, 'f': np.float32(1.5), 'g': pd.Timestamp('2026-05-01')}])
        self.assertEqual(json.loads(out), [{'a': None, 'b': 3, 'c': None, 'd': None, 'e': None, 'f': 1.5, 'g': '2026-05-01T00:00:00'}]); self.assertNotIn('NaN', out)
    def test_http_error_carries_the_server_explanation(self):
        class Resp:  status_code = 400; text = '{"code":"PGRST204","message":"Could not find the \'pharmacies\' column of \'pha_findings\'"}'
        class Rq:
            ConnectionError = Timeout = OSError
            def request(self, *a, **k): return Resp()
        r = R.Rest.__new__(R.Rest); r.rq, r.url, r.H = Rq(), 'http://x/rest/v1', {}
        with self.assertRaises(R.ApiError) as c: r.post('pha_findings', [{'a': 1}], on_conflict='national_id,med_key')
        self.assertIn('PGRST204', str(c.exception)); self.assertIn('pha_findings', str(c.exception))
    def test_schema_mismatch_is_reported_whole_before_any_work(self):
        db = Fake([D(1, '10', N1, 'X DRUG', '2026-05-01', 500)], [L('a', N1, 'y', '2026-05-01', 1)], runs=[{'id': 1, 'status': 'requested'}])
        db.sch = {t: set(c.split()) for t, c in R.EXPECT.items()}; db.sch['pha_findings'] -= {'pharmacies', 'billed_value'}; del db.sch['pha_events']
        with self.assertRaises(RuntimeError) as c: R.run(db)
        m = str(c.exception); self.assertIn('pharmacies', m); self.assertIn('billed_value', m); self.assertIn('pha_events', m)         # every gap in ONE message
        self.assertEqual(db.t['pha_runs'][0]['status'], 'error'); self.assertEqual(db.t['pha_findings'], [])
        db.sch = {t: set(c.split()) for t, c in R.EXPECT.items()}; db.t['pha_runs'].append({'id': 2, 'status': 'requested'}); R.run(db)    # complete schema -> runs
    def test_ledger_is_read_with_a_cursor_and_a_504_shrinks_the_page(self):
        data = [L(f'k{i:04d}', N1, 'y', '2026-05-01', 1) for i in range(600)]; seen = []
        class Db(R.Rest):
            def __init__(s): pass
            def _do(s, m, path, **kw):
                lim = int(path.split('limit=')[1].split('&')[0]); seen.append(path)
                if lim > 250: raise R.ApiError('GET x -> HTTP 504: upstream request timeout')
                start = 0 if 'or=(' not in path else int(path.split('line_key.gt.%22k')[1][:4]) + 1
                class Resp:
                    def json(_): return data[start:start + lim]
                return Resp()
        rows = Db().get_all('audit_sf_service_lines?select=line_key', keyset=R.LINE_KEY)
        self.assertEqual([r['line_key'] for r in rows], [r['line_key'] for r in data]); self.assertNotIn('offset=', ''.join(seen))
    def test_original_error_survives_a_dead_database(self):
        class Db(Fake):
            def patch(s, table, filt, body):
                if body.get('status') == 'error': raise R.ApiError('PATCH -> HTTP 504')
                super().patch(table, filt, body)
        db = Db([], [], runs=[{'id': 1, 'status': 'requested'}])
        with self.assertRaises(RuntimeError) as c: R.run(db, log=lambda *a: None)
        self.assertIn('no dispensing lines', str(c.exception))
    def test_sample_mode_reads_and_never_writes(self):
        db = Fake([D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500)], [L('a', N1, 'Zofran', '2026-05-03', 10)], runs=[{'id': 1, 'status': 'requested'}])
        class Resp:
            def __init__(s, x): s.x = x
            def json(s): return s.x
        db._do = lambda m, path: Resp([{'national_id': N1}] if path.startswith('pha_disp') else [{'patient_id': N1, 'line_key': 'a', 'piece_no': 0, 'service_date': '2026-05-03'}])
        before = json.dumps(db.t); st = R.run(R.Sample(db, 5, log=lambda *a: None), 'test', log=lambda *a: None)
        self.assertEqual(st['findings'], 1); self.assertEqual(json.dumps(db.t), before)
    def test_single_runner_closes_a_dead_running_row(self):
        now = dt.datetime.utcnow().isoformat()
        db = Fake([D(1, '10', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500)], [L('a', N1, 'Zofran', '2026-05-03', 10)], runs=[{'id': 1, 'status': 'running', 'started_at': now}])
        with unittest.mock.patch.dict('os.environ', {'PHA_SINGLE': '1'}): self.assertIsNotNone(R.run(db, 'workflow_dispatch', log=lambda *a: None))
        self.assertEqual([r['status'] for r in db.t['pha_runs']], ['error', 'done'])
    def test_report_shows_findings_and_hides_identity_on_a_public_page(self):
        import os, tempfile
        db = Fake([D(1, '98765', N1, 'CARBOPLATIN 150MG', '2026-05-01', 500)], [L('a', N1, 'Zofran', '2026-05-03', 10)], runs=[{'id': 1, 'status': 'requested'}])
        class Resp:
            def __init__(s, x): s.x = x
            def json(s): return s.x
        db._do = lambda m, path: Resp([{'national_id': N1}] if path.startswith('pha_disp') else [{'patient_id': N1, 'line_key': 'a', 'piece_no': 0, 'service_date': '2026-05-03'}])
        for show in ('false', 'true'):
            f = os.path.join(tempfile.mkdtemp(), 's.md')
            with unittest.mock.patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': f, 'GITHUB_ACTIONS': 'true', 'PHA_SHOW_IDS': show}): R.run(R.Sample(db, 5, log=lambda *a: None), 'test', log=lambda *a: None)
            text = open(f, encoding='utf-8').read()
            self.assertIn('CARBOPLATIN', text); self.assertIn('2026-05-01', text); self.assertIn('New: **1**', text)
            self.assertEqual((N1 in text, 'P98765' in text, '98765' in text), (show == 'true',) * 3)
class ScopeSources(unittest.TestCase):
    """State Fund patients also come from the ledger (any line, any date) and from the hand-listed ids - not only from the receipts registry"""
    N1, N2, N3, N4 = '29001010101011', '29002020202022', '29003030303033', '29004040404044'
    def make(self, rpc=True, listed=True):
        class F2(Fake):
            def rpc(s, fn, body=None):
                if not rpc: raise RuntimeError('function missing')
                return [self_.N2]                 # a patient with ledger lines but no registry row and no drug line in the window
        self_ = self
        db = F2([D(1, '10', self.N1, 'CARBOPLATIN 150MG', '2026-05-01', 500), D(2, '11', self.N2, 'CARBOPLATIN 150MG', '2026-05-01', 300),
                 D(3, '12', self.N3, 'CARBOPLATIN 150MG', '2026-05-01', 200), D(4, '13', self.N4, 'CARBOPLATIN 150MG', '2026-05-01', 100)],
                [L('a', self.N1, 'Carboplatin 450mg vial', '2026-05-03', 100)], pt=[], receipts=[], runs=[{'id': 1, 'status': 'requested'}])
        if listed: db.t['pha_scope_ids'] = [{'national_id': self.N3}]
        return db
    def test_ledger_and_listed_patients_are_audited(self):
        db = self.make(); st = R.run(db)
        f = sorted(x['national_id'] for x in db.t['pha_findings'])
        self.assertEqual(f, [self.N1, self.N2, self.N3])                       # N1 billed drug, N2 via ledger rpc, N3 via the hand list; N4 stays out of scope
        self.assertEqual((st['out_of_scope_patients'], st['dispensed_non_sf_value']), (1, 100.0))
    def test_missing_sources_only_warn(self):
        logs = []; db = self.make(rpc=False, listed=False); sf = R.load_sf_patients(db, log=logs.append)
        self.assertEqual(sf, set()); self.assertTrue(any('WARNING' in x for x in logs))
        st = R.run(self.make(rpc=False, listed=False)); self.assertEqual(st['out_of_scope_patients'], 3)      # as before: only the billed drug line recognises N1

if __name__ == '__main__': unittest.main()
