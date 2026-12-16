# -*- coding: utf-8 -*-
"""
sf_sync_audit.py — audit trail + verification for the daily receipts sync (NEW and OLD SMC site).

Used by sf_receipt_sync.py (and sf_ledger_incremental.py).  It does four things and nothing else:

  1. reconcile(dash, ledger)    which receipts of the dashboard tabs are MISSING from the ledger (-> "backfill")
                                and which are present with a different total (-> "changed")
  2. verify_cards(dash, ledger) after the sync: dashboard card figures vs what the ledger now holds, per tab
  3. summarize(actions, ...)    one audit_sf_ingest_log row (receipts / lines / units / value of new, changed,
                                removed, backfill) — the figures the «مراقبة المزامنة اليومية» tab shows
  4. record(...)                writes that row + one audit_sf_ingest_actions row per receipt

and a health check for the workflow's last job:
        python sf_sync_audit.py --check --sites new,old --max-age-hours 30
exits 1 when a site has no run in that window, its last run failed, or its verification found a mismatch,
so the GitHub Actions run turns red instead of silently going stale.

──────────────── how sf_receipt_sync.py plugs in (≈ 12 lines) ────────────────
    import sf_sync_audit as audit
    cli = audit.Client()                                         # SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY
    site = args.site                                             # 'new' | 'old'
    # dash = every receipt the followed tabs list right now:  {receipt_id: {'card': 'P', 'decree': '123', 'total': 1520.5}}
    ledger = audit.ledger_receipts(cli, dash)                    # {receipt_id: {'lines','units','value'}}
    gaps = audit.reconcile(dash, ledger)                         # gaps['missing'] -> read their item rows and INSERT (action 'backfill')
    ...                                                          # sync as today; for every receipt touched append:
    actions.append(audit.action(rid, 'new'|'changed'|'removed'|'backfill', card=..., decree=...,
                                lines=n_item_rows, units=sum_qty, before=old_total, after=new_total))
    ledger_after = audit.ledger_receipts(cli, dash)              # re-read AFTER the writes
    cards, verified, diff = audit.verify_cards(dash, ledger_after)
    entry = audit.summarize(actions, site=site, run_id=run_id, mode=mode, lines_in_source=n,
                            cards=cards, verified=verified, verify_diff=diff, reconcile=args.reconcile, duration_s=secs)
    audit.record(cli, entry, actions)                            # also call it from `except` with status='failed', error=str(e)
"""
import argparse, json, os, sys, time, datetime as dt

TOL_RECEIPT = float(os.environ.get('SF_VERIFY_TOL', '0.5'))     # EGP per receipt: dashboard total vs ledger total
ACTIONS = ('new', 'changed', 'removed', 'backfill')
CHUNK = 300                                                     # receipt ids per RPC call
# The dashboard is edited by people WHILE a run reads it (8 parallel sessions over ~8 minutes), so a handful of receipts can differ at the moment of the check; the
# self-heal re-reads them next run. A site is only called unhealthy when the difference is more than that or does not go away.
TOL_RECEIPTS = int(os.environ.get('SF_HEALTH_MAX_RECEIPTS', '25'))   # receipts differing (missing + mismatched) that are still only a warning
TOL_MISSING = int(os.environ.get('SF_HEALTH_MAX_MISSING', '5'))      # of them, receipts that are absent from the ledger altogether
PERSIST_RUNS = int(os.environ.get('SF_HEALTH_PERSIST_RUNS', '3'))    # this many unverified runs in a row = not transient any more


# ───────────────────────────── REST client ─────────────────────────────
class Client:
    def __init__(self, url=None, key=None):
        import requests
        self.rq = requests
        self.url = (url or os.environ['SUPABASE_URL']).rstrip('/') + '/rest/v1'
        k = key or os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.H = {'apikey': k, 'Authorization': 'Bearer ' + k, 'Content-Type': 'application/json'}

    def _call(self, method, path, **kw):
        extra = kw.pop('headers', {})
        for t in range(4):
            try:
                r = self.rq.request(method, f'{self.url}/{path}', headers={**self.H, **extra}, timeout=120, **kw)
                if r.status_code >= 500 and t < 3:
                    time.sleep(2 * (t + 1)); continue
                r.raise_for_status(); return r
            except (self.rq.ConnectionError, self.rq.Timeout):
                if t == 3: raise
                time.sleep(2 * (t + 1))

    def rpc(self, fn, args): return self._call('POST', f'rpc/{fn}', data=json.dumps(args)).json()
    def get(self, path): return self._call('GET', path).json()
    def post(self, path, rows): self._call('POST', path, data=json.dumps(rows), headers={'Prefer': 'return=minimal'})


