# -*- coding: utf-8 -*-
"""Runs ONE repricing request made from the app (rbrm_reprice_runs): PREVIEW changes nothing; APPLY edits only bills whose
preview is finished and unchanged, with SMC_Reprice.py (unchanged), and records every line's cost before / after.
It does NOT resubmit bills. Prints only counts: the workflow log must never carry patient data.

PARALLEL (the workflow's three jobs; every mode works on the SAME rbrm_reprice_* rows, so the app needs no change):
  --plan      cheap first job: marks the run 'running', splits the bills still to do into balanced shards (all bills of one receipt stay
              together) and writes the matrix. CHUNK_SIZE bills per session by default, at most MAX_SHARDS sessions (500 bills -> 20 x 25).
  --shard     one session: logs in ONCE and works through its own ids (SHARD_IDS). A bill is touched by exactly one shard.
  --finalize  last job (runs even after failures / cancel): recomputes processed + stats from the bills themselves and closes the run.
  (no flag)   the original single-session run, unchanged - for a manual / local run.
Progress is never a per-shard counter: it is always RECOUNTED from rbrm_reprice_bills, so any number of shards can report at once."""
import contextlib, datetime as dt, io, json, logging, math, os, sys, time
import requests

if not os.environ.get('SMC_BASE_URL'): os.environ.pop('SMC_BASE_URL', None)     # an unset secret arrives as ''
import SMC_Reprice as R

STOP_AFTER_FAILED = 5
DEFAULT_CHUNK, DEFAULT_MAX_SHARDS, PROGRESS_EVERY = 10, 20, 4.0


class DB:
    def __init__(self):
        self.base = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1/'
        key = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.h = {'apikey': key, 'Authorization': f'Bearer {key}'}

    def call(self, method, path, body=None):
        r = requests.request(method, self.base + path, headers=self.h, json=body, timeout=60); r.raise_for_status()
        return r.json() if method == 'GET' else None

    def get(self, path): return self.call('GET', path)
    def get_all(self, path, page=1000):
        """PostgREST cuts an unpaged answer at its max rows (1000): read every page (path must carry an order)"""
        rows = []
        while True:
            part = self.get(f'{path}&limit={page}&offset={len(rows)}'); rows += part
            if len(part) < page: return rows
    def patch(self, path, body): self.call('PATCH', path, body)
    def post(self, path, rows): self.call('POST', path, rows)
    def delete(self, path): self.call('DELETE', path)


def now(): return dt.datetime.now(dt.timezone.utc).isoformat()


def num(v):
    try: return None if v in (None, '') else round(float(v), 2)
    except (TypeError, ValueError): return None


def quiet(fn, *a):
    """the site script prints names and IDs: keep all of it out of the log"""
    sink = io.StringIO()
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink): return fn(*a)
    except SystemExit:
        raise RuntimeError('the site script stopped (network or login problem)')
    finally:
        logging.disable(logging.NOTSET)


def items_of(job, nid, lines):
    """rbrm_lines of one bill -> SMC_Reprice items; raises ValueError when a line cannot be repriced safely"""
    out = []
    for l in lines:
        qty, cur, new = float(l['qty']), float(l['unit_2023']), float(l['price_2017'])
        if qty <= 0 or not qty.is_integer() or new <= 0 or cur <= new: raise ValueError(f"line {l['line_no']}: unusable quantity or price")
        out.append(R.Item(row_no=l['line_no'], decree=str(job['decree_number']), bill=str(job['receipt_id']), nid=nid,
                          date=str(l.get('dispensing_date') or '')[:10], name=l['item_name'] or '', code=str(l['service_code']),
                          qty=int(qty), cur=cur, new=new, warn=''))
    if not out: raise ValueError('no lines above the 2017 list')
    return out


def snapshot(decree, rid):
    return [{'line': str(s.pid), 'name': s.name, 'qty': str(s.qty_text), 'cost': num(s.cost) if s.cost == s.cost else None, 'date': s.date}
            for s in quiet(R.fetch_bill_page, decree, rid)]


