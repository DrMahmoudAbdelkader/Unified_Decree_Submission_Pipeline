import re, tempfile, unittest
from unittest import mock
import rbrm_reprice_run as W
R = W.R


class DB:
    """in-memory PostgREST stand-in: eq / neq / in.(..) filters, order, limit, offset"""
    def __init__(s, **t): s.t = {'rbrm_reprice_lines': [], **t}
    def rows(s, path):
        name, _, q = path.partition('?'); out = list(s.t[name]); lim, off = None, 0
        for part in q.split('&'):
            k, _, v = part.partition('=')
            if k == 'limit': lim = int(v); continue
            if k == 'offset': off = int(v); continue
            if k in ('select', 'order'): continue
            op, _, val = v.partition('.')
            if op == 'eq': out = [r for r in out if str(r.get(k)).lower() == val.lower()]
            elif op == 'neq': out = [r for r in out if str(r.get(k)) != val]
            elif op == 'in': out = [r for r in out if str(r.get(k)) in val.strip('()').split(',')]
        if name == 'rbrm_reprice_bills': out.sort(key=lambda r: r['id'])
        out = out[off:]
        return name, (out if lim is None else out[:lim])
    def get(s, p): return [dict(r) for r in s.rows(p)[1]]
    def get_all(s, path, page=1000):
        rows = []
        while True:
            part = s.get(f'{path}&limit={page}&offset={len(rows)}'); rows += part
            if len(part) < page: return rows
    def patch(s, p, b):
        name, _, q = p.partition('?')
        for r in s.t[name]:
            if r in s.rows(p)[1]: r.update(b)
    def post(s, p, rows): s.t[p] += rows
    def delete(s, p):
        name, gone = s.rows(p); s.t[name] = [r for r in s.t[name] if r not in gone]


def world(n, mode='preview', per_receipt=1, status='QUEUED'):
    """n bills (receipt 1..n, each repeated per_receipt times) of run 1"""
    bills, jobs, lines, k = [], [], [], 0
    for rid in range(1, n + 1):
        bills.append({'receipt_id': str(rid), 'state': 'OUTSTANDING', 'national_id': '', 'site': {'registered_at': '2026-03-05T10:00:00', 'value': '300'}})
        lines.append({'receipt_id': str(rid), 'line_no': 1, 'qty': 2, 'unit_2023': 150, 'price_2017': 50, 'item_name': 'CBC', 'service_code': '1', 'dispensing_date': '2026-03-01'})
        for _ in range(per_receipt):
            k += 1; jobs.append({'id': k, 'run_id': 1, 'status': status, 'receipt_id': str(rid), 'decree_number': '5', 'apply_requested': mode == 'apply'})
    return DB(rbrm_reprice_runs=[{'id': 1, 'mode': mode, 'status': 'requested'}], rbrm_reprice_bills=jobs, rbrm_bills=bills, rbrm_lines=lines)


