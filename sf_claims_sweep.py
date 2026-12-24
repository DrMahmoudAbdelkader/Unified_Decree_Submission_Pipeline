# -*- coding: utf-8 -*-
"""Recovers claimed receipts (collected AND under collection) that the ledger lacks.
  --phase list   read SMC Claims (unpaid + paid) and each claim's printout -> sf_claim_receipts
  --phase read   open the receipts that are missing / differ / have no quantity and save their items (one of --of shards)
  --phase report counts what is still open
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY and the SMC login of the site (as in the daily sync). Run sf_claims_sweep.sql once."""
import argparse, json, re, sys, time, datetime as dt
from bs4 import BeautifulSoup
import sf_receipt_sync as S

def parse_claims(html):
    """claims list -> [{claim_id, status, invoices}]"""
    out = []
    for tr in BeautifulSoup(html, 'html.parser').find_all('tr'):
        a = tr.find('a', href=re.compile(r'PrintClaim/\d+')); td = [S.txt(x) for x in tr.find_all('td')]
        if a and len(td) >= 9: out.append({'claim_id': re.search(r'PrintClaim/(\d+)', a['href']).group(1), 'status': td[3], 'invoices': int(S.num(td[8]) or 0)})
    return out

def parse_print(html):
    """claim printout -> [{receipt_id, patient_id, decree_number, value_due, value_total}]"""
    out = []
    for table in BeautifulSoup(html, 'html.parser').find_all('table'):
        cols = None
        for tr in table.find_all('tr'):
            c = [S.ar(S.txt(x)) for x in tr.find_all(['th', 'td'])]
            if cols is None:
                find = lambda w: next((i for i, h in enumerate(c) if S.ar(w) in h), None)
                got = [find(w) for w in ('رقم الفاتورة', 'الرقم القومي', 'رقم القرار', 'المستحق', 'قيمة العلاج')]
                if got[0] is not None: cols = got
                continue
            cell = lambda i: c[i] if i is not None and i < len(c) else ''
            rid = S.digits(cell(cols[0]))
            if rid: out.append({'receipt_id': rid, 'patient_id': S.digits(cell(cols[1])), 'decree_number': S.digits(cell(cols[2])), 'value_due': S.num(cell(cols[3])), 'value_total': S.num(cell(cols[4]))})
    return out

def list_claims(smc, db, site, source='1', reprint=False, log=print):
    have = {r['claim_id']: r['n'] for r in db._req('POST', 'rpc/sf_claim_counts', data=json.dumps({'p_site': site})).json()}
    total = 0
    for status in ('1', '2'):                      # 1 = not yet paid (under collection), 2 = paid
        page = smc.request('GET', '/smc/Claims')
        tok = BeautifulSoup(page.text, 'html.parser').find('input', {'name': '__RequestVerificationToken'})
        r = smc.request('POST', '/smc/Claims', data={'__RequestVerificationToken': tok['value'] if tok else '', 'claimId': '', 'dateFrom': '0001-01-01',
                        'dateTo': (dt.date.today() + dt.timedelta(days=1)).isoformat(), 'claimStatus': status, 'decreeStatus': '', 'Sources': source})
        if r.status_code != 200: raise RuntimeError(f'claims list status {status}: HTTP {r.status_code}')
        claims = parse_claims(r.text); log(f'[{site}] claim status {status}: {len(claims)} claims, {sum(c["invoices"] for c in claims):,} invoices')
        for n, c in enumerate(claims, 1):
            if not c['invoices']: continue
            if not reprint and have.get(c['claim_id']) == c['invoices']:
                db._req('PATCH', f"sf_claim_receipts?site=eq.{site}&claim_id=eq.{c['claim_id']}", data=json.dumps({'claim_status': status})); continue
            p = smc.request('GET', f"/smc/Claims/PrintClaim/{c['claim_id']}?hId={smc.hid}", timeout=300)
            rows = {x['receipt_id']: {**x, 'site': site, 'claim_id': c['claim_id'], 'claim_status': status} for x in parse_print(p.text)} if p.status_code == 200 else {}
            if not rows: log(f"   WARNING claim {c['claim_id']}: printout not readable (lists {c['invoices']} invoices)"); continue
            if len(rows) != c['invoices']: log(f"   WARNING claim {c['claim_id']}: {len(rows)} receipts printed, {c['invoices']} listed")
            db._upsert_batches('sf_claim_receipts', 'site,claim_id,receipt_id', list(rows.values())); total += len(rows)
            log(f"   claim {c['claim_id']} ({n}/{len(claims)}): {len(rows):,} receipts saved")
    return total