def one(db, job, run_id, apply):
    """-> the bill's new status"""
    rid, decree = str(job['receipt_id']), str(job['decree_number'])
    where = f"rbrm_reprice_bills?id=eq.{job['id']}"
    bill = (db.get(f'rbrm_bills?select=state,national_id,value_2023,value_2017,site&receipt_id=eq.{rid}') or [{}])[0]
    site = bill.get('site') or {}
    head = {'submitted_at': str(site.get('registered_at') or '')[:10] or None, 'list_value': num(str(site.get('value') or '').replace(',', ''))}

    def stop(status, message):
        db.patch(where, {**head, 'status': status, 'message': message, 'apply_requested': False}); return status

    if bill.get('state') != 'OUTSTANDING': return stop('SKIPPED', 'لم تعد الفاتورة تحتاج إعادة تسعير')
    try:
        items = items_of(job, str(bill.get('national_id') or ''), db.get(f'rbrm_lines?receipt_id=eq.{rid}&order=line_no'))
    except ValueError as e:
        return stop('SKIPPED', str(e))
    before = snapshot(decree, rid)
    if apply and before != (job.get('preview') or {}).get('lines'):
        return stop('PREVIEWED', 'تغيرت الفاتورة بعد المعاينة - أعد المعاينة')

    start, bills_start = len(R._RUN_ITEMS), len(R._RUN_BILLS)
    quiet(R.process_bill, decree, rid, items)
    rows, summary = R._RUN_ITEMS[start:], (R._RUN_BILLS[bills_start:] or [{}])[-1]
    count = lambda *s: sum(r['Status'] in s for r in rows)
    lines = [{'bill_id': job['id'], 'run_id': run_id, 'phase': 'apply' if apply else 'preview', 'receipt_id': rid,
              'line_no': r['Excel_Row'], 'site_line_id': str(r['Site_Line_ID']), 'item_code': r['Item_Code'], 'item_name': r['Item_Name_Excel'],
              'site_item_name': r['Site_Item_Name'], 'dispensing_date': r['Dispensing_Date'] or None, 'qty': r['Qty'],
              'cost_before': num(r['Site_Cost_Before']),
              'cost_after': num(r['Expected_Line_After'] if r['Status'] == R.S_DRY else r['Site_Cost_After']),
              'expected_before': r['Expected_Line_Before'], 'expected_after': r['Expected_Line_After'],
              'status': r['Status'], 'detail': r['Detail']} for r in rows]
    db.delete(f"rbrm_reprice_lines?bill_id=eq.{job['id']}&phase=eq.preview")
    if lines: db.post('rbrm_reprice_lines', lines)

    total = num(summary.get('Site_Lines_Total_Before'))
    if total is None: total = num(sum(x['cost'] or 0 for x in before))
    issues = count(R.S_MISMATCH, R.S_NOT_FOUND, R.S_AMBIGUOUS, R.S_FAILED, R.S_UNVERIFIED)
    result = summary.get('Bill_Result') or ''
    patch = {**head, 'result': result, 'lines_expected': len(items), 'lines_issues': issues, 'value_before': total,
             'message': f'{result}: {issues} issue(s)' if issues else result}
    if not apply:
        drop = sum((l['cost_before'] or 0) - (l['cost_after'] or 0) for l in lines if l['status'] == R.S_DRY)
        status = 'PREVIEWED' if count(R.S_DRY) else 'SKIPPED'
        patch.update(status=status, lines_repriced=count(R.S_DRY), value_after=num(total - drop), preview={'lines': before}, preview_at=now())
    else:
        ok = count(R.S_OK)
        if summary.get('Unexpected_Changes') or count(R.S_UNVERIFIED): status = 'CHECK'
        elif ok: status = 'PARTIAL' if issues else 'DONE'
        else: status = 'FAILED' if count(R.S_FAILED) or not rows else 'SKIPPED'
        after = num(summary.get('Site_Lines_Total_After'))
        patch.update(status=status, lines_repriced=ok, value_after=total if after is None else after, done_at=now())
        if status in ('DONE', 'PARTIAL'):      # a second pass on a partly done bill replaces the first, keeping its original "before"
            old = db.get(f"rbrm_reprice_bills?select=id,value_before,lines_repriced&receipt_id=eq.{rid}&status=eq.PARTIAL&id=neq.{job['id']}&order=id")
            if old:
                patch.update(value_before=old[0]['value_before'], lines_repriced=ok + sum(o['lines_repriced'] or 0 for o in old))
                for o in old: db.patch(f"rbrm_reprice_bills?id=eq.{o['id']}", {'status': 'SKIPPED', 'message': 'دمجت في محاولة لاحقة'})
    db.patch(where, patch)
    return status


def wanted(apply):
    """the bills of a run that still await work: previews queue as QUEUED, an apply takes only previewed bills the user confirmed"""
    return 'status=eq.PREVIEWED&apply_requested=eq.true' if apply else 'status=eq.QUEUED'


