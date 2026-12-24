# -*- coding: utf-8 -*-
"""One-time recovery of claimed bills in the ledger (audit_sf_service_lines) from the dispensed-items exports.
  1. QUANTITY  stored lines with no quantity get it from the same line of the export (matched by line_key, else receipt + item + value)
  2. MISSING   receipts the ledger does not hold at all are added with the daily sync's own rules
  3. PARTIAL   a receipt the ledger holds in part is completed only when every stored line is found in the export; otherwise it is listed, not touched
Unsubmitted rows ('N/A (Billed)') are never loaded. Default = report only.  --stage writes to sfr_stage, --apply moves staged rows into the ledger.
  python sf_claims_recover.py --new NEW.xlsx --old OLD.xlsx --ids IDS.txt --out report [--nid 2591...] [--stage] [--apply]
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY.  Run sf_recover_migration.sql first."""
import argparse, datetime as dt, json, os, re, time
import pandas as pd
import sf_ledger_incremental as L

norm = lambda s: ' '.join(str(s).lower().split())

def load_files(new, old):
    out = []
    for site, path in (('new', new), ('old', old)):
        if not path: continue
        A, _ = L.load_lines([L.read_source(path)]); A = A[A.rid_n.str.fullmatch(r'\d+')]
        out.append((site, A))
    return out

def plan(files, stored, today=None):
    """files: [(site, lines)] ; stored: DataFrame line_key, receipt_id, item_name, line_value, quantity, removed_at (piece 0 of each line)
    -> (qty {line_key: quantity}, pieces [ledger rows to add], receipts DataFrame, unresolved)"""
    today = today or dt.date.today().isoformat()
    s = stored.copy(); s['noq'] = pd.to_numeric(s.quantity, errors='coerce').fillna(0) <= 0
    by_rid = {r: g for r, g in s.groupby(s.receipt_id.astype(str))}
    qty, pieces, rows, unresolved, done = {}, [], [], 0, set()
    for site, A in files:
        A = A[~A.rid_n.isin(done)]; done |= set(A.rid_n)
        P, info, _ = L.build_pieces(A); per = {}
        for p in P: per.setdefault(p['line_key'], []).append(p)
        for rid, g in A.groupby('rid_n', sort=False):
            keys = [k for k in g.line_key if k in info]; have = by_rid.get(rid)
            fv = round(sum(info[k]['value'] for k in keys), 2)
            if have is None:
                add, state = keys, 'missing'
            else:
                free = {k: (norm(info[k]['item']), round(info[k]['value'], 2)) for k in keys}; lost = 0
                stored_keys = list(have.line_key)
                for k in stored_keys: free.pop(k, None)
                match = {k: k for k in stored_keys if k in info}
                for r in have[~have.line_key.isin(list(match))].itertuples():      # same line saved under another key
                    hit = next((k for k, sig in free.items() if sig == (norm(r.item_name), round(float(r.line_value), 2))), None)
                    if hit: match[r.line_key] = hit; free.pop(hit)
                    else: lost += 1
                for r in have[have.noq].itertuples():
                    k = match.get(r.line_key)
                    if k and info[k]['qty'] > 0: qty[r.line_key] = round(info[k]['qty'], 4)
                    else: unresolved += 1
                if not free: add, state = [], 'complete' if not lost else 'ledger_has_more'
                elif lost or have.removed_at.notna().any(): add, state = [], 'conflict'
                else: add, state = list(free), 'partial'
            for k in add:
                for p in per.get(k, []): pieces.append({**p, 'first_seen': today, 'run_id': None, 'removed_at': None, 'source_site': site, 'card_flag': None})
            lv = 0.0 if have is None else round(float(have[have.removed_at.isna()].line_value.astype(float).sum()), 2)
            rows.append({'site': site, 'receipt_id': rid, 'patient_id': L._id(g.ID_Number.iloc[0]), 'state': state, 'file_lines': len(keys), 'file_value': fv,
                         'ledger_lines': 0 if have is None else len(have), 'ledger_value': lv, 'lines_to_add': len(add)})
    return qty, pieces, pd.DataFrame(rows), unresolved