def read_gaps(smc, db, reg, ctx, shard, of, chunk=40, log=print):
    after, done = '', 0
    while True:
        gaps = db._req('POST', 'rpc/sf_claim_gaps', data=json.dumps({'p_site': ctx.site, 'p_shard': shard, 'p_of': of, 'p_after': after, 'p_limit': chunk})).json()
        if not gaps: return done
        after = gaps[-1]['receipt_id']
        todo = [(g['decree_number'], {'patient_id': g['patient_id']}, {'receipt_id': g['receipt_id'], 'value': g['value_total'] or 0, 'registered_at': None}, 'BACKFILL') for g in gaps]
        df, info = S.investigate(smc, todo, ctx)
        S.apply_lines(db, df, list(info), [], ctx, {g['receipt_id']: 'CLAIM' for g in gaps})
        today = ctx.today.isoformat()
        rows = [{'receipt_id': g['receipt_id'], 'decree_number': g['decree_number'], 'patient_id': info[g['receipt_id']]['patient_id'] or g['patient_id'], 'status': 'M1', 'card': 'CLAIM',
                 'receipt_value': info[g['receipt_id']]['sum'], 'items_count': info[g['receipt_id']]['items'], 'items_value': info[g['receipt_id']]['sum'], 'claim_no': g['claim_id'],
                 'last_seen': today, 'last_investigated': today, 'removed_at': None} for g in gaps if g['receipt_id'] in info]
        if rows:
            reg.upsert_receipts(rows)
            ids = ','.join(r['receipt_id'] for r in rows)
            db._req('PATCH', f'sf_claim_receipts?site=eq.{ctx.site}&receipt_id=in.({ids})', data=json.dumps({'checked_at': today}))
        done += len(rows); log(f'[{ctx.site}] shard {shard + 1}/{of}: {done:,} receipts saved, {len(ctx.errors)} unreadable')

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--phase', choices=['list', 'read', 'report'], required=True); ap.add_argument('--site', choices=['new', 'old'], default='new')
    ap.add_argument('--shard', type=int, default=0); ap.add_argument('--of', type=int, default=1); ap.add_argument('--reprint', action='store_true')
    ap.add_argument('--sources', default='1', help='1 = state fund, 2 = waiting lists'); a = ap.parse_args()
    db = S.L.SupabaseStore()
    if a.phase == 'report':
        print(json.dumps(db._req('POST', 'rpc/sf_claim_summary', data='{}').json(), indent=1))
        try: db.refresh_daily()
        except Exception as e: print(f'daily totals not refreshed: {str(e)[:120]}')
        return 0
    base = S.parse_args(['--site', a.site]); base.stagger = 60 if a.phase == 'read' else 0
    ctx = S.new_ctx(base); smc = S.connect(base, ctx)
    if ctx.fatal: print('FATAL: ' + ctx.fatal); return 1
    if a.phase == 'list': print(f'{list_claims(smc, db, a.site, a.sources, a.reprint):,} claim receipts saved'); return 0
    try: S.L.set_overrides(db.load_overrides()); S.L.set_note_rules(db.load_rules())
    except Exception as e: print(f'WARNING: notes rules not loaded: {str(e)[:100]}')
    read_gaps(smc, db, S.SupabaseRegistry(db, a.site), ctx, a.shard, a.of)
    return 0

if __name__ == '__main__':
    sys.exit(main())
