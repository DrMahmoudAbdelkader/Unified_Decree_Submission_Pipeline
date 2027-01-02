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
import contextlib, csv, datetime as dt, io, json, logging, math, os, sys, time
import requests
import re
import rbrm_core as C
import rbrm_owner_prices as O

if not os.environ.get('SMC_BASE_URL'): os.environ.pop('SMC_BASE_URL', None)     # an unset secret arrives as ''

try: import SMC_Reprice as R
except ModuleNotFoundError as e:        # the plan and finalize jobs install only `requests`: they never touch the site
    R, NO_SITE_LIBS = None, str(e)

STOP_AFTER_FAILED = 5
DEFAULT_CHUNK, DEFAULT_MAX_SHARDS, PROGRESS_EVERY = 10, 20, 15.0     # every session recounts the whole run to report progress: not every 4 s
DB_SECONDS = [0.0]                                                       # time spent waiting for the database (the rest of a bill's time is the SMC site)


class DB:
    def __init__(self):
        self.base = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1/'
        key = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.h = {'apikey': key, 'Authorization': f'Bearer {key}'}

    def call(self, method, path, body=None):
        t = time.time()
        r = requests.request(method, self.base + path, headers=self.h, json=body, timeout=60); r.raise_for_status()
        DB_SECONDS[0] += time.time() - t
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
        if cur <= new and new > 0: continue                       # nothing to lower: must not block the bill's other lines
        if qty <= 0 or not qty.is_integer() or new <= 0: raise ValueError(f"line {l['line_no']}: unusable quantity or price")
        out.append(R.Item(row_no=l['line_no'], decree=str(job['decree_number']), bill=str(job['receipt_id']), nid=nid,
                          date=str(l.get('dispensing_date') or '')[:10], name=l['item_name'] or '', code=str(l['service_code']),
                          qty=int(qty), cur=cur, new=new, warn=''))
    if not out: raise ValueError('no lines above the 2017 list')
    return out


OUT_OF_SCOPE = set()   # normalised names the owner decided have NO 2017 price (rbrm_out_of_scope_services): never repriced, never "unknown"
CATALOG = {}      # normalised name -> {'code', 'price_2017'}: the 2017 list, used only to EXPLAIN bills that have no recorded line


def need_migration(db):
    """the worker now stores a reason on every attempt: stop at once, with a clear message, if the SQL has not been run yet"""
    try: db.get('rbrm_reprice_bills?select=reason_code,reason_detail&limit=1')
    except Exception: raise RuntimeError('run rbrm_reprice_investigation.sql in the Supabase SQL editor first (the reason columns are missing)')


def load_catalog(db):
    try:
        rows = db.get_all('rbrm_catalog?select=service_code,name_ar,price_2017&order=service_code')
        CATALOG.clear()
        CATALOG.update(C.catalog([{'code': r['service_code'], 'name': r['name_ar'], 'price_2017': float(r['price_2017'])} for r in rows]))
        O.apply(CATALOG)
        print(f'{len(CATALOG)} 2017-list name(s) loaded', flush=True)
    except Exception as e:
        print('2017 list not loaded:', type(e).__name__, flush=True)
    OUT_OF_SCOPE.clear()
    try:
        OUT_OF_SCOPE.update(r['name_key'] for r in db.get_all('rbrm_out_of_scope_services?select=name_key'))
        print(f'{len(OUT_OF_SCOPE)} out-of-scope service name(s) loaded', flush=True)
    except Exception as e:
        print('out-of-scope list not loaded (run rbrm_unpriced_services.sql):', type(e).__name__, flush=True)
    OUT_OF_SCOPE.update(O.EXCLUDED_KEYS)