def read_ledger(store):
    """every stored line (piece 0), by primary-key cursor"""
    rows, last = [], ''
    while True:
        p = store._req('GET', 'audit_sf_service_lines?select=line_key,receipt_id,patient_id,item_name,line_value,quantity,removed_at&piece_no=eq.0'
                              f'&line_key=gt.{last}&order=line_key.asc&limit=1000').json()
        rows += p
        if len(p) < 1000: return pd.DataFrame(rows, columns=['line_key', 'receipt_id', 'patient_id', 'item_name', 'line_value', 'quantity', 'removed_at'])
        last = p[-1]['line_key']

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for f in ('--new', '--old', '--ids', '--nid'): ap.add_argument(f)
    ap.add_argument('--out', default='sf_recover_report'); ap.add_argument('--stage', action='store_true'); ap.add_argument('--apply', action='store_true')
    a = ap.parse_args(); os.makedirs(a.out, exist_ok=True)
    store = L.SupabaseStore()
    if a.new or a.old:
        L.set_overrides(store.load_overrides()); L.set_note_rules(store.load_rules())
        files = load_files(a.new, a.old); stored = read_ledger(store)
        qty, pieces, R, unresolved = plan(files, stored)
        R.to_csv(f'{a.out}/receipts.csv', index=False)
        summ = {'ledger_lines': len(stored), 'ledger_lines_without_quantity': int((pd.to_numeric(stored.quantity, errors='coerce').fillna(0) <= 0).sum()),
                'quantities_to_fill': len(qty), 'quantities_not_in_files': unresolved, 'pieces_to_add': len(pieces),
                'unsubmitted_rows_already_in_ledger': int((stored.receipt_id.astype(str) == 'N/A (Billed)').sum()),
                'receipts': R.groupby('state').agg(receipts=('receipt_id', 'size'), file_value=('file_value', 'sum'), ledger_value=('ledger_value', 'sum')).round(2).to_dict('index')}
        if a.ids:
            ids = {re.sub(r'\D', '', x) for x in open(a.ids, encoding='utf-8-sig').read().split()} - {''}
            infile = {L._id(x) for _, A in files for x in A.ID_Number}; inled = set(stored.patient_id.astype(str))
            gone = sorted(ids - infile - inled); summ.update(ids=len(ids), ids_with_no_bill_in_files_or_ledger=len(gone))
            pd.Series(gone, name='national_id').to_csv(f'{a.out}/ids_without_bills.csv', index=False)
        if a.nid:
            for site, A in files:
                m = A[A.ID_Number.map(L._id) == a.nid]
                for item, g in m.groupby('Item_Name'):
                    h = stored[stored.line_key.isin(g.line_key)]
                    print(f'{site:4} {item[:40]:40} export qty {g.Quantity.sum():g} ({len(g)} lines) | ledger qty {pd.to_numeric(h.quantity, errors="coerce").fillna(0).sum():g} ({len(h)} lines)')
        json.dump(summ, open(f'{a.out}/summary.json', 'w'), indent=1); print(json.dumps(summ, indent=1))
        if a.stage:
            staged = [{'line_key': k, 'piece_no': -1, 'data': {'quantity': q}} for k, q in qty.items()] + [{'line_key': p['line_key'], 'piece_no': p['piece_no'], 'data': p} for p in pieces]
            for i in range(0, len(staged), 1000):
                store._req('POST', 'sfr_stage?on_conflict=line_key,piece_no', data=json.dumps(staged[i:i + 1000], default=str), headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})
            print(f'staged {len(staged):,} rows')
    if a.apply:
        total = 0
        while True:
            n = store._req('POST', 'rpc/sfr_apply', data=json.dumps({'p_limit': 2000})).json(); total += n
            if not n: break
        store.refresh_daily(); print(f'applied {total:,} staged rows')

if __name__ == '__main__':
    main()
