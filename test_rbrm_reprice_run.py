import tempfile, unittest
import rbrm_core as C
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
    def get_all(s, p): return s.get(p.split('&limit')[0])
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


class Names(unittest.TestCase):
    """two tests with the SAME site price and different new prices cannot be told apart without the code -> site name pairs"""
    def go(self, pairs):
        cost = {'7': 150.0, '8': 150.0}
        page = lambda d, r: [R.SiteRow('7', 'SGOT,SGPT', '1', cost['7'], '2026-03-01'), R.SiteRow('8', 'Uric acid', '1', cost['8'], '2026-03-01')]
        def edit(d, r, m):
            if not R.DRY_RUN: cost[m.site.pid] = m.item.new_total
            return True, 'ok', ''
        ln = lambda no, code, name, new: {'receipt_id': '9', 'line_no': no, 'qty': 1, 'unit_2023': 150, 'price_2017': new, 'item_name': name, 'service_code': code, 'dispensing_date': '2026-03-01'}
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}], rbrm_reprice_code_names=[{'code': c, 'site_name': n} for c, n in pairs],
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': '9', 'decree_number': '5'}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'site': {}}],
                rbrm_lines=[ln(1, '1', 'انزيمات كبد', 70), ln(2, '2', 'حمض بوليك', 100)])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', MANUAL_NAMES_FILE=tmp + '/m.csv', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (None, 1)):
            return W.run(db, 1), cost, db
    def test_without_names_the_bill_is_flagged_and_untouched(self):
        out, cost, db = self.go([])
        self.assertEqual((out, cost), ({'SKIPPED': 1}, {'7': 150.0, '8': 150.0}))
    def test_with_names_the_same_bill_is_repriced(self):
        out, cost, db = self.go([('1', 'SGOT,SGPT'), ('2', 'Uric acid')])
        self.assertEqual((out, cost), ({'DONE': 1}, {'7': 70.0, '8': 100.0}))


class NameRules(unittest.TestCase):
    """the owner's rule: these SMC line names are repriced to 25 each, whatever the Excel rows say or omit"""
    RULES = [{'active': True, 'site_name': 'SGOT,SGPT', 'new_unit': 25, 'excel_names': ['انزيمات كبد']}, {'active': True, 'site_name': 'A S T', 'new_unit': 25, 'excel_names': ['ايه اس تي']},
             {'active': True, 'site_name': 'Uric acid', 'new_unit': 25, 'excel_names': ['حمض بوليك']}, {'active': True, 'site_name': 'creatinine clearance', 'new_unit': 25, 'excel_names': []}]
    def go(self, site, excel, rules=None):
        cost = {k: v[1] for k, v in site.items()}
        page = lambda d, r: [R.SiteRow(k, v[0], '1', cost[k], '2026-03-01') for k, v in site.items()]
        def edit(d, r, m):
            if not R.DRY_RUN: cost[m.site.pid] = m.item.new_total
            return True, 'ok', ''
        ln = lambda no, code, name: {'receipt_id': '9', 'line_no': no, 'qty': 1, 'unit_2023': 70, 'price_2017': 25, 'item_name': name, 'service_code': code, 'dispensing_date': '2026-03-01'}
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}], rbrm_reprice_name_rules=self.RULES if rules is None else rules,
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': '9', 'decree_number': '5'}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'site': {}}], rbrm_lines=[ln(i + 1, c, n) for i, (c, n) in enumerate(excel)])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', MANUAL_NAMES_FILE=tmp + '/m.csv', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (None, 1)):
            return W.run(db, 1), cost, db
    SITE = {'7': ('SGOT,SGPT', 70.0), '8': ('A S T', 70.0), '9': ('creatinine clearance', 70.0), '10': ('Uric acid', 70.0), '11': ('Urea', 25.0), '12': ('Unlisted test', 150.0)}
    def test_every_named_line_becomes_25_and_nothing_else_moves(self):
        out, cost, db = self.go(self.SITE, [('1', 'انزيمات كبد'), ('2', 'ايه اس تي'), ('3', 'حمض بوليك')])
        self.assertEqual(out, {'DONE': 1})
        self.assertEqual(cost, {'7': 25.0, '8': 25.0, '9': 25.0, '10': 25.0, '11': 25.0, '12': 150.0})       # creatinine clearance has no Excel row and is still done
        b = db.t['rbrm_reprice_bills'][0]
        self.assertEqual((b['lines_issues'], b['lines_repriced'], b['value_before'], b['value_after']), (0, 4, 455.0, 275.0))
    def test_a_bill_with_an_excel_row_and_no_site_line_is_flagged_not_half_done(self):
        site = {k: v for k, v in self.SITE.items() if k not in ('10', '11')}                         # no 'Uric acid' line on this bill
        out, cost, db = self.go(site, [('1', 'انزيمات كبد'), ('3', 'حمض بوليك')])
        self.assertEqual(out, {'PREVIEWED': 1})                                          # flagged ⚠ and untouched: an Excel row found no line, so the bill is not what the app recorded
        self.assertEqual((cost['7'], cost['8'], cost['9']), (70.0, 70.0, 70.0)); self.assertTrue(db.t['rbrm_reprice_bills'][0]['message'].startswith('⚠'))
    def test_without_rules_the_ambiguous_bill_is_still_refused(self):
        out, cost, db = self.go(self.SITE, [('1', 'انزيمات كبد'), ('2', 'ايه اس تي'), ('3', 'حمض بوليك')], rules=[])
        self.assertEqual(cost['7'], 70.0)