def reason_of(rows, warning=False):
    """-> (reason_code, {status: lines}) from the script's line results: the ONE short answer to "why is this bill not repriced?" """
    counts = {}
    for r in rows: counts[r['Status']] = counts.get(r['Status'], 0) + 1
    if warning: return 'CHANGED_SINCE_RECORDED', counts
    issues = [(counts[k], -i, code) for i, (k, code) in enumerate(((R.S_AMBIGUOUS, 'AMBIGUOUS_NAME'), (R.S_NOT_FOUND, 'ITEM_NOT_FOUND'), (R.S_MISMATCH, 'PRICE_MISMATCH'),
                                                                   (R.S_FAILED, 'EDIT_FAILED'), (R.S_UNVERIFIED, 'NOT_VERIFIED'))) if counts.get(k)]
    if issues: return max(issues)[2], counts
    if counts.get(R.S_ALREADY) and not counts.get(R.S_DRY) and not counts.get(R.S_OK): return 'ALREADY_AT_NEW_PRICE', counts
    if counts.get(R.S_OK): return 'REPRICED', counts
    if counts.get(R.S_DRY): return 'READY', counts
    return 'NO_RESULT', counts


def variance(job, before, after):
    """what the app recorded as the drop vs the drop the site really shows (both are stored so a difference can be investigated)"""
    out = {}
    if job.get('expected_before') is not None and job.get('expected_after') is not None: out['recorded_drop'] = round(float(job['expected_before']) - float(job['expected_after']), 2)
    if before is not None and after is not None: out['actual_drop'] = round(float(before) - float(after), 2)
    return out


def iso_date(t):
    m = re.search(r'(\d{1,2})[/-](\d{1,2})[/-](\d{4})', str(t or ''))
    if m: return f'{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}'
    m = re.match(r'\d{4}-\d{2}-\d{2}', str(t or ''))
    return m[0] if m else None


def diagnose(db, job, head, where, site_rows, why, monitor_items, checked_at):
    """A bill the monitor lists as refused-for-price, but with NO recorded line above the 2017 list. Read-only: nothing is edited.
    The 2017 list is in ARABIC (the receipts portal's names, which is what the monitor read and stored in rbrm_bills.site.items), while the decree
    portal page shows English names - so the lines are judged from the monitor's items (exactly what made the monitor call the bill outstanding),
    and the decree page is used only for what the site shows NOW (line count and total)."""
    lines, counts = [], {}
    for i, it in enumerate(monitor_items, 1):
        try: total = float(it.get('Price')); qty = float(it.get('Quantity')) or 1.0
        except (TypeError, ValueError): continue
        e = CATALOG.get(C.norm(it.get('Item_Name') or '', False))
        if not CATALOG: verdict = 'LIST_NOT_LOADED'
        elif not e and (str(it.get('Unit') or 'N/A').strip() != 'N/A' or 'مستلزمات' in str(it.get('Item_Name'))): verdict = 'NOT_A_SERVICE'
        elif not e and C.norm(it.get('Item_Name') or '', False) in OUT_OF_SCOPE: verdict = 'OUT_OF_SCOPE'
        elif not e: verdict = 'NOT_IN_2017_LIST'
        elif total / qty > e['price_2017'] + C.TOL / qty: verdict = 'ABOVE_2017_LIST'
        else: verdict = 'AT_OR_BELOW_2017_LIST'
        counts[verdict] = counts.get(verdict, 0) + 1
        lines.append({'bill_id': job['id'], 'run_id': job.get('run_id'), 'phase': 'diagnose', 'receipt_id': str(job['receipt_id']), 'line_no': i, 'item_code': e['code'] if e else None,
                      'item_name': it.get('Item_Name'), 'dispensing_date': iso_date(it.get('Dispensing_Date')), 'qty': qty, 'cost_before': round(total, 2),
                      'cost_after': round(qty * e['price_2017'], 2) if e and verdict == 'ABOVE_2017_LIST' else round(total, 2),
                      'expected_before': round(total, 2), 'expected_after': round(qty * e['price_2017'], 2) if e else None, 'status': verdict,
                      'detail': (f"2017 list price {e['price_2017']:g}" if e else 'not in the 2017 list') + ' · as read by the monitor'})
    if not monitor_items: code = 'MONITOR_HAS_NO_ITEMS'
    elif not CATALOG: code = 'NO_LINES_RECORDED'
    elif counts.get('ABOVE_2017_LIST'): code = 'ABOVE_LIST_NOT_RECORDED'
    elif counts.get('NOT_IN_2017_LIST'): code = 'ITEMS_NOT_IN_2017_LIST'
    else: code = 'ALREADY_AT_OR_BELOW_LIST'
    live = round(sum(num(s.cost) or 0 for s in site_rows if s.cost == s.cost), 2) if site_rows else None
    db.delete(f"rbrm_reprice_lines?bill_id=eq.{job['id']}&phase=eq.diagnose")
    if lines: db.post('rbrm_reprice_lines', lines)
    rid = str(job['receipt_id'])
    if code == 'ALREADY_AT_OR_BELOW_LIST': settle(db, rid, 'ALREADY_COMPLIANT')
    elif code == 'ABOVE_LIST_NOT_RECORDED': record_lines(db, rid, [l for l in lines if l['status'] == 'ABOVE_2017_LIST'])
    db.patch(where, {**head, 'status': 'SKIPPED', 'reason_code': code, 'lines_expected': 0, 'lines_issues': 0, 'value_before': live, 'value_after': live,
                     'reason_detail': {'lines': counts, 'live_lines': len(site_rows or []), 'monitor_items': len(monitor_items), 'monitor_checked_at': checked_at, 'note': why},
                     'message': f"{code}: " + ', '.join(f'{k}={v}' for k, v in sorted(counts.items())), 'apply_requested': False, 'preview_at': now()})
    return 'SKIPPED'