class Split(unittest.TestCase):
    def ids(self, shards): return [int(i) for s in shards for i in s['ids'].split(',')]

    def test_500_bills_become_20_sessions_of_25(self):
        shards = W.split([{'id': i, 'receipt_id': str(i)} for i in range(1, 501)])
        self.assertEqual((len(shards), {len(s['ids'].split(',')) for s in shards}), (20, {25}))
        self.assertEqual(sorted(self.ids(shards)), list(range(1, 501)))           # every bill once, none lost

    def test_never_more_than_max_shards_and_small_runs_stay_small(self):
        self.assertEqual(len(W.split([{'id': i, 'receipt_id': str(i)} for i in range(1, 2001)])), 20)
        self.assertEqual(len(W.split([{'id': i, 'receipt_id': str(i)} for i in range(1, 6)], chunk=10)), 1)
        self.assertEqual(len(W.split([{'id': i, 'receipt_id': str(i)} for i in range(1, 101)], chunk=10)), 10)

    def test_bills_of_one_receipt_never_split_across_sessions(self):
        jobs = [{'id': i, 'receipt_id': str(i // 3)} for i in range(1, 91)]      # 3 bills per receipt
        shards = W.split(jobs, chunk=10)
        where = {}
        for s in shards:
            for i in s['ids'].split(','): where.setdefault(str(int(i) // 3), set()).add(s['n'])
        self.assertTrue(all(len(v) == 1 for v in where.values()))
        self.assertEqual(sorted(self.ids(shards)), list(range(1, 91)))

    def test_account_slots_rotate(self):
        shards = W.split([{'id': i, 'receipt_id': str(i)} for i in range(1, 101)], chunk=10, accounts=4)
        self.assertEqual([s['slot'] for s in shards][:6], [1, 2, 3, 4, 1, 2])


class Parallel(unittest.TestCase):
    def setUp(self):
        self.cost = {}
        def page(d, r): return [R.SiteRow(r, 'CBC', '2', self.cost.setdefault(r, 300.0), '2026-03-01')]
        def edit(d, r, m):
            if not R.DRY_RUN: self.cost[r] = m.item.new_total
            return True, 'ok', ''
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.multiple(R, BASE_DIR=self.tmp.name, SHARED_DIR=self.tmp.name, LEARNED_FILE=self.tmp.name + '/l', login=lambda: True, fetch_bill_page=page,
                                     fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (self.cost[r], 2))
        self.p.start()
    def tearDown(self): self.p.stop(); self.tmp.cleanup()

    def test_plan_then_all_shards_then_finalize_preview(self):
        db = world(60)
        shards = W.plan(db, 1, chunk=10, max_shards=20)
        self.assertEqual((len(shards), db.t['rbrm_reprice_runs'][0]['status'], db.t['rbrm_reprice_runs'][0]['total']), (6, 'running', 60))
        for s in shards: W.run_shard(db, 1, s['ids'].split(','), tick=0)
        self.assertEqual(W.finalize(db, 1), 'done')
        run = db.t['rbrm_reprice_runs'][0]
        self.assertEqual((run['status'], run['processed'], run['stats']), ('done', 60, {'PREVIEWED': 60}))
        self.assertEqual(len(db.t['rbrm_reprice_lines']), 60)                       # every bill exactly once
        self.assertEqual(sorted({l['bill_id'] for l in db.t['rbrm_reprice_lines']}), list(range(1, 61)))
        self.assertTrue(all(v == 300.0 for v in self.cost.values()))               # a preview changes nothing

    def test_apply_run_takes_only_confirmed_previewed_bills(self):
        db = world(8, mode='apply', status='PREVIEWED')
        for j in db.t['rbrm_reprice_bills'][:3]: j['apply_requested'] = False           # not confirmed by the user
        for j in db.t['rbrm_reprice_bills']:
            j['preview'] = {'lines': [{'line': j['receipt_id'], 'name': 'CBC', 'qty': '2', 'cost': 300.0, 'date': '2026-03-01'}]}
        shards = W.plan(db, 1, chunk=2)
        self.assertEqual(sorted(int(i) for s in shards for i in s['ids'].split(',')), [4, 5, 6, 7, 8])
        for s in shards: W.run_shard(db, 1, s['ids'].split(','), tick=0)
        self.assertEqual(W.finalize(db, 1), 'done')
        self.assertEqual(db.t['rbrm_reprice_runs'][0]['stats'].get('DONE'), 5)
        self.assertEqual([self.cost.get(str(i), 300.0) for i in range(1, 9)], [300.0] * 3 + [100.0] * 5)

    def test_a_session_that_never_ran_turns_the_run_into_an_error_not_done(self):
        db = world(20)
        shards = W.plan(db, 1, chunk=10)
        W.run_shard(db, 1, shards[0]['ids'].split(','), tick=0)                       # the second session was cancelled
        self.assertEqual(W.finalize(db, 1, shards_result='cancelled'), 'error')
        run = db.t['rbrm_reprice_runs'][0]
        self.assertIn('10 bill(s) were not processed', run['error'])
        self.assertEqual(run['processed'], 10)

    def test_planning_failure_and_empty_run(self):
        db = world(3)
        self.assertEqual(W.finalize(db, 1, plan_result='failure'), 'error')
        empty = world(0)
        self.assertEqual(W.plan(empty, 1), [])
        self.assertEqual(empty.t['rbrm_reprice_runs'][0]['status'], 'done')

    def test_finalize_never_reopens_a_closed_run(self):
        db = world(2); db.t['rbrm_reprice_runs'][0]['status'] = 'done'
        self.assertIsNone(W.finalize(db, 1, plan_result='failure'))
        self.assertEqual(db.t['rbrm_reprice_runs'][0]['status'], 'done')

    def test_more_than_1000_bills_are_all_read(self):
        db = world(1200)
        self.assertEqual(sum(len(s['ids'].split(',')) for s in W.plan(db, 1)), 1200)


if __name__ == '__main__': unittest.main()
