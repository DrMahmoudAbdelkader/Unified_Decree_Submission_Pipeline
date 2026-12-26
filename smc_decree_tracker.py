#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent decree request tracker: SMC website -> decree_request_month_seed (the registry the module reads).
It does not use decree_request_cases / attempts or anything from the submission workflow.
  new request        -> details, plan, documents
  open request       -> status checked every run; details read again only when the status changes or something is missing
  closed + complete  -> final decree (number + value) / admin letter (response text) / cancelled: never read again
Results are saved in batches, so a stopped run carries on next time.
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SMC_USERNAME, SMC_PASSWORD
     START_DATE (2026-11-10), SESSIONS (10), MAX_MINUTES (320), REFETCH_ALL (true = read every request's details again)"""
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

import requests

import decree_plan_rules as P
import smc_decree_reader as S

SEED, HISTORY, RUNS = 'decree_request_month_seed', 'decree_request_status_history', 'decree_tracker_runs'
OVERRIDES, PLANS = 'decree_plan_group_overrides', 'decree_treatment_plans'
LIST_COLS = ('id,request_number,national_id,request_date,last_known_status,decree_number,decree_value,treatment_plan_text,procedure_type,'
             'plan_key,plan_group,catalog_plan_id,is_closed,detail_fetched_at')
BATCH, MISSING_LOOKUPS = 100, 300
log = logging.getLogger('decree_tracker')

def now(): return datetime.now(timezone.utc).isoformat()
def today_cairo(): return (datetime.now(timezone.utc) + timedelta(hours=2)).date()

class DB:
    def __init__(self, url=None, key=None):
        url, key = url or os.environ['SUPABASE_URL'], key or os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.base = url.rstrip('/') + '/rest/v1/'; self.s = requests.Session()
        self.s.headers.update({'apikey': key, 'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    def _do(self, method, path, **kw):
        for attempt in range(4):
            r = self.s.request(method, self.base + path, timeout=90, **kw)
            if r.status_code < 500 or attempt == 3: break
            time.sleep(3 * (attempt + 1))
        if r.status_code >= 400: raise RuntimeError(f'{method} {path.split("?")[0]} -> HTTP {r.status_code}: {r.text[:300]}')
        return r
    def all(self, table, select, flt=''):
        out = []
        while True:
            page = self._do('GET', f'{table}?select={select}{flt}&order={select.split(",")[0]}.asc&limit=1000&offset={len(out)}').json()
            out += page
            if len(page) < 1000: return out
    def upsert(self, table, rows, on_conflict):
        groups = {}                                      # PostgREST needs identical keys within one request
        for r in rows: groups.setdefault(tuple(sorted(r)), []).append(r)
        for g in groups.values():
            self._do('POST', f'{table}?on_conflict={on_conflict}', json=g, headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})
    def insert(self, table, rows):
        if rows: return self._do('POST', table, json=rows, headers={'Prefer': 'return=representation'}).json()
    def patch(self, table, flt, body): self._do('PATCH', f'{table}?{flt}', json=body, headers={'Prefer': 'return=minimal'})

# ───── pure decisions ─────
def bucket(status):
    c = S.category(status)
    if c == S.APPROVED: return 'approved'
    if c == S.LETTER: return 'admin_letter'
    s = S.norm_ar(status)
    return 'cancelled' if ('ملغ' in s or 'الغا' in s) else 'pending'

def needs_details(listed, saved, refetch=False):
    if refetch or not saved or not saved.get('detail_fetched_at'): return True
    if listed['status'] != saved.get('last_known_status'): return True
    return not saved.get('is_closed') and (bucket(listed['status']) != 'pending' or not saved.get('treatment_plan_text'))

def is_complete(b, rec):
    """closed only when the final outcome is fully captured"""
    if b == 'approved': return bool(rec.get('decree_no')) and rec.get('value') is not None
    if b == 'admin_letter': return bool(rec.get('response_text'))
    return b == 'cancelled'

def window_start(start, today, saved_rows, last_ok):
    """earliest request date this run has to list from SMC"""
    if not last_ok: return start
    open_dates = [str(r['request_date'])[:10] for r in saved_rows if not r.get('is_closed') and r.get('request_date') and str(r['request_date'])[:10] >= str(start)]
    lows = [today - timedelta(days=10), date.fromisoformat(last_ok[:10]) - timedelta(days=7)]
    if open_dates: lows.append(date.fromisoformat(min(open_dates)))
    return max(start, min(lows))

def base_row(listed, saved):
    return {'request_number': listed['request_no'], 'patient_name': listed['patient_name'] or None, 'national_id': listed['national_id'] or None,
            'request_date': listed['request_date'] or (saved or {}).get('request_date'), 'last_known_status': listed['status'],
            'status_bucket': bucket(listed['status']), 'facility': listed['facility'], 'tracker_checked_at': now(), 'last_synced_at': now()}

def plan_fields(text, procedure_type, catalog, overrides, links=None):
    row, code, how = P.match_plan(text, catalog)
    linked = (links or {}).get(P.plan_key(text))
    if linked:                                         # chosen by hand in the mapping sheet
        row, how = {'id': linked}, 'manual'
    return {'plan_code': code or None, 'plan_key': P.plan_key(text), 'catalog_plan_id': int(row['id']) if row else None, 'plan_match': how,
            'plan_group': P.classify(text, procedure_type, row, overrides)}

def detail_row(listed, saved, rec, catalog, overrides, links=None):
    # approved_value = the value in SMC's approval text. decree_value stays the official figure that decree_value_sync.py reads.
    b = bucket(listed['status'])
    row = dict(base_row(listed, saved), treatment_plan_text=rec.get('treatment_plan') or None, diagnosis=rec.get('diagnosis'), procedure_type=rec.get('procedure_type'),
               priority=rec.get('priority'), treating_facility=rec.get('treating_facility'), documents=rec.get('documents') or [], approved_value=rec.get('value'),
               decision_date=rec.get('decision_date') or None, decree_issue_date=rec.get('decree_issue_date') or None, approval_text=rec.get('approval_text') or None,
               previous_decree=rec.get('previous_decree') or None, letter_text=rec.get('response_text') or None, detail_fetched_at=now(),
               check_notes='; '.join(rec.get('notes') or [])[:500] or None, is_closed=is_complete(b, rec))
    row.update(plan_fields(row['treatment_plan_text'] or '', row['procedure_type'], catalog, overrides, links))
    if rec.get('decree_no'): row['decree_number'] = rec['decree_no']
    return row

# ───── SMC ─────
_local = threading.local()
def client():
    if not getattr(_local, 'smc', None):
        c = S.SMC(); c.login(); _local.smc = c
    return _local.smc

def list_requests(smc, start, end, ssn=''):
    rows, a = {}, start
    while a <= end:
        b = min(end, a + timedelta(days=S.REPORT_CHUNK_DAYS - 1))
        for r in smc.report(a, b, ssn): rows[r['request_no']] = r
        a = b + timedelta(days=1)
    return rows

def read_one(listed):
    return S.process(client(), listed)

# ───── run ─────
def run(db, start, sessions=10, max_minutes=320, refetch=False, smc=None, reader=read_one, today=None):
    began = time.time(); today = today or today_cairo(); stats = Counter()
    rid = db.insert(RUNS, [{'status': 'running', 'start_date': str(start)}])[0]['id']
    try:
        saved = {str(r['request_number']): r for r in db.all(SEED, LIST_COLS)}
        catalog = P.build_catalog(db.all(PLANS, 'id,website_protocol_code,website_submission_treatment_plan,mdt_treatment_plan_text,default_request_category,is_active'))
        chosen = db.all(OVERRIDES, 'plan_key,group_key,catalog_plan_id')
        overrides = {r['plan_key']: r['group_key'] for r in chosen}
        links = {r['plan_key']: int(r['catalog_plan_id']) for r in chosen if r.get('catalog_plan_id')}
        ok = db.all(RUNS, 'id,started_at', '&status=eq.done')
        low = window_start(start, today, saved.values(), ok[-1]['started_at'] if ok else None)
        smc = smc or client()
        listed = list_requests(smc, low, today)
        if not listed and (today - low).days >= 3: raise RuntimeError('SMC returned no requests at all - check the account')
        # open requests the period listing did not return: ask for them by national id
        missing = [r for n, r in saved.items() if n not in listed and not r.get('is_closed') and str(r.get('request_date') or '')[:10] >= str(low)]
        for r in missing[:MISSING_LOOKUPS]:
            if r.get('national_id'):
                found = list_requests(smc, low, today, str(r['national_id']))
                if str(r['request_number']) in found: listed[str(r['request_number'])] = found[str(r['request_number'])]
        stats.update(listed=len(listed), not_listed=sum(1 for r in missing if str(r['request_number']) not in listed))
        log.info('period %s..%s: %s requests listed', low, today, len(listed))

        history, simple, todo = [], [], []
        for n, l in listed.items():
            s = saved.get(n)
            if not s or s.get('last_known_status') != l['status']: history.append({'request_number': n, 'status': l['status']})
            if needs_details(l, s, refetch): todo.append(l)
            elif not s.get('is_closed'): simple.append(base_row(l, s))
        stats.update(new=sum(1 for n in listed if n not in saved), to_read=len(todo), unchanged_open=len(simple))
        db.upsert(SEED, simple, 'request_number')
        todo.sort(key=lambda l: l['request_date'])
        for i in range(0, len(todo), BATCH):
            if time.time() - began > max_minutes * 60:
                stats['left_for_next_run'] = len(todo) - i; break
            part, rows = todo[i:i + BATCH], []
            with ThreadPoolExecutor(max_workers=sessions) as pool:
                jobs = {pool.submit(reader, l): l for l in part}
                for job in as_completed(jobs):
                    l = jobs[job]; s = saved.get(l['request_no'])
                    try: rec = job.result()
                    except Exception as ex: rec = {'error': type(ex).__name__}
                    if rec.get('error'):
                        stats['failed'] += 1
                        # keep the status; detail_fetched_at stays empty so it is read again
                        rows.append(dict(base_row(l, s), detail_fetched_at=None, is_closed=False, check_notes=str(rec['error'])[:200]))
                        continue
                    stats['read'] += 1
                    rows.append(detail_row(l, s, rec, catalog, overrides, links))
            db.upsert(SEED, rows, 'request_number')
            log.info('saved %s of %s', min(i + BATCH, len(todo)), len(todo))
        db.insert(HISTORY, history)
        stats['reclassified'] = reclassify(db, catalog, overrides, links)
        failed_all = bool(todo) and stats['failed'] and not stats['read']
        status = 'error' if failed_all else 'partial' if stats['failed'] or stats['left_for_next_run'] else 'done'
        db.patch(RUNS, f'id=eq.{rid}', {'status': status, 'finished_at': now(), 'stats': dict(stats)})
        log.info('%s %s', status, json.dumps(stats))
        return status, stats
    except Exception as ex:
        db.patch(RUNS, f'id=eq.{rid}', {'status': 'error', 'finished_at': now(), 'stats': dict(stats, error=str(ex)[:500])})
        raise

def reclassify(db, catalog, overrides, links=None):
    """apply new rules / overrides to rows already saved"""
    changes = {}
    for r in db.all(SEED, 'id,treatment_plan_text,procedure_type,plan_key,plan_group,catalog_plan_id', '&treatment_plan_text=not.is.null'):
        f = plan_fields(r['treatment_plan_text'], r.get('procedure_type'), catalog, overrides, links)
        if (f['plan_group'], f['catalog_plan_id'], f['plan_key']) != (r.get('plan_group'), r.get('catalog_plan_id'), r.get('plan_key')):
            changes.setdefault(json.dumps(f, sort_keys=True), []).append(r['id'])
    for body, ids in changes.items():
        for i in range(0, len(ids), 200): db.patch(SEED, f'id=in.({",".join(map(str, ids[i:i + 200]))})', json.loads(body))
    return sum(map(len, changes.values()))

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if not (S.USERNAME and S.PASSWORD): sys.exit('SMC_USERNAME / SMC_PASSWORD not set')
    status, stats = run(DB(), date.fromisoformat(os.environ.get('START_DATE') or '2026-11-10'), int(os.environ.get('SESSIONS') or 10),
                        int(os.environ.get('MAX_MINUTES') or 320), os.environ.get('REFETCH_ALL') == 'true')
    if os.environ.get('GITHUB_STEP_SUMMARY'):                      # counts only: this page can be public
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(f'## Decree tracker: {status}\n\n' + ''.join(f'- {k}: {v}\n' for k, v in stats.items()))
    if status == 'error': sys.exit(1)

if __name__ == '__main__':
    main()