def settle(db, rid, state):
    """move a bill out of "needs repricing" as soon as the site has proved it (the monitor later confirms or corrects)"""
    db.patch(f'rbrm_bills?receipt_id=eq.{rid}&state=eq.OUTSTANDING', {'state': state, 'checked_at': now()})


def record_lines(db, rid, lines):
    """items above the list that were never recorded: record them, so the next run can reprice them"""
    rows = [{'receipt_id': rid, 'line_no': i, 'dispensing_date': l['dispensing_date'], 'item_name': l['item_name'], 'service_code': l['item_code'], 'qty': l['qty'],
             'unit_2023': round(l['cost_before'] / l['qty'], 2), 'price_2017': round(l['expected_after'] / l['qty'], 2)} for i, l in enumerate(lines, 1)]
    old, new = sum(l['cost_before'] for l in lines), sum(l['cost_after'] for l in lines)
    db.delete(f'rbrm_lines?receipt_id=eq.{rid}')
    db.post('rbrm_lines', rows)
    db.patch(f'rbrm_bills?receipt_id=eq.{rid}', {'lines_count': len(rows), 'value_2023': round(old, 2), 'value_2017': round(new, 2), 'reduction': round(old - new, 2)})


def load_code_names(db):
    """A runner starts empty, so the script could never learn which site name belongs to which service code and refused every line whose price is shared
    by several tests (AMBIGUOUS). The names now live in the database (rbrm_reprice_code_names: confirmed by earlier repriced lines, plus the hand-made
    ones) and are handed to the script as its 'manual names' file, which it trusts at once. Counts only; a failure just means the old behaviour."""
    try:
        rows = db.get_all('rbrm_reprice_code_names?select=code,site_name&order=code,site_name')
        with open(R.MANUAL_NAMES_FILE, 'w', encoding='utf-8-sig', newline='') as fh:
            w = csv.writer(fh); w.writerow(['code', 'site_name']); w.writerows((r['code'], r['site_name']) for r in rows)
        R._learned_cache['t'] = 0.0
        print(f'{len(rows)} code-name pair(s) loaded', flush=True)
    except Exception as e:
        print('code names not loaded:', type(e).__name__, flush=True)


RULES = {}      # site name (normalised) -> {'new': unit price, 'excel': {normalised Excel item names this rule stands in for}}


def load_name_rules(db):
    """Fixed prices the owner decided by SMC line name (rbrm_reprice_name_rules): e.g. every 'A S T' line is repriced to 25 whatever the Excel row says.
    Loaded once per session; a failure only means no rules."""
    RULES.clear()
    try:
        for r in db.get_all('rbrm_reprice_name_rules?select=site_name,new_unit,excel_names&active=eq.true&order=site_name'):
            RULES[R.norm_name(r['site_name'])] = {'new': float(r['new_unit']), 'excel': {R.norm_name(x) for x in (r.get('excel_names') or [])}}
        for site_name, names in O.SITE_ALIASES.items():
            rule = RULES.get(R.norm_name(site_name))
            if rule: rule['excel'] |= {R.norm_name(x) for x in names}
        print(f'{len(RULES)} name rule(s) loaded', flush=True)
    except Exception as e:
        print('name rules not loaded:', type(e).__name__, flush=True)