def tally(db, run_id, apply):
    """-> (processed, still_to_do, {status: count}) counted from the bills themselves (the one source every shard agrees on)"""
    rows = db.get_all(f'rbrm_reprice_bills?select=id,status,apply_requested&run_id=eq.{run_id}&order=id')
    waiting = (lambda r: r.get('status') == 'PREVIEWED' and bool(r.get('apply_requested'))) if apply else (lambda r: r.get('status') == 'QUEUED')
    todo = [r for r in rows if waiting(r)]
    undone = {r['id'] for r in todo}; stats = {}
    for r in rows:
        if r['id'] not in undone: stats[r['status']] = stats.get(r['status'], 0) + 1
    return len(rows) - len(todo), len(todo), stats


def split(jobs, chunk=DEFAULT_CHUNK, max_shards=DEFAULT_MAX_SHARDS, accounts=1):
    """jobs [{id, receipt_id}] -> shards [{name, n, slot, ids}], balanced; every bill of one receipt goes to the same shard"""
    groups = {}
    for j in jobs: groups.setdefault(str(j['receipt_id']), []).append(j['id'])
    ordered = sorted(groups.values(), key=lambda g: (-len(g), g[0]))
    n = min(max(1, max_shards), max(1, math.ceil(len(jobs) / max(1, chunk))), len(ordered))
    shards = [[] for _ in range(n)]
    for g in ordered: min(shards, key=len).extend(g)                 # the emptiest shard takes the next group
    return [{'name': f'shard-{i + 1}', 'n': i + 1, 'slot': i % max(1, accounts) + 1, 'ids': ','.join(str(x) for x in sorted(s))} for i, s in enumerate(shards) if s]


def plan(db, run_id, chunk=DEFAULT_CHUNK, max_shards=DEFAULT_MAX_SHARDS, accounts=1):
    found = db.get(f'rbrm_reprice_runs?select=*&id=eq.{run_id}&status=eq.requested')
    if not found: print('no such requested run'); return []
    jobs = db.get_all(f"rbrm_reprice_bills?select=id,receipt_id&run_id=eq.{run_id}&{wanted(found[0]['mode'] == 'apply')}&order=id")
    if not jobs:
        db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'status': 'done', 'started_at': now(), 'finished_at': now(), 'processed': 0, 'total': 0, 'stats': {}}); print('nothing to do'); return []
    db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'status': 'running', 'started_at': now(), 'total': len(jobs)})
    shards = split(jobs, chunk, max_shards, accounts)
    sizes = [len(s['ids'].split(',')) for s in shards]
    print(f"run {run_id}: {len(jobs)} bill(s) -> {len(shards)} parallel session(s) of {min(sizes)}-{max(sizes)} bill(s)", flush=True)
    return shards


def work(db, run_id, jobs, apply, progress=None):
    """the common loop: one SMC login, then the bills in order. Stops THIS session after STOP_AFTER_FAILED failed bills in a row."""
    R.DRY_RUN = not apply
    quiet(R.init_session, None, None, not apply)
    if not quiet(R.login): raise RuntimeError('SMC login failed')
    stats, streak = {}, 0
    print(f"{len(jobs)} bill(s), {'APPLY' if apply else 'PREVIEW'}", flush=True)
    for i, job in enumerate(jobs, 1):
        try: status = one(db, job, run_id, apply)
        except Exception as e:      # after an APPLY began, the bill may already be edited: it must be looked at
            status = 'CHECK' if apply else 'FAILED'
            db.patch(f"rbrm_reprice_bills?id=eq.{job['id']}", {'status': status, 'message': type(e).__name__})
        stats[status] = stats.get(status, 0) + 1
        streak = streak + 1 if status in ('FAILED', 'CHECK') else 0
        if progress: progress(i, stats)
        print(f'  {i}/{len(jobs)} {status}', flush=True)
        if streak >= STOP_AFTER_FAILED: raise RuntimeError(f'stopped after {streak} failed bills in a row')
    return stats


def run_shard(db, run_id, ids, tick=PROGRESS_EVERY):
    found = db.get(f'rbrm_reprice_runs?select=*&id=eq.{run_id}')
    if not found: print('no such run'); return None
    apply, ids, jobs = found[0]['mode'] == 'apply', [str(i) for i in ids], []
    for k in range(0, len(ids), 100):
        jobs += db.get(f"rbrm_reprice_bills?select=*&run_id=eq.{run_id}&id=in.({','.join(ids[k:k + 100])})&{wanted(apply)}&order=id")
    last = [0.0]
    def report(force=False):
        if not force and time.time() - last[0] < tick: return
        last[0] = time.time(); processed, _, stats = tally(db, run_id, apply)
        db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'processed': processed, 'stats': stats})
    try: return work(db, run_id, jobs, apply, lambda i, s: report())
    finally: report(True)


