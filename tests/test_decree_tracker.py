import unittest, itertools
from datetime import date
import decree_plan_rules as P
import smc_decree_tracker as T

CAT = [{'id': '1', 'website_protocol_code': '10851', 'website_submission_treatment_plan': 'اشعه مقطعيه علي الصدر بالصبغه', 'mdt_treatment_plan_text': 'اشعه مقطعيه علي الصدر بالصبغه [10851]', 'default_request_category': 'scan', 'is_active': 'true'}]

class Rules(unittest.TestCase):
    def test_bracket_and_plain_code_are_the_same_plan(self):
        c = P.build_catalog(CAT)
        for t in ('اشعه مقطعيه علي الصدر بالصبغه [10851]', 'أشعة مقطعية على الصدر بالصبغة 10851', 'اشعه مقطعيه علي الصدر بالصبغه (10851)'):
            row, code, how = P.match_plan(t, c); self.assertEqual((row['id'], code, how), ('1', '10851', 'name_code'), t)
        self.assertEqual(P.match_plan('مبادرة رئيس الجمهورية ( كود الاشعه 10851 )', c)[2], 'code')
    def test_groups(self):
        for text, group in (('رعاية مركزة سداد فاتورة', 'icu'), ('علاج موجه فيسجو', 'targeted_iv'), ('ايبرنس + فازولادكس', 'targeted_oral'), ('كيترودا', 'immunotherapy'),
                            ('علاج هرموني فيمارا', 'hormonal'), ('أبحاث أورام اخذ عينه من الثدي تحت الاشعه كود 10533', 'procedure'), ('علاج تدعيمي وتلطيفي ودوائي وابحاث 6579', 'supportive')):
            self.assertEqual(P.classify(text), group, text)
        self.assertEqual(P.classify('كيترودا', overrides={P.plan_key('كيترودا'): 'targeted_iv'}), 'targeted_iv')

class Fake:
    def __init__(s): s.t = {T.SEED: [], T.PLANS: CAT, T.OVERRIDES: [], T.RUNS: [], T.HISTORY: []}; s.ids = itertools.count(1)
    def all(s, table, select, flt=''):
        rows = s.t[table]
        if 'status=eq.done' in flt: rows = [r for r in rows if r['status'] == 'done']
        if 'not.is.null' in flt: rows = [r for r in rows if r.get('treatment_plan_text')]
        return [dict(r) for r in rows]
    def upsert(s, table, rows, on_conflict):
        for r in rows:
            old = next((o for o in s.t[table] if o['request_number'] == r['request_number']), None)
            if old: old.update(r)
            else: s.t[table].append(dict(r, id=next(s.ids)))
    def insert(s, table, rows):
        out = [dict(r, id=next(s.ids), started_at='2026-12-26T00:00:00') for r in rows]; s.t[table] += out; return out
    def patch(s, table, flt, body):
        for r in s.t[table]:
            if str(r['id']) in flt: r.update(body)

class Smc:
    def __init__(s, status): s.status = status
    def report(s, a, b, ssn=''):
        return [{'request_no': n, 'request_date': '2026-11-12', 'patient_name': 'x', 'national_id': '1', 'facility': 'f', 'status': st} for n, st in s.status.items()]

def reader(l):
    b = T.bucket(l['status'])
    return dict(error='', treatment_plan='اشعه مقطعيه علي الصدر بالصبغه 10851', value=542.0 if b == 'approved' else None, decree_no='202600000001' if b == 'approved' else '',
                response_text='المتابعة' if b == 'admin_letter' else '', documents=[], notes=[])

class Run(unittest.TestCase):
    def test_history_close_and_resume(self):
        db = Fake(); go = lambda st, rd=reader: T.run(db, date(2026, 11, 10), smc=Smc(st), reader=rd, today=date(2026, 12, 26))
        self.assertEqual(go({'1': 'لجنة طبية', '2': 'خطاب ادارى'})[0], 'done')
        one, two = db.t[T.SEED]
        self.assertEqual((one['is_closed'], two['is_closed'], two['letter_text'], one['plan_group'], one['catalog_plan_id']), (False, True, 'المتابعة', 'scan', 1))
        reads = []; go({'1': 'لجنة طبية', '2': 'خطاب ادارى'}, lambda l: reads.append(l) or reader(l)); self.assertEqual(reads, [])
        go({'1': 'قرار نهائى', '2': 'خطاب ادارى'})
        self.assertEqual((db.t[T.SEED][0]['is_closed'], db.t[T.SEED][0]['approved_value'], db.t[T.SEED][0]['decree_number']), (True, 542.0, '202600000001')); self.assertEqual(len(db.t[T.HISTORY]), 3)
    def test_failed_read_stays_open(self):
        db = Fake(); st, stats = T.run(db, date(2026, 11, 10), smc=Smc({'1': 'قرار نهائى'}), reader=lambda l: {'error': 'x'}, today=date(2026, 12, 26))
        self.assertEqual((st, db.t[T.SEED][0]['is_closed']), ('error', False))
        self.assertTrue(T.needs_details({'status': 'قرار نهائى'}, db.t[T.SEED][0]))
    def test_approval_without_value_is_not_closed(self):
        self.assertFalse(T.is_complete('approved', {'decree_no': '1', 'value': None}))
        self.assertEqual(T.bucket('إلغاء بناءاً على طلب المريض'), 'cancelled')
if __name__ == '__main__': unittest.main()
