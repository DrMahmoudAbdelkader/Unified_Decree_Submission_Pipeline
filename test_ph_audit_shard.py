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
    sql_function = True                       # False = the migration pha_plan_facts.sql was not run yet
    def rpc(s, fn, body=None):
        """what supabase/pha_plan_facts.sql returns"""
        if fn != 'pha_plan_facts' or not s.sql_function: raise R.ApiError('POST rpc/pha_plan_facts -> HTTP 404: {"code":"PGRST202","message":"Could not find the function"}')
        d, pairs = s.t['pha_dispensings'], {}
        for r in d:
            k = (r.get('national_id') or None, (r.get('patient_code') or '').strip() or None); pairs[k] = pairs.get(k, 0) + 1
        dates = sorted(r['disp_date'] for r in d)
        return {'pairs': [[n, c, k] for (n, c), k in pairs.items()], 'names': sorted({r['unique_name'] for r in d if r.get('unique_name') is not None}), 'd0': dates[0] if dates else None, 'd1': dates[-1] if dates else None,
                'lines': len(d), 'sf': sorted({re.sub(r'\\D', '', str(r['patient_id'])) for r in s.t['audit_sf_receipts'] if r.get('patient_id') and not r.get('removed_at')} - {''})}
    def get_all(s, path, keyset=None, page=1000):
        s.reads = getattr(s, 'reads', []) + [path.partition('?')[0]]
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

ITEMS = [{'item_name': 'Carboplatin 450mg'}, {'item_name': 'Cisplatin 50mg'}]      # the billed item list a first single-job run leaves behind
def seeded(w, **kw):
    db = Db(**w); db.t['pha_billed_item_stats'] = copy.deepcopy(ITEMS)
    for k, v in kw.items(): setattr(db, k, v)
    return db

def plans(db):
    """the saved plan of every shard (what the shard jobs will read)"""
    return [(r['shard'], r['plan']['nids'], r['plan']['codes'], r['plan']['sf'], r['plan']['context']) for r in sorted(db.t['pha_shard_io'], key=lambda r: r['shard'])]

class Plan(unittest.TestCase):
    def test_plan_does_not_read_a_single_dispensing_line_when_the_aggregate_exists(self):
        db = seeded(world(), reads=[]); rid, n = S.plan(db, 4, log=lambda *a: None)
        self.assertEqual(n, 4); self.assertNotIn('pha_dispensings', db.reads)          # THE point: 775 pages of lines are never downloaded by the plan
    def test_plan_audits_patients_known_only_from_the_ledger_or_the_hand_list(self):
        # the SQL aggregate (registry + billed drug lines) does not know them; the plan must still hand them to the shards
        db = seeded(world(), reads=[]); extra = '29008080808088'
        db.t['pha_scope_ids'] = [{'national_id': extra}]
        f = S.plan_facts(db, log=lambda *a: None)
        self.assertEqual(f['mode'], 'aggregate'); self.assertIn(extra, f['sf'])
    def test_without_the_sql_function_the_plan_still_works_and_is_identical(self):
        a = seeded(world()); S.plan(a, 4, log=lambda *x: None)
        b = seeded(copy.deepcopy(world()), sql_function=False, reads=[]); S.plan(b, 4, log=lambda *x: None)
        self.assertIn('pha_dispensings', b.reads); self.assertEqual(plans(a), plans(b))
    def test_lines_without_a_unique_name_never_break_the_plan(self):
        # REGRESSION (production, TypeError: '<' not supported between 'float' and 'str'): a missing medication key became NaN, and NaN is truthy
        w = world(); w['pha_dispensings'] += [dict(w['pha_dispensings'][0], id=900, unique_name=None), dict(w['pha_dispensings'][0], id=901, unique_name=''), dict(w['pha_dispensings'][0], id=902, unique_name='500 MG')]
        for mode in (True, False):
            db = seeded(copy.deepcopy(w), sql_function=mode); rid, n = S.plan(db, 3, log=lambda *x: None)
            self.assertEqual(n, 3); keys = plans(db)[0][4]['keys']; self.assertTrue(all(isinstance(k, str) for k in keys)); self.assertEqual(keys, ['CARBOPLATIN', 'CISPLATIN'])
    def test_shards_are_even_and_every_patient_is_in_exactly_one(self):
        db = seeded(world()); S.plan(db, 5, log=lambda *x: None); p = plans(db); every = [n for _, nids, *_ in p for n in nids]
        self.assertEqual(len(every), len(set(every))); self.assertEqual(len(every), 12)                       # the 12 patients; the late bill belongs to nobody who was dispensed to or holds a receipt
        sizes = [len(x[1]) for x in p]; self.assertLessEqual(max(sizes) - min(sizes), 1)
    def test_sharded_run_with_nameless_lines_equals_the_single_run(self):
        w = world(); w['pha_dispensings'].append(dict(w['pha_dispensings'][0], id=900, unique_name=None)); one = Db(**copy.deepcopy(w)); R.run(one, log=lambda *a: None)
        many = Db(**copy.deepcopy(w)); many.t['pha_billed_item_stats'] = copy.deepcopy(one.t['pha_billed_item_stats']); sharded(many, 4); self.assertEqual(view(many), view(one))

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