def finalize(db, run_id, plan_result='success', shards_result='success'):
    """close the run from the bills' own state. A planning failure or a session that stopped leaves bills untouched: the run is then 'error', never a silent 'done'."""
    found = db.get(f'rbrm_reprice_runs?select=*&id=eq.{run_id}')
    if not found or found[0]['status'] not in ('requested', 'running'): return None
    processed, todo, stats = tally(db, run_id, found[0]['mode'] == 'apply')
    body = {'processed': processed, 'stats': stats, 'finished_at': now()}
    if plan_result != 'success': body.update(status='error', error='planning failed or the run was cancelled before it started - nothing was run')
    elif todo: body.update(status='error', error=f'{todo} bill(s) were not processed: a parallel session stopped or was cancelled (session result: {shards_result})')
    else: body.update(status='done')
    db.patch(f'rbrm_reprice_runs?id=eq.{run_id}&status=in.(requested,running)', body); return body['status']


def emit(shards):
    matrix = json.dumps(shards)
    print(f'count={len(shards)}'); print(f'matrix: {len(shards)} entr(y/ies)')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as fh: fh.write(f'count={len(shards)}\nmatrix={matrix}\n')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as fh:
            fh.write(f'## Repricing plan - {len(shards)} parallel session(s)\n' + ''.join(f"- `{s['name']}` (SMC slot {s['slot']}): {len(s['ids'].split(','))} bill(s)\n" for s in shards))


def run(db, run_id):
    found = db.get(f'rbrm_reprice_runs?select=*&id=eq.{run_id}&status=eq.requested')
    if not found: print('no such requested run'); return None
    apply = found[0]['mode'] == 'apply'
    db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'status': 'running', 'started_at': now()})
    wanted = 'status=eq.PREVIEWED&apply_requested=eq.true' if apply else 'status=eq.QUEUED'
    jobs = db.get(f'rbrm_reprice_bills?select=*&run_id=eq.{run_id}&{wanted}&order=id')
    R.DRY_RUN = not apply
    quiet(R.init_session, None, None, not apply)
    if not quiet(R.login): raise RuntimeError('SMC login failed')
    stats, streak = {}, 0
    print(f"run {run_id}: {len(jobs)} bill(s), {'APPLY' if apply else 'PREVIEW'}", flush=True)
    for i, job in enumerate(jobs, 1):
        try: status = one(db, job, run_id, apply)
        except Exception as e:      # after an APPLY began, the bill may already be edited: it must be looked at
            status = 'CHECK' if apply else 'FAILED'
            db.patch(f"rbrm_reprice_bills?id=eq.{job['id']}", {'status': status, 'message': type(e).__name__})
        stats[status] = stats.get(status, 0) + 1
        streak = streak + 1 if status in ('FAILED', 'CHECK') else 0
        db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'processed': i, 'stats': stats})
        print(f'  {i}/{len(jobs)} {status}', flush=True)
        if streak >= STOP_AFTER_FAILED: raise RuntimeError(f'stopped after {streak} failed bills in a row')
    db.patch(f'rbrm_reprice_runs?id=eq.{run_id}', {'status': 'done', 'finished_at': now()})
    return stats


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    db, run_id = DB(), int(os.environ['RUN_ID'])
    abort = lambda why: db.patch(f'rbrm_reprice_runs?id=eq.{run_id}&status=in.(requested,running)', {'status': 'error', 'error': why, 'finished_at': now()})
    if '--abort' in argv: return abort('the workflow failed or was cancelled')
    env = lambda k, d: int(os.environ.get(k) or d)
    if '--plan' in argv:
        try: return emit(plan(db, run_id, env('CHUNK_SIZE', DEFAULT_CHUNK), env('MAX_SHARDS', DEFAULT_MAX_SHARDS), env('SMC_ACCOUNT_COUNT', 1)))
        except Exception as e: raise SystemExit('planning failed: ' + type(e).__name__)
    if '--shard' in argv:
        try: return run_shard(db, run_id, [x for x in os.environ['SHARD_IDS'].split(',') if x.strip()])
        except Exception as e: raise SystemExit('session stopped: ' + (str(e) if isinstance(e, RuntimeError) else type(e).__name__))
    if '--finalize' in argv: return print('run closed as:', finalize(db, run_id, os.environ.get('PLAN_RESULT', 'success'), os.environ.get('SHARDS_RESULT', 'success')))
    try: run(db, run_id)
    except Exception as e:
        abort(str(e) if isinstance(e, RuntimeError) else type(e).__name__); raise SystemExit('run failed: ' + type(e).__name__)


if __name__ == '__main__': main()