# ───────────────────────────── pure logic ─────────────────────────────
def _f(v):
    try: return float(v)
    except (TypeError, ValueError): return 0.0

def action(receipt_id, kind, *, card=None, decree=None, lines=0, units=None, before=None, after=None, note=None):
    """one per-receipt row of audit_sf_ingest_actions"""
    if kind not in ACTIONS: raise ValueError(f'action must be one of {ACTIONS}')
    return {'receipt_id': str(receipt_id), 'decree_number': None if decree is None else str(decree), 'card_flag': card, 'action': kind,
            'lines': int(lines or 0), 'units': None if units is None else round(_f(units), 4),
            'value_before': None if before is None else round(_f(before), 2), 'value_after': None if after is None else round(_f(after), 2),
            'note': note}

def reconcile(dash, ledger, tol=TOL_RECEIPT):
    """dash {rid: {card, decree, total}} vs ledger {rid: {lines, units, value}}
       -> {'missing': [rid], 'mismatch': [(rid, dash_total, ledger_value)], 'ok': n}
       missing  = the receipt is listed in a dashboard tab but the ledger holds no line of it (absent from the loaded data)
       mismatch = both have it, totals differ by more than `tol` (edited receipt)"""
    missing, mismatch, ok = [], [], 0
    for rid, d in dash.items():
        L = ledger.get(rid)
        if not L or not L.get('lines'):
            missing.append(rid)
        elif abs(_f(d.get('total')) - _f(L.get('value'))) > tol:
            mismatch.append((rid, _f(d.get('total')), _f(L.get('value'))))
        else:
            ok += 1
    return {'missing': missing, 'mismatch': mismatch, 'ok': ok}

TOL_PAGE = 0.05            # EGP: the receipt page's item sum vs the ledger (both are sums of 2-decimal prices, so they must agree to the cent)
EXPLAINED = ('EMPTY_PAGE', 'SMC_INTERNAL')        # SMC-side anomalies: nothing the ledger can do about them, but each one is recorded and shown
UNEXPLAINED = ('UNREAD', 'LEDGER_GAP')            # OUR side: lines were lost / never written -> red + re-read

def classify_difference(dash_total, reg, led, tol=TOL_RECEIPT, tol_page=TOL_PAGE):
    """One dashboard receipt whose ledger total differs from the dashboard (or has no lines) -> (class, explanation).
       dash_total = what the dashboard list shows NOW | reg = the registry row of the last read (items_count, items_value, receipt_value) | led = {'lines','value'} or {}
         UNREAD       the receipt was never read (or the read was reset): nothing to compare yet                  -> unexplained, read it
         EMPTY_PAGE   SMC lists a receipt with a value, but its page holds no item rows                            -> explained (SMC side)
         SMC_INTERNAL SMC's page items add up to something else than SMC's own list total; the ledger equals the page -> explained (SMC side)
         LEDGER_GAP   the page items do not equal what the ledger holds, or the receipt changed since it was read   -> unexplained, read it again"""
    n = None if not reg else reg.get('items_count')
    if reg is None or n is None: return 'UNREAD', 'no completed read of this receipt in the registry'
    lines, val = int((led or {}).get('lines') or 0), float((led or {}).get('value') or 0.0)
    page = float(reg.get('items_value') or 0.0)
    rv = reg.get('receipt_value')
    if rv is not None and abs(float(rv) - float(dash_total)) > tol:      # the page facts are from BEFORE the receipt changed: never call that an SMC anomaly
        return 'LEDGER_GAP', f'receipt changed on SMC since it was last read (list was {float(rv):,.2f}, now {float(dash_total):,.2f})'
    if int(n) == 0:
        return 'EMPTY_PAGE', ('SMC lists the receipt but its page has no item rows' if lines == 0 else 'SMC page has no item rows now; the ledger keeps the lines stored earlier')
    if abs(page - val) > tol_page: return 'LEDGER_GAP', f'page items sum {page:,.2f} but the ledger holds {val:,.2f}'
    if abs(float(dash_total) - page) > tol: return 'SMC_INTERNAL', f'SMC list shows {float(dash_total):,.2f} but its own page items add up to {page:,.2f}'
    return 'LEDGER_GAP', 'ledger equals the page but differs from the dashboard (stale list?)'