class Why(unittest.TestCase):
    """a bill that cannot be repriced must say WHY (reason_code + the lines judged against the 2017 list), without the site being edited.
    The 2017 list is Arabic: the judgement uses the monitor's stored items (Arabic names), not the English decree-page names."""
    CAT = [{'service_code': '1', 'name_ar': 'صورة دم كاملة', 'price_2017': 50}]
    def go(self, live, lines, expected=(None, None), cat=None, items=(), oos=()):
        cost = {k: v[1] for k, v in live.items()}
        page = lambda d, r: [R.SiteRow(k, v[0], v[2] if len(v) > 2 else '1', cost[k], '2026-03-01') for k, v in live.items()]
        edits = []
        def edit(d, r, m):
            if not R.DRY_RUN: edits.append(m); cost[str(m.site.pid)] = m.item.new_total
            return True, 'ok', ''
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}], rbrm_catalog=self.CAT if cat is None else cat, rbrm_reprice_name_rules=[], rbrm_out_of_scope_services=[{'name_key': k} for k in oos],
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': '9', 'decree_number': '5',
                                     'expected_before': expected[0], 'expected_after': expected[1]}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'checked_at': '2027-01-01T03:00:00', 'site': {'items': list(items)}}], rbrm_lines=lines)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', MANUAL_NAMES_FILE=tmp + '/m.csv', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (None, 1)):
            W.CATALOG.clear()
            out = W.run(db, 1)
        return out, db.t['rbrm_reprice_bills'][0], db.t['rbrm_reprice_lines'], edits
    SEEN = [{'Item_Name': 'صورة دم كاملة', 'Quantity': 2, 'Price': 300, 'Dispensing_Date': '01/03/2026'}]
    def test_a_line_only_the_monitor_saw_is_repriced_in_the_same_run(self):
        out, b, ln, edits = self.go({'7': ('CBC', 300.0, '2')}, [], items=self.SEEN)
        self.assertEqual((out, b['status'], len(edits)), ({'DONE': 1}, 'DONE', 1))
    def test_a_site_that_differs_from_the_monitor_is_not_edited(self):
        out, b, ln, edits = self.go({'7': ('Unlisted test', 150.0, '2')}, [], items=self.SEEN)
        self.assertEqual((b['status'], b['reason_code'], edits), ('SKIPPED', 'CHANGED_SINCE_RECORDED', []))
    def test_items_missing_from_the_2017_list(self):
        out, b, ln, _ = self.go({'8': ('Mystery', 40.0)}, [], items=[{'Item_Name': 'شيء غريب', 'Quantity': 1, 'Price': 40}])
        self.assertEqual(b['reason_code'], 'ITEMS_NOT_IN_2017_LIST')
    def test_everything_already_at_or_below_the_list(self):
        out, b, ln, _ = self.go({'7': ('CBC', 50.0)}, [], items=[{'Item_Name': 'صورة دم كاملة', 'Quantity': 1, 'Price': 50}])
        self.assertEqual(b['reason_code'], 'ALREADY_AT_OR_BELOW_LIST')
    def test_out_of_scope_services_do_not_block_a_bill(self):
        its = [{'Item_Name': 'شيء غريب', 'Quantity': 1, 'Price': 40}, {'Item_Name': 'صورة دم كاملة', 'Quantity': 1, 'Price': 50}]
        out, b, ln, _ = self.go({'8': ('Mystery', 40.0)}, [], items=its, oos=[C.norm('شيء غريب', False)])
        self.assertEqual(b['reason_code'], 'ALREADY_AT_OR_BELOW_LIST')
        self.assertEqual({l['item_name']: l['status'] for l in ln}, {'شيء غريب': 'OUT_OF_SCOPE', 'صورة دم كاملة': 'AT_OR_BELOW_2017_LIST'})
    def test_the_monitor_has_no_items(self):
        out, b, ln, _ = self.go({}, [], items=[])
        self.assertEqual((b['reason_code'], ln), ('MONITOR_HAS_NO_ITEMS', []))
    def test_a_bill_already_at_the_new_price_says_so(self):
        line = {'receipt_id': '9', 'line_no': 1, 'qty': 2, 'unit_2023': 150, 'price_2017': 50, 'item_name': 'CBC', 'service_code': '1', 'dispensing_date': '2026-03-01'}
        out, b, ln, _ = self.go({'7': ('CBC', 100.0, '2')}, [line], expected=(300, 100))
        self.assertEqual((b['status'], b['reason_code']), ('SKIPPED', 'ALREADY_AT_NEW_PRICE'))
        self.assertEqual(b['reason_detail']['recorded_drop'], 200.0)
    def test_recorded_and_actual_drop_are_both_kept(self):
        line = {'receipt_id': '9', 'line_no': 1, 'qty': 2, 'unit_2023': 150, 'price_2017': 50, 'item_name': 'CBC', 'service_code': '1', 'dispensing_date': '2026-03-01'}
        cost = {'7': 300.0}
        page = lambda d, r: [R.SiteRow('7', 'CBC', '2', cost['7'], '2026-03-01')]
        def edit(d, r, m):
            if not R.DRY_RUN: cost['7'] = m.item.new_total
            return True, 'ok', ''
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}], rbrm_catalog=self.CAT, rbrm_reprice_name_rules=[],
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': '9', 'decree_number': '5', 'expected_before': 400, 'expected_after': 100}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'site': {}}], rbrm_lines=[line])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', MANUAL_NAMES_FILE=tmp + '/m.csv', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (None, 2)):
            self.assertEqual(W.run(db, 1), {'DONE': 1})
        b = db.t['rbrm_reprice_bills'][0]
        self.assertEqual((b['reason_code'], b['reason_detail']['recorded_drop'], b['reason_detail']['actual_drop']), ('REPRICED', 300.0, 200.0))

