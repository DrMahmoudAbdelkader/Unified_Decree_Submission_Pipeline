# -*- coding: utf-8 -*-
"""Runs one request made from the app (rbrm_runs): preview or apply the duplicate lab / HIV fix on the chosen bills.
The fixing itself is SMC_Dedupe_Labs.py. It does NOT resubmit bills.
Prints only counts and results: the workflow log must never carry patient data."""
import contextlib, datetime as dt, io, logging, os, sys
import requests

if not os.environ.get('SMC_BASE_URL'): os.environ.pop('SMC_BASE_URL', None)     # an unset secret arrives as ''
import SMC_Dedupe_Labs as D
R = D.R


class DB:
    def __init__(self):
        self.base = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1/'
        key = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.h = {'apikey': key, 'Authorization': f'Bearer {key}'}

    def get(self, path):
        r = requests.get(self.base + path, headers=self.h, timeout=60); r.raise_for_status(); return r.json()

    def patch(self, path, body):
        r = requests.patch(self.base + path, headers=self.h, json=body, timeout=60); r.raise_for_status()


def now(): return dt.datetime.now(dt.timezone.utc).isoformat()


def quiet(fn, *a):
    """the dedupe / site scripts print names and IDs: keep all of it out of the log"""
    sink = io.StringIO()
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink): return fn(*a)
    except SystemExit:
        raise RuntimeError('the site script stopped (network or login problem)')
    finally:
        logging.disable(logging.NOTSET)


def snapshot(decree, rid):
    return [{'line': x.pid, 'name': x.name, 'qty': x.qty, 'cost': x.cost if x.cost == x.cost else None, 'date': x.date}
            for x in R.fetch_bill_page(decree, rid)]


def total(lines): return round(sum(x['cost'] or 0 for x in lines), 2)


def fix_one(db, job, bill, apply):
    decree, rid = str(job['decree_number']), str(job['receipt_id'])
    site = bill.get('site') or {}
    rec = dict(decree=decree, nid=str(bill['national_id']), patient=site.get('patient_name') or '',
               bill_value=R._to_float(site.get('value')), reason=bill.get('latest_note') or '')
    where = f"rbrm_fix_log?id=eq.{job['id']}&status=eq.QUEUED"
    everything = D.fetch_receipts
    D.fetch_receipts = lambda d: [x for x in everything(d) if str(x['rid']) == rid]       # ONLY the chosen bill
    try:
        before = snapshot(decree, rid)
        if apply:
            if before != (job.get('preview') or {}).get('lines'):
                db.patch(where, {'message': 'تغيرت الفاتورة بعد المعاينة - أعد المعاينة'}); return 'CHANGED_SINCE_PREVIEW'
            db.patch(where, {'lines_before': job.get('lines_before') or before, 'value_before': total(job.get('lines_before') or before)})
        start = len(D._ACTION_ROWS)
        out = D.process_decree(rec)
        changes = [{k: a[k] for k in ('Line_Id', 'Item', 'Action', 'Status', 'Before', 'After', 'Detail')} for a in D._ACTION_ROWS[start:]]
        result, message = out['Result'], f"{out['Result']}: {out['Detail']}"
        if not apply:                               # nothing was posted; the bill waits for approval
            after = R._to_float(out.get('Bill_Value_After'))
            db.patch(where, {'preview': {'lines': before, 'changes': changes}, 'preview_at': now(), 'message': message,
                             'value_before': total(before), 'value_after': after})
        else:
            after = snapshot(decree, rid)
            db.patch(where, {'status': 'DONE' if result in (D.D_FIXED, D.D_PARTIAL) else 'FAILED' if result in (D.D_FAILED, D.D_ERROR) else 'SKIPPED',
                             'changes': changes, 'message': message, 'lines_after': after, 'value_after': total(after), 'done_at': now()})
        return result
    finally:
        D.fetch_receipts = everything


def run(db, run_id):
    found = db.get(f'rbrm_runs?select=*&id=eq.{run_id}&status=eq.requested')
    if not found: print('no such requested run'); return None
    apply = found[0]['mode'] == 'apply'
    db.patch(f'rbrm_runs?id=eq.{run_id}', {'status': 'running', 'started_at': now()})
    D.DRY = R.DRY_RUN = not apply
    R.ACCOUNT_USERNAME, R.ACCOUNT_PASSWORD = D.ACCOUNT_USERNAME, D.ACCOUNT_PASSWORD
    os.makedirs(R.BASE_DIR, exist_ok=True)
    D.JOURNAL = os.path.join(R.BASE_DIR, 'rbrm_fix_journal.jsonl')
    jobs = db.get(f'rbrm_fix_log?select=*&run_id=eq.{run_id}&status=eq.QUEUED&order=id&limit=1000')
    print(f"run {run_id}: {len(jobs)} bill(s), {'APPLY' if apply else 'PREVIEW'}", flush=True)
    stats, streak, stopped = {}, 0, ''
    if jobs and not quiet(D.login): raise RuntimeError('SMC login failed - check the SMC_OLD secrets')
    for n, job in enumerate(jobs, 1):
        try:
            bill = db.get(f"rbrm_bills?select=national_id,latest_note,site,state&receipt_id=eq.{job['receipt_id']}")
            if not bill or bill[0]['state'] != 'REFUSED_OTHER_REASON' or (bill[0].get('site') or {}).get('account') != 'old':
                db.patch(f"rbrm_fix_log?id=eq.{job['id']}", {'status': 'SKIPPED', 'message': 'لم تعد فاتورة مرفوضة بالحساب القديم'})
                result = 'NOT_REFUSED_ANY_MORE'
            else:
                for attempt in (1, 2):
                    try: result = quiet(fix_one, db, job, bill[0], apply); break
                    except D.Expired:
                        if attempt == 2 or not quiet(D.login): raise RuntimeError('SMC session kept expiring')
        except Exception as ex:                      # the bill stays queued; the fix is safe to repeat
            result = D.D_ERROR
            db.patch(f"rbrm_fix_log?id=eq.{job['id']}", {'message': f'ERROR: {type(ex).__name__}: {ex}'[:900]})
        stats[result] = stats.get(result, 0) + 1
        db.patch(f'rbrm_runs?id=eq.{run_id}', {'processed': n, 'stats': stats})
        print(f'  {n}/{len(jobs)} {result}', flush=True)
        streak = streak + 1 if result in (D.D_ERROR, D.D_FAILED) else 0
        if streak >= D.STOP_AFTER_FAILED_DECREES: stopped = 'stopped after several failures in a row'; break
    db.patch(f'rbrm_runs?id=eq.{run_id}', {'status': 'error' if stopped else 'done', 'error': stopped or None, 'finished_at': now()})
    return stats


def main():
    db, run_id = DB(), int(os.environ['RUN_ID'])
    stop = {'status': 'error', 'finished_at': now(), 'error': 'the job stopped before finishing'}
    if '--abort' in sys.argv:
        db.patch(f'rbrm_runs?id=eq.{run_id}&status=in.(requested,running)', stop); return
    try: run(db, run_id)
    except Exception as ex:
        db.patch(f'rbrm_runs?id=eq.{run_id}', {**stop, 'error': str(ex)[:900]}); sys.exit(f'run failed: {type(ex).__name__}')


if __name__ == '__main__':
    main()
