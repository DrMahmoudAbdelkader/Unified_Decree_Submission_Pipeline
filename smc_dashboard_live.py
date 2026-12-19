#!/usr/bin/env python3
"""Hourly light read of the SMC dashboards (cards: count + value, paid/unpaid totals) -> smc_live_snapshots.
~8 HTTP requests per site. Reuses the login/parsers of sf_receipt_sync.py. Never writes a partial snapshot
(a missing card value would make the live totals too low) - the previous snapshot simply stays the latest."""
import argparse, datetime as dt, json, os, sys, time
import sf_receipt_sync as S

KEEP_DAYS = 90

def read_site(site, smc, d_from, d_to, log=print):
    """-> snapshot dict, or None (reason logged). `smc` needs discover_cards / card_summary / dash_figures / hid."""
    found = {k: v for k, v in (smc.discover_cards(d_from, d_to) or {}).items() if v > 0 and S.SNAP_FLAG_RE.match(k)}
    if not found: log(f'[{site}] dashboard cards could not be read - no snapshot'); return None
    stages = {}
    for flag, n in sorted(found.items()):
        summ = smc.card_summary(flag, d_from, d_to)
        if not summ or summ[1] is None: log(f'[{site}] no value for card {flag} - no snapshot'); return None
        stages[flag] = {'count': int(summ[0]), 'value': round(float(summ[1]), 2)}
    fig = smc.dash_figures or {}
    if fig.get('paid_value') is None: log(f'[{site}] paid total not on the page - no snapshot'); return None
    return {'site': site, 'hospital_id': str(smc.hid), 'stages': stages, 'paid_count': fig.get('paid_count'), 'paid_value': fig.get('paid_value'),
            'unpaid_count': fig.get('unpaid_count'), 'unpaid_value': fig.get('unpaid_value'), 'total_invoices': fig.get('total_invoices'),
            'run_id': os.environ.get('GITHUB_RUN_ID', '')}

def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--sites', default='new,old'); ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv); today = S.cairo_today(); d_to = today + dt.timedelta(days=1); ok = fail = 0; rows = []
    for site in [s for s in a.sites.split(',') if s in ('new', 'old')]:
        cred = S.credentials(site)
        if not cred: print(f'[{site}] no credentials - skipped'); continue
        base, hid, typ = S.site_settings(site); smc = S.SMC(base, cred[0], cred[1], hid, typ)
        try:
            if not smc.login_retry(): print(f'[{site}] login failed'); fail += 1; continue
            snap = read_site(site, smc, S.DATE_FROM_DEFAULT[site] if isinstance(S.DATE_FROM_DEFAULT[site], dt.date) else dt.date.fromisoformat(S.DATE_FROM_DEFAULT[site]), d_to)
        except Exception as e: print(f'[{site}] {type(e).__name__}: {str(e)[:200]}'); fail += 1; continue
        if not snap: fail += 1; continue
        print(f"[{site}] " + ' | '.join(f"{k} {v['count']:,} = {v['value']:,.0f}" for k, v in snap['stages'].items()) + f" | paid {snap['paid_value']:,.0f}")
        rows.append(snap); ok += 1
    if rows and not a.dry_run:
        import requests
        url = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1'; key = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        H = {'apikey': key, 'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
        requests.post(f'{url}/smc_live_snapshots', headers={**H, 'Prefer': 'return=minimal'}, data=json.dumps(rows), timeout=60).raise_for_status()
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)).isoformat()
        requests.delete(f'{url}/smc_live_snapshots?taken_at=lt.{cut}', headers=H, timeout=60)
    print(f'done: {ok} site(s) saved, {fail} failed'); return 1 if fail and not ok else 0

if __name__ == '__main__': sys.exit(main())