def apply_rules(items, site_rows, decree, rid, nid):
    """-> the items to send to the site script: one item per site line a rule covers (priced above the rule price), placed first so it takes its line,
    plus the Excel items that are not stood in for.  An Excel item is dropped only when a rule line on the SAME date and quantity takes its place."""
    if not RULES: return items
    pool, synth = list(items), []
    for k, s in enumerate(site_rows):
        rule = RULES.get(s.name_key)
        if not rule or not s.qty or s.qty <= 0 or s.cost is None or s.cost != s.cost: continue
        unit = s.cost / s.qty
        if unit <= rule['new'] + 0.005: continue                       # already at (or below) the rule price
        synth.append(R.Item(row_no=900 + k, decree=decree, bill=rid, nid=nid, date=s.date or '', name=s.name, code='NAME:' + s.name_key,
                            qty=s.qty, cur=round(unit, 4), new=rule['new'], warn=''))
        cover = next((i for i in pool if R.norm_name(i.name) in rule['excel'] and i.date == s.date and i.qty == s.qty), None)
        if cover is not None: pool.remove(cover)
    return synth + pool


def every_line(items, site_rows, decree, rid, nid):
    """A bill repeats a service (other dates, other prices) and the recorded list may hold only one of them: every live line with the
    same name as a priced one, still above that price, is repriced too.  -> items + one extra item per such line"""
    matches, _ = R.match_items(items, site_rows, R.load_learned())
    claimed, prices = {m.site.pid for m in matches if m.site}, {}
    for m in matches:      # a price-only match says nothing certain about which NAME it is
        if m.site and m.method not in ('PRICE_ONLY_ALREADY_NEW', 'PRICE_INTERCHANGEABLE'): prices.setdefault(m.site.name_key, set()).add(m.item.new)
    prices.update({R.norm_name(k): {float(v)} for k, v in O.SITE_CAPS.items()})
    extra = []
    for k, s in enumerate(site_rows):
        p = prices.get(s.name_key)
        if s.pid in claimed or not p or len(p) != 1 or not s.qty or s.cost is None or s.cost != s.cost: continue
        new, unit = next(iter(p)), s.cost / s.qty
        if unit > new + 0.005:
            extra.append(R.Item(row_no=2000 + k, decree=decree, bill=rid, nid=nid, date=s.date or '', name=s.name, code='SAME:' + s.name_key,
                                qty=s.qty, cur=round(unit, 4), new=new, warn=''))
    return items + extra


def to_snapshot(rows):
    return [{'line': str(s.pid), 'name': s.name, 'qty': str(s.qty_text), 'cost': num(s.cost) if s.cost == s.cost else None, 'date': s.date}
            for s in rows]


def snapshot(decree, rid):
    return to_snapshot(quiet(R.fetch_bill_page, decree, rid))


@contextlib.contextmanager
def reuse_first_read(decree, rid, rows):
    """the script reads the bill page again at its start: hand it the read we already made (ONCE; the after-edit check still reads the site)"""
    orig, box = R.fetch_bill_page, ([rows] if rows is not None else [])
    def read(d, r, *a, **k): return box.pop() if box and str(d) == str(decree) and str(r) == str(rid) else orig(d, r, *a, **k)
    R.fetch_bill_page = read
    try: yield
    finally: R.fetch_bill_page = orig


PRE = {'bills': {}, 'lines': {}}       # read in blocks of 100 bills per session instead of two requests per bill


def prefetch(db, jobs):
    for k in range(0, len(jobs), 100):
        ids = ','.join(str(j['receipt_id']) for j in jobs[k:k + 100])
        for b in db.get(f'rbrm_bills?select=receipt_id,state,national_id,value_2023,value_2017,checked_at,site&receipt_id=in.({ids})'): PRE['bills'][str(b['receipt_id'])] = b
        for l in db.get_all(f'rbrm_lines?select=*&receipt_id=in.({ids})&order=receipt_id,line_no'): PRE['lines'].setdefault(str(l['receipt_id']), []).append(l)