class Alias(NameRules):
    """the recorded Arabic line and the decree page's English line are one line: repriced once, no ITEM_NOT_FOUND"""
    def test_creatinine_is_counted_once(self):
        out, cost, db = self.go({'9': ('creatinine clearance', 70.0)}, [('1', 'كريتانيين بالسيروم')])
        self.assertEqual((out, cost), ({'DONE': 1}, {'9': 25.0}))


class Repeated(unittest.TestCase):
    """one recorded line, the same service several times on the bill"""
    def test_every_line_of_the_same_service_is_repriced(self):
        rows = [('1', 'Echo X', 55.0 * 0 + 150, '2026-10-12'), ('2', 'Echo X', 150.0, '2026-12-12'), ('3', 'Echo X', 70.0, '2026-12-26'),
                ('4', 'Echo X', 50.0, '2026-11-03'), ('5', 'Other', 150.0, '2026-12-12'), ('6', 'CBC', 150.0, '2026-12-26')]
        cost = {r[0]: r[2] for r in rows}
        page = lambda d, r: [R.SiteRow(i, n, '1', cost[i], day) for i, n, _, day in rows]
        def edit(d, r, m):
            if not R.DRY_RUN: cost[m.site.pid] = m.item.new_total
            return True, 'ok', ''
        db = DB(rbrm_reprice_runs=[{'id': 1, 'mode': 'apply', 'status': 'requested'}], rbrm_catalog=[], rbrm_reprice_name_rules=[],
                rbrm_reprice_bills=[{'id': 1, 'run_id': 1, 'status': 'QUEUED', 'apply_requested': True, 'receipt_id': '9', 'decree_number': '5'}],
                rbrm_bills=[{'receipt_id': '9', 'state': 'OUTSTANDING', 'national_id': '', 'site': {}}],
                rbrm_lines=[{'receipt_id': '9', 'line_no': 1, 'qty': 1, 'unit_2023': 150, 'price_2017': 55, 'item_name': 'Echo X', 'service_code': '1', 'dispensing_date': '2026-10-12'}])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(R, BASE_DIR=tmp, SHARED_DIR=tmp, LEARNED_FILE=tmp + '/l', MANUAL_NAMES_FILE=tmp + '/m.csv', login=lambda: True,
                fetch_bill_page=page, fetch_bill_list_info=lambda d, r: None, reprice_line=edit, read_edit_form_values=lambda d, r, p: (cost[p], 1)):
            W.CATALOG.clear()
            self.assertEqual(W.run(db, 1), {'DONE': 1})
        self.assertEqual(cost, {'1': 55.0, '2': 55.0, '3': 55.0, '4': 50.0, '5': 150.0, '6': 55.0})


if __name__ == '__main__': unittest.main()
