import unittest, os, re, json, copy
from urllib.parse import unquote
import ph_audit_run as R
import ph_audit_shard as S
os.environ['GITHUB_STEP_SUMMARY'] = os.devnull
KEY = {'pha_findings': ('national_id', 'med_key'), 'pha_pair_state': ('national_id', 'med_key'), 'pha_billed_item_stats': ('item_name',), 'pha_billed_item_map': ('item_name',),
       'pha_med_keys': ('med_key',), 'pha_shard_io': ('run_id', 'shard')}

class Db:
    """in-memory REST layer that honours the filters the sharded run depends on"""
    def __init__(s, **t):
        s.t = {n: [] for n in list(KEY) + ['pha_runs', 'pha_events', 'pha_coverage', 'pha_patients', 'pha_item_summary', 'pha_month_summary', 'audit_sf_receipts', 'pharmacy_patient_code_mapping', 'patients']}
        s.t.update(t)
    def match(s, r, f):
        m = re.search(r'(?:^|&)or=\(run_id\.is\.null,run_id\.neq\.(\d+)\)', f)
        if m and str(r.get('run_id')) == m.group(1): return False
        for k, op, v in re.findall(r'(?:^|&)(\w+)=(eq|neq|in|not\.is|gte|lte)\.([^&]*)', f):
            if k == 'select': continue
            v = unquote(v); x = r.get(k)
            if op == 'eq' and str(x).lower() != v.lower(): return False
            if op == 'neq' and str(x) == v: return False
            if op == 'in' and str(x) not in re.findall(r'"([^"]*)"', v): return False
            if op == 'gte' and str(x) < v: return False
            if op == 'lte' and str(x) > v: return False
        return True
    def get_all(s, path, keyset=None, page=1000):
        tb, _, f = path.partition('?'); rows = [r for r in s.t[tb] if s.match(r, f)]
        if tb == 'pha_runs': rows = sorted(rows, key=lambda r: -r['id'])[:1]
        if 'order=service_date.desc' in f: rows = sorted(rows, key=lambda r: r['service_date'], reverse=True)[:1]
        return json.loads(json.dumps(rows))
    def schema(s): return None
    def first(s, path): return s.get_all(path)[:1]
    def post(s, tb, rows, on_conflict=None, batch=1000):
        for r in json.loads(R.wire(rows)):
            if tb == 'pha_runs': r['id'] = len(s.t[tb]) + 1
            old = next((o for o in s.t[tb] if on_conflict and all(o.get(k) == r.get(k) for k in KEY[tb])), None)
            if old: old.update(r)
            else: s.t[tb].append(r)
    def patch(s, tb, f, body):
        for r in s.t[tb]:
            if s.match(r, f): r.update(json.loads(R.wire(body)))
    def delete(s, tb, f): s.t[tb] = [r for r in s.t[tb] if not (f.endswith('not.is.null') or s.match(r, f))]

def world():
    disp, billed, receipts = [], [], []
    for p in range(12):
        nid = f'2900101{p:07d}'; receipts.append({'patient_id': nid, 'removed_at': None})
        for m in (3, 4, 5):
            disp.append({'id': len(disp) + 1, 'patient_code': str(100 + p), 'national_id': nid if p % 3 else '0', 'patient_name': f'N{p}', 'unique_name': 'CARBOPLATIN 150MG' if p % 2 else 'CISPLATIN 50MG',
                         'quantity': 1, 'disp_date': f'2026-0{m}-01', 'pharmacy': 'Daycare', 'total': 500})
            if (p + m) % 4:
                billed.append({'line_key': f'k{p}{m}', 'piece_no': 0, 'patient_id': nid, 'receipt_id': 'r', 'cat': 'drug', 'removed_at': None, 'item_name': 'Carboplatin 450mg' if p % 2 else 'Cisplatin vial',
                               'service_date': f'2026-0{m}-02', 'value': 500, 'line_value': 500, 'quantity': 1})
    billed.append({**billed[0], 'line_key': 'late', 'patient_id': '29009999999999', 'service_date': '2026-07-10'})
    pt = [{'id': p, 'national_id': f'2900101{p:07d}', 'bconnect_id': str(100 + p), 'financial_state': 'State'} for p in range(12)]
    return dict(pha_dispensings=disp, audit_sf_service_lines=billed, audit_sf_receipts=receipts, patients=pt, pha_runs=[{'id': 1, 'status': 'requested'}])

def sharded(db, n):
    q = lambda *a: None
    rid, count = S.plan(db, n, log=q)
    for i in range(count): S.shard(db, rid, i, log=q)
    return S.finish(db, rid, log=q)

def view(db):
    f = sorted((r['national_id'], r['med_key'], r['outcome'], r['unbilled_value'], r['review_value'], json.dumps(r['detail'], sort_keys=True)) for r in db.t['pha_findings'] if r['active'])
    drop = lambda rows: sorted(json.dumps(json.loads(json.dumps(r), parse_int=float), sort_keys=True) for r in rows)      # 1000 and 1000.0 are the same number
    return f, drop(db.t['pha_patients']), drop(db.t['pha_item_summary']), drop(db.t['pha_month_summary']), drop(db.t['pha_coverage']), drop(db.t['pha_events'])

class Shards(unittest.TestCase):
    def test_sharded_run_equals_the_single_run(self):
        one = Db(**world()); R.run(one, log=lambda *a: None)
        many = Db(**copy.deepcopy(world())); many.t['pha_billed_item_stats'] = copy.deepcopy(one.t['pha_billed_item_stats'])
        st = sharded(many, 5)
        self.assertEqual(st['shards'], 5); self.assertTrue(view(one)[0])
        self.assertEqual(view(many), view(one)); self.assertEqual(many.t['pha_runs'][0]['status'], 'done'); self.assertEqual(many.t['pha_shard_io'], [])
        # a second run changes nothing; a new claim clears the finding it explains
        many.t['pha_runs'].append({'id': 2, 'status': 'requested'}); self.assertEqual(sharded(many, 5)['changes']['changed'], 0)
    def test_a_missing_shard_leaves_the_summaries_alone(self):
        db = Db(**world()); db.t['pha_billed_item_stats'] = [{'item_name': 'Cisplatin vial'}]; db.t['pha_patients'] = [{'pat_key': 'old'}]
        rid, n = S.plan(db, 3, log=lambda *a: None); S.shard(db, rid, 0, log=lambda *a: None)
        with self.assertRaises(RuntimeError): S.finish(db, rid, log=lambda *a: None)
        self.assertEqual(db.t['pha_patients'], [{'pat_key': 'old'}]); self.assertEqual(db.t['pha_runs'][0]['status'], 'error')
    def test_no_national_id_in_error_texts(self):
        self.assertNotIn('29001010000001', R.private('GET x?patient_id=in.("29001010000001") -> HTTP 500'))
if __name__ == '__main__': unittest.main()