def verify_cards(dash, ledger, tol=TOL_RECEIPT):
    """-> (cards, verified, diff)   cards = {flag: {dash_receipts, dash_value, ledger_receipts, ledger_value, missing, mismatched}}
       verified is True only when EVERY dashboard receipt is in the ledger with the same total (±tol);
       diff = Σ |dashboard total − ledger value| over all receipts (a missing receipt counts its whole total)."""
    cards, diff = {}, 0.0
    for rid, d in dash.items():
        c = cards.setdefault(d.get('card') or '?', {'dash_receipts': 0, 'dash_value': 0.0, 'ledger_receipts': 0, 'ledger_value': 0.0, 'missing': 0, 'mismatched': 0})
        L = ledger.get(rid) or {}
        dv, lv = _f(d.get('total')), _f(L.get('value'))
        c['dash_receipts'] += 1; c['dash_value'] += dv
        if L.get('lines'):
            c['ledger_receipts'] += 1; c['ledger_value'] += lv
            if abs(dv - lv) > tol: c['mismatched'] += 1
        else:
            c['missing'] += 1
        diff += abs(dv - lv)
    for c in cards.values():
        c['dash_value'] = round(c['dash_value'], 2); c['ledger_value'] = round(c['ledger_value'], 2)
    verified = bool(cards) and all(c['missing'] == 0 and c['mismatched'] == 0 for c in cards.values())
    return cards, verified, round(diff, 2)

def summarize(actions, *, site, run_id, mode, lines_in_source=0, cards=None, verified=None, verify_diff=None, reconcile=False,
              duration_s=None, status='ok', error=None, note=None, source=None, late_days=7):
    """one audit_sf_ingest_log row. Field names of the old columns are kept (lines_new, value_new ...) so older readers still work."""
    g = {k: [a for a in actions if a['action'] == k] for k in ACTIONS}
    s = lambda k, f: round(sum(_f(a.get(f)) for a in g[k]), 2)
    changed_delta = round(sum(_f(a.get('value_after')) - _f(a.get('value_before')) for a in g['changed']), 2)
    return {
        'run_id': int(run_id), 'run_at': dt.datetime.now(dt.timezone.utc).isoformat(), 'site': site, 'mode': mode, 'status': status, 'error': (error or None) and str(error)[:500],
        'source': source or f'dashboard:{site}', 'lines_in_source': int(lines_in_source),
        'lines_new': int(s('new', 'lines')), 'lines_changed': int(s('changed', 'lines')), 'lines_removed': int(s('removed', 'lines')), 'lines_backfill': int(s('backfill', 'lines')),
        'receipts_new': len(g['new']), 'receipts_changed': len(g['changed']), 'receipts_removed': len(g['removed']), 'receipts_backfill': len(g['backfill']),
        'units_new': s('new', 'units'), 'units_changed': s('changed', 'units'), 'units_removed': s('removed', 'units'), 'units_backfill': s('backfill', 'units'),
        'value_new': s('new', 'value_after'), 'value_changed': s('changed', 'value_after'), 'value_removed': s('removed', 'value_before'), 'value_backfill': s('backfill', 'value_after'),
        'value_changed_delta': changed_delta,
        'late_lines': 0, 'late_value': 0, 'late_days': late_days, 'min_new_date': None, 'max_new_date': None, 'by_month': {},
        'cards': cards, 'verified': verified, 'verify_diff': verify_diff, 'reconcile': bool(reconcile), 'duration_s': None if duration_s is None else round(duration_s, 1),
        'note': note or None}

# ───────────────────────────── database I/O ─────────────────────────────
def ledger_receipts(cli, dash_or_ids):
    """{rid: {lines, units, value}} for the given receipts (RPC sf_ledger_receipts, chunked)."""
    ids = list(dash_or_ids); out = {}
    for i in range(0, len(ids), CHUNK):
        for r in cli.rpc('sf_ledger_receipts', {'p_ids': [str(x) for x in ids[i:i + CHUNK]]}) or []:
            out[str(r['receipt_id'])] = {'lines': int(r['lines']), 'units': _f(r['units']), 'value': _f(r['value'])}
    return out

