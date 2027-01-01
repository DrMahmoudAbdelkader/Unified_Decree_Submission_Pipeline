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


class Direct(unittest.TestCase):
    """APPLY without a preview: every bill is checked on the spot; a bill that differs from what the app recorded is flagged ALONE"""
    def world(self, costs):
        self.cost = {rid: dict(c) for rid, c in costs.items()}
        self.db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}],
                     rbrm_reprice_bills=[{'id': i, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': rid, 'decree_number': '5'} for i, rid in enumerate(costs, 1)],
                     rbrm_bills=[{'receipt_id': rid, 'state': 'OUTSTANDING', 'national_id': '', 'site': {'registered_at': '2026-03-05T10:00:00', 'value': '300'}} for rid in costs],
                     rbrm_lines=[{'receipt_id': rid, 'line_no': 1, 'qty': 2, 'unit_2023': 150, 'price_2017': 50, 'item_name': 'CBC', 'service_code': '1', 'dispensing_date': '2026-03-01'} for rid in costs])
    def run_it(self):
        page = lambda d, r: [R.SiteRow('7', 'CBC', '2', self.cost[r]['7'], '2026-03-01')]
        def edit(d, r, m):
            if not R.DRY_RUN: self.cost[r]['7'] = m.item.new_total
            return True, 'ok', ''
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (None, 2)):
            self.db.t['rbrm_reprice_runs'][0].update(status='requested')
            return W.run(self.db, 1)
    def bill(self, rid): return [b for b in self.db.t['rbrm_reprice_bills'] if b['receipt_id'] == rid][0]

    def test_an_unpreviewed_bill_is_checked_then_repriced(self):
        self.world({'9': {'7': 300.0}})
        self.assertEqual(self.run_it(), {'DONE': 1})
        self.assertEqual((self.cost['9']['7'], self.bill('9')['value_before'], self.bill('9')['value_after']), (100.0, 300.0, 100.0))

    def test_a_bill_that_differs_is_flagged_alone_and_not_touched(self):
        self.world({'9': {'7': 300.0}, '10': {'7': 250.0}, '11': {'7': 300.0}})      # the app recorded 300; bill 10 is 250 on the site
        self.assertEqual(self.run_it(), {'DONE': 2, 'PREVIEWED': 1})      # bill 10 could still be repriced after a person has looked at it
        self.assertEqual((self.cost['9']['7'], self.cost['10']['7'], self.cost['11']['7']), (100.0, 250.0, 100.0))    # only the bill that differs is untouched
        b = self.bill('10')
        self.assertEqual(b['status'], 'PREVIEWED')
        self.assertTrue(b['message'].startswith('⚠') and not b['apply_requested'])
        self.assertEqual([(l['phase'], l['cost_before']) for l in self.db.t['rbrm_reprice_lines'] if l['receipt_id'] == '10'], [('preview', 250.0)])   # its REAL state is stored
        self.assertEqual(b['preview']['lines'][0]['cost'], 250.0)

    def test_a_bill_changed_after_its_preview_is_flagged_with_a_fresh_preview(self):
        self.world({'9': {'7': 300.0}})
        self.bill('9').update(status='PREVIEWED', preview={'lines': [{'line': '7', 'name': 'CBC', 'qty': '2', 'cost': 290.0, 'date': '2026-03-01'}]})
        self.assertEqual(self.run_it(), {'DONE': 1})          # the site (300) differs from the old preview (290) but matches what the app recorded: safe, so it is repriced
        self.assertEqual(self.cost['9']['7'], 100.0)
        self.world({'9': {'7': 280.0}})                       # now it differs from the app's record too
        self.bill('9').update(status='PREVIEWED', preview={'lines': [{'line': '7', 'name': 'CBC', 'qty': '2', 'cost': 300.0, 'date': '2026-03-01'}]})
        self.assertEqual(self.run_it(), {'PREVIEWED': 1})
        self.assertEqual((self.cost['9']['7'], self.bill('9')['preview']['lines'][0]['cost']), (280.0, 280.0))

    def test_after_investigating_the_same_bill_can_be_applied_again(self):
        self.world({'10': {'7': 250.0}})
        self.assertEqual(self.run_it(), {'PREVIEWED': 1})
        self.assertEqual((self.bill('10')['preview']['lines'][0]['cost'], self.cost['10']['7']), (250.0, 250.0))      # flagged, untouched
        self.bill('10').update(run_id=1, apply_requested=True)                                                           # the person investigated and applies it again
        self.assertEqual(self.run_it(), {'DONE': 1})
        self.assertEqual(self.cost['10']['7'], 100.0)

if __name__ == '__main__': unittest.main()
