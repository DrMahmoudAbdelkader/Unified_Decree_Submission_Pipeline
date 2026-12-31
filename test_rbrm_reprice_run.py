import tempfile, unittest
from unittest import mock
import rbrm_reprice_run as W
R = W.R

class DB:
    def __init__(s, **t): s.t = {'rbrm_reprice_lines': [], **t}
    def rows(s, path):
        name, _, q = path.partition('?'); out = s.t[name]
        for part in q.split('&'):
            k, _, v = part.partition('='); op, _, val = v.partition('.')
            if op == 'eq': out = [r for r in out if str(r.get(k)).lower() == val.lower()]
            if op == 'neq': out = [r for r in out if str(r.get(k)) != val]
        return name, out
    def get(s, p): return [dict(r) for r in s.rows(p)[1]]
    def patch(s, p, b):
        for r in s.rows(p)[1]: r.update(b)
    def post(s, p, rows): s.t[p] += rows
    def delete(s, p):
        name, gone = s.rows(p); s.t[name] = [r for r in s.t[name] if r not in gone]

class T(unittest.TestCase):
    def test_preview_then_apply_records_before_and_after(self):
        cost = {'7': 300.0}
        page = lambda d, r: [R.SiteRow('7', 'CBC', '2', cost['7'], '2026-03-01')]
        def edit(d, r, m):
            if not R.DRY_RUN: cost['7'] = m.item.new_total
            return True, 'ok', ''
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'preview', 'status': 'requested'}],
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'receipt_id': '9', 'decree_number': '5'}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'site': {'registered_at': '2026-03-05T10:00:00', 'value': '300'}}],
                rbrm_lines=[{'receipt_id': '9', 'line_no': 1, 'qty': 2, 'unit_2023': 150, 'price_2017': 50, 'item_name': 'CBC', 'service_code': '1', 'dispensing_date': '2026-03-01'}])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (cost['7'], 2)):
            self.assertEqual(W.run(db, 1), {'PREVIEWED': 1})
            b = db.t['rbrm_reprice_bills'][0]
            self.assertEqual((cost['7'], b['value_before'], b['value_after']), (300.0, 300.0, 100.0))
            db.t['rbrm_reprice_runs'].append({'id': 2, 'mode': 'apply', 'status': 'requested'}); b.update(run_id=2, apply_requested=True)
            self.assertEqual(W.run(db, 2), {'DONE': 1})
        self.assertEqual((cost['7'], b['value_before'], b['value_after'], b['submitted_at']), (100.0, 300.0, 100.0, '2026-03-05'))
        self.assertEqual([(l['phase'], l['cost_before'], l['cost_after']) for l in db.t['rbrm_reprice_lines']], [('apply', 300.0, 100.0)])

if __name__ == '__main__': unittest.main()