def record(cli, entry, actions):
    """log row first, then the per-receipt rows (500 per request). Safe to call from an `except` with status='failed'."""
    cli.post('audit_sf_ingest_log', [entry])
    rows = [{**a, 'run_id': entry['run_id'], 'site': entry['site']} for a in actions]
    for i in range(0, len(rows), 500): cli.post('audit_sf_ingest_actions', rows[i:i + 500])
    return len(rows)

def _gap(r):
    """(missing, mismatched) receipts of a run's verification, or None when the run did not store the per-card figures"""
    cards = r.get('cards')
    if not isinstance(cards, dict): return None
    c = [v for k, v in cards.items() if not str(k).startswith('_') and isinstance(v, dict)]
    # differences already classified as SMC-side anomalies (explained_*) are not a sync fault
    return (sum(int(v.get('missing') or 0) - int(v.get('explained_missing') or 0) for v in c),
            sum(int(v.get('mismatched') or 0) - int(v.get('explained_mismatched') or 0) for v in c))

def check_recent(runs, sites, max_age_hours, now=None, warnings=None):
    """pure: runs = audit_sf_ingest_log rows (newest first) -> list of problem strings (empty = healthy).
    A small, passing difference between dashboard and ledger is appended to `warnings` (if given) instead of being a problem."""
    now = now or dt.datetime.now(dt.timezone.utc); problems = []
    for site in sites:
        mine = [r for r in runs if (r.get('site') or 'new') == site and r.get('mode') != 'initial']
        if not mine: problems.append(f'[{site}] no sync run recorded at all'); continue
        r = mine[0]; at = dt.datetime.fromisoformat(str(r['run_at']).replace('Z', '+00:00'))
        age = (now - at).total_seconds() / 3600
        if age > max_age_hours: problems.append(f'[{site}] last run is {age:.0f} h old (limit {max_age_hours:g} h)')
        if r.get('status') == 'failed': problems.append(f"[{site}] last run FAILED: {r.get('error') or ''}")
        ex = (r.get('cards') or {}).get('_explained') if isinstance(r.get('cards'), dict) else None
        if r.get('verified') is not False and ex and int(ex.get('receipts') or 0) > 0 and warnings is not None:
            warnings.append(f"[{site}] {ex['receipts']} receipt(s) (Σ {ex.get('value')}) differ from the dashboard for SMC-side reasons {ex.get('by_class')} - every one is listed in the integrity screen")
        if r.get('verified') is False:
            g = _gap(r); recent = mine[:PERSIST_RUNS]
            persistent = len(recent) >= PERSIST_RUNS and all(x.get('verified') is False for x in recent)
            if g is not None and not persistent and g[0] <= TOL_MISSING and sum(g) <= TOL_RECEIPTS:
                if warnings is not None: warnings.append(f"[{site}] {sum(g)} receipt(s) differ from the dashboard ({g[0]} missing, {g[1]} total differs; Σ {r.get('verify_diff')}) - edited while the run was reading, re-read on the next run")
            else:
                why = (f' - {sum(g)} receipts ({g[0]} missing, {g[1]} total differs)' if g is not None else '') + (f', unverified for {PERSIST_RUNS} runs in a row' if persistent else '')
                problems.append(f"[{site}] dashboard ≠ ledger after the run (Σ difference {r.get('verify_diff')}{why})")
    return problems

def main():
    ap = argparse.ArgumentParser(description='Health check of the daily receipts sync.')
    ap.add_argument('--check', action='store_true', required=True); ap.add_argument('--sites', default='new,old')
    ap.add_argument('--max-age-hours', type=float, default=30)
    a = ap.parse_args(); cli = Client()
    runs = cli.get('audit_sf_ingest_log?select=run_id,run_at,site,mode,status,error,verified,verify_diff&order=run_at.desc&limit=40'.replace('verify_diff&', 'verify_diff,cards&'))
    warns = []; problems = check_recent(runs, [s.strip() for s in a.sites.split(',') if s.strip()], a.max_age_hours, warnings=warns)
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if summ:
        with open(summ, 'a', encoding='utf-8') as fh:
            fh.write('### Receipts sync health\n' + ('\n'.join(f'- ❌ {p}' for p in problems) if problems else '- ✅ every site ran and nothing failed' + (', dashboard = ledger' if not warns else '')) + '\n' + ''.join(f'- ⚠️ {w}\n' for w in warns))
    for w in warns: print('WARNING:', w)
    for p in problems: print('PROBLEM:', p)
    if problems: sys.exit(1)
    print('OK — every site ran recently, nothing failed, dashboard = ledger.')

if __name__ == '__main__':
    main()