def one(db, job, run_id, apply):
    """-> the bill's new status.
    PREVIEW: reads the bill, records what an apply WOULD do, edits nothing.
    APPLY  : a bill that was previewed and is unchanged since is edited at once. A bill that was never previewed (direct apply) or that
             changed since its preview is first checked on the spot, exactly like a preview: if every line is as the app recorded it, it is
             edited; if anything differs, NOTHING is edited and its real, current state is stored as its preview with a warning, so it
             can be investigated and applied afterwards."""
    rid, decree = str(job['receipt_id']), str(job['decree_number'])
    where = f"rbrm_reprice_bills?id=eq.{job['id']}"
    bill = PRE['bills'].pop(rid, None) or (db.get(f'rbrm_bills?select=state,national_id,value_2023,value_2017,checked_at,site&receipt_id=eq.{rid}') or [{}])[0]
    site = bill.get('site') or {}
    head = {'submitted_at': str(site.get('registered_at') or '')[:10] or None, 'list_value': num(str(site.get('value') or '').replace(',', ''))}

    def stop(status, message, reason=None, detail=None):
        db.patch(where, {**head, 'status': status, 'message': message, 'apply_requested': False, 'reason_code': reason, 'reason_detail': detail}); return status

    if bill.get('state') != 'OUTSTANDING': return stop('SKIPPED', 'لم تعد الفاتورة تحتاج إعادة تسعير', 'NOT_OUTSTANDING')
    recorded = PRE['lines'].pop(rid, None) or db.get(f'rbrm_lines?receipt_id=eq.{rid}&order=line_no')
    if CATALOG:      # add what the bill still shows above the list (new prices, lines missed earlier) in THIS run, not the next one
        merged, changed = O.merge(recorded, site.get('items') or [], CATALOG)
        if changed:
            db.delete(f'rbrm_lines?receipt_id=eq.{rid}')
            recorded = [{'receipt_id': rid, **l} for l in merged]
            if recorded: db.post('rbrm_lines', recorded)
            db.patch(f'rbrm_bills?receipt_id=eq.{rid}', O.totals(merged))
    try:
        items = items_of(job, str(bill.get('national_id') or ''), recorded)
    except ValueError as e:
        if not str(e).startswith('no lines'): return stop('SKIPPED', str(e), 'UNUSABLE_LINE', {'note': str(e)})
        try: seen = quiet(R.fetch_bill_page, decree, rid)
        except Exception: seen = []                    # the live read is only extra information
        items = every_line([], seen, decree, rid, str(bill.get('national_id') or ''))
        if not items: return diagnose(db, job, head, where, seen, str(e), site.get('items') or [], bill.get('checked_at'))
    first_read = quiet(R.fetch_bill_page, decree, rid)
    before = to_snapshot(first_read)
    items = apply_rules(items, first_read, decree, rid, str(bill.get('national_id') or ''))
    items = every_line(items, first_read, decree, rid, str(bill.get('national_id') or ''))

    def one_pass(read):
        start, bills_start = len(R._RUN_ITEMS), len(R._RUN_BILLS)
        with reuse_first_read(decree, rid, read): quiet(R.process_bill, decree, rid, items)
        rows, summary = R._RUN_ITEMS[start:], (R._RUN_BILLS[bills_start:] or [{}])[-1]
        count = lambda *s: sum(r['Status'] in s for r in rows)
        lines = [{'bill_id': job['id'], 'run_id': run_id, 'phase': 'apply' if not R.DRY_RUN else 'preview', 'receipt_id': rid,
                  'line_no': r['Excel_Row'], 'site_line_id': str(r['Site_Line_ID']), 'item_code': r['Item_Code'], 'item_name': r['Item_Name_Excel'],
                  'site_item_name': r['Site_Item_Name'], 'dispensing_date': r['Dispensing_Date'] or None, 'qty': r['Qty'],
                  'cost_before': num(r['Site_Cost_Before']),
                  'cost_after': num(r['Expected_Line_After'] if r['Status'] == R.S_DRY else r['Site_Cost_After']),
                  'expected_before': r['Expected_Line_Before'], 'expected_after': r['Expected_Line_After'],
                  'status': r['Status'], 'detail': r['Detail']} for r in rows]
        return rows, summary, count, lines

    def save_preview(rows, summary, count, lines, warning=''):
        db.delete(f"rbrm_reprice_lines?bill_id=eq.{job['id']}&phase=eq.preview")
        if lines: db.post('rbrm_reprice_lines', lines)
        total = num(summary.get('Site_Lines_Total_Before'))
        if total is None: total = num(sum(x['cost'] or 0 for x in before))
        issues = count(R.S_MISMATCH, R.S_NOT_FOUND, R.S_AMBIGUOUS, R.S_FAILED, R.S_UNVERIFIED)
        result = summary.get('Bill_Result') or ''
        drop = sum((l['cost_before'] or 0) - (l['cost_after'] or 0) for l in lines if l['status'] == R.S_DRY)
        status = 'PREVIEWED' if count(R.S_DRY) else 'SKIPPED'
        code, counts = reason_of(rows, bool(warning)); why = {'lines': counts, **variance(job, total, num(total - drop))}
        db.patch(where, {**head, 'reason_code': code, 'reason_detail': why, 'result': result, 'lines_expected': len(items), 'lines_issues': issues, 'value_before': total, 'status': status,
                         'message': warning or ('ALREADY_AT_NEW_PRICE: كل البنود بالموقع بالسعر الجديد بالفعل - لا حاجة للتعديل (حدّث حالة الفاتورة)' if code == 'ALREADY_AT_NEW_PRICE' else f'{result}: {issues} issue(s)' if issues else result), 'apply_requested': False,
                         'lines_repriced': count(R.S_DRY), 'value_after': num(total - drop), 'preview': {'lines': before}, 'preview_at': now()})
        if code == 'ALREADY_AT_NEW_PRICE' and not issues: settle(db, rid, 'REPRICED_AWAITING_RESUBMIT')
        return status

    if not apply:
        return save_preview(*one_pass(first_read))

    if before != (job.get('preview') or {}).get('lines'):           # never previewed, or changed since: check it on the spot first
        why = 'تغيرت الفاتورة بعد المعاينة' if (job.get('preview') or {}).get('lines') else 'لم تُعاين من قبل'
        R.DRY_RUN = True
        try: check = one_pass(first_read)
        finally: R.DRY_RUN = False
        rows, summary, count, lines = check
        same = lambda r: (num(r['Site_Cost_Before']) is not None and num(r['Expected_Line_Before']) is not None
                          and abs(num(r['Site_Cost_Before']) - num(r['Expected_Line_Before'])) <= 0.01)
        # the site script also reprices a line whose site price is NOT the recorded one when name, date and quantity match (NAME_FORCED):
        # for a bill nobody reviewed that is exactly "something changed", so it counts as different too
        odd = [r for r in rows if r['Status'] not in (R.S_DRY, R.S_ALREADY) or (r['Status'] == R.S_DRY and not same(r))]
        if not odd and not count(R.S_DRY):       # nothing to edit and nothing odd: the site already shows the new prices - not a warning, just a fact
            return save_preview(rows, summary, count, lines)
        if odd:
            return save_preview(rows, summary, count, lines, f'⚠ لم تُنفَّذ ({why}): {len(odd)} بند يختلف عما سجله التطبيق - لم يُعدَّل شيء، وهذه معاينتها الفعلية للمراجعة')
        first_read = None                                              # the edit below reads the bill again, fresh

    rows, summary, count, lines = one_pass(first_read)
    total = num(summary.get('Site_Lines_Total_Before'))
    if total is None: total = num(sum(x['cost'] or 0 for x in before))
    issues = count(R.S_MISMATCH, R.S_NOT_FOUND, R.S_AMBIGUOUS, R.S_FAILED, R.S_UNVERIFIED)
    result = summary.get('Bill_Result') or ''
    db.delete(f"rbrm_reprice_lines?bill_id=eq.{job['id']}&phase=eq.preview")      # the apply's lines replace the provisional preview ones
    if lines: db.post('rbrm_reprice_lines', lines)
    patch = {**head, 'result': result, 'lines_expected': len(items), 'lines_issues': issues, 'value_before': total,
             'message': f'{result}: {issues} issue(s)' if issues else result}
    ok = count(R.S_OK)
    code, counts = reason_of(rows)
    patch.update(reason_code='UNEXPECTED_CHANGES' if summary.get('Unexpected_Changes') else code)
    if summary.get('Unexpected_Changes') or count(R.S_UNVERIFIED): status = 'CHECK'
    elif ok: status = 'PARTIAL' if issues else 'DONE'
    else: status = 'FAILED' if count(R.S_FAILED) or not rows else 'SKIPPED'
    after = num(summary.get('Site_Lines_Total_After'))
    patch.update(status=status, lines_repriced=ok, value_after=total if after is None else after, done_at=now(), apply_requested=False)
    patch['reason_detail'] = {'lines': counts, **variance(job, total, patch['value_after'])}
    if status in ('DONE', 'PARTIAL'):      # a second pass on a partly done bill replaces the first, keeping its original "before"
        old = db.get(f"rbrm_reprice_bills?select=id,value_before,lines_repriced&receipt_id=eq.{rid}&status=eq.PARTIAL&id=neq.{job['id']}&order=id")
        if old:
            patch.update(value_before=old[0]['value_before'], lines_repriced=ok + sum(o['lines_repriced'] or 0 for o in old))
            for o in old: db.patch(f"rbrm_reprice_bills?id=eq.{o['id']}", {'status': 'SKIPPED', 'message': 'دمجت في محاولة لاحقة'})
    db.patch(where, patch)
    if status == 'DONE' or (code == 'ALREADY_AT_NEW_PRICE' and not issues): settle(db, rid, 'REPRICED_AWAITING_RESUBMIT')
    return status


def wanted(apply):
    """the bills of a run that still await work: previews queue as QUEUED, an apply takes only previewed bills the user confirmed"""
    return 'apply_requested=eq.true&status=in.(PREVIEWED,QUEUED)' if apply else 'status=eq.QUEUED'


def tally(db, run_id, apply):
    """-> (processed, still_to_do, {status: count}) counted from the bills themselves (the one source every shard agrees on)"""
    rows = db.get_all(f'rbrm_reprice_bills?select=id,status,apply_requested&run_id=eq.{run_id}&order=id')
    waiting = (lambda r: r.get('status') in ('PREVIEWED', 'QUEUED') and bool(r.get('apply_requested'))) if apply else (lambda r: r.get('status') == 'QUEUED')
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
    if R is None: raise RuntimeError('the site libraries are not installed: ' + NO_SITE_LIBS)
    R.DRY_RUN = not apply
    quiet(R.init_session, None, None, not apply)
    need_migration(db); load_code_names(db); load_name_rules(db); load_catalog(db)
    if not quiet(R.login): raise RuntimeError('SMC login failed')
    stats, streak = {}, 0
    print(f"{len(jobs)} bill(s), {'APPLY' if apply else 'PREVIEW'}", flush=True)
    t_start, db_start = time.time(), DB_SECONDS[0]
    try: prefetch(db, jobs)
    except Exception: PRE['bills'].clear(); PRE['lines'].clear()           # a failed block read only costs speed: every bill falls back to its own reads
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
    timing(len(jobs), time.time() - t_start, DB_SECONDS[0] - db_start)
    return stats


def timing(n, total, db_s):
    """where the time of this session went (counts and seconds only): the SMC site, the database, or neither"""
    if not n: return
    line = f'timing: {n} bill(s) in {total:.0f}s = {total / n:.1f}s per bill | waiting for the database {db_s:.0f}s ({db_s / max(total, 1e-9) * 100:.0f}%) | SMC site and the rest {total - db_s:.0f}s'
    print(line, flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as fh: fh.write('### ' + line + '\n')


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
    wanted = 'apply_requested=eq.true&status=in.(PREVIEWED,QUEUED)' if apply else 'status=eq.QUEUED'
    jobs = db.get(f'rbrm_reprice_bills?select=*&run_id=eq.{run_id}&{wanted}&order=id')
    R.DRY_RUN = not apply
    quiet(R.init_session, None, None, not apply)
    need_migration(db); load_code_names(db); load_name_rules(db); load_catalog(db)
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
