# -*- coding: utf-8 -*-
"""Re-split stored ledger lines after a notes-parser change (DB only, no SMC login).

The daily sync rewrites a line only when its content changes, and never re-reads approved (M1) receipts,
so a parser fix alone leaves old rows as they were. This re-parses the notes and rewrites only the lines
whose service dates differ.

  python sf_reparse_notes.py                    # dry run: report + CSV, writes nothing
  python sf_reparse_notes.py --apply
  python sf_reparse_notes.py --export "exports/*.xlsb"   # also covers lines that have no row in audit_sf_line_notes
"""
import argparse, csv, datetime as dt, glob, json
import sf_service_ledger as S
import sf_ledger_incremental as L

COLS = L.PIECE_COLS + ['first_seen', 'run_id', 'removed_at', 'card_flag']


def sources(store, exports):
    """{line_key: (notes, main_date)} from the review table, plus any export files."""
    out, off = {}, 0
    while True:
        rows = store._req('GET', 'audit_sf_line_notes?select=line_key,notes,main_date&removed_at=is.null&notes=not.is.null'
                                 f'&order=line_key.asc&limit=1000&offset={off}').json()
        out.update({r['line_key']: (r['notes'], dt.date.fromisoformat(r['main_date'][:10])) for r in rows})
        off += len(rows)
        if len(rows) < 1000: break
    files = [f for p in exports for f in sorted(glob.glob(p))]
    if exports and not files: raise SystemExit('--export matched no files')
    if files:
        A, _ = L.load_lines([L.read_source(f) for f in files])
        out.update({r.line_key: (str(r.Notes), r.main) for r in A.itertuples(index=False) if r.main and S._has(r.Notes)})
    return out


def stored_pieces(store, keys):
    out = {}
    for i in range(0, len(keys), 60):
        off = 0
        while True:
            rows = store._req('GET', f"audit_sf_service_lines?select={','.join(COLS)}&removed_at=is.null&line_key=in.("
                                     + ','.join(keys[i:i + 60]) + f')&order=line_key.asc,piece_no.asc&limit=1000&offset={off}').json()
            for r in rows: out.setdefault(r['line_key'], []).append(r)
            off += len(rows)
            if len(rows) < 1000: break
    return out


def resplit(old, note, main, override=None):
    """old = stored pieces of one line (piece 0 first). -> (new pieces or None if the dates are unchanged, analysis)"""
    head = old[0]; qty = float(head.get('quantity') or 0); price = float(head['line_value'])
    a = S.analyse(note, main)
    if override is not None:
        a['toks'] = override; a['flags'].add('manual_override')
        a['kind'] = 'none' if not override else ('qty' if all(q is not None for _, q in override) else 'dates')
    al = sorted(S.allocate(main, qty, a['kind'], a['toks']), key=lambda x: x[0])
    new = [{**head, 'piece_no': i, 'kind': a['kind'], 'service_date': d.isoformat(), 'value': round(price * sh, 4),
            'main_value': round(price, 4) if i == 0 else 0.0, 'quantity': head.get('quantity') if i == 0 else 0.0}
           for i, (d, sh) in enumerate(al)]
    sig = lambda ps: sorted((str(p['service_date'])[:10], round(float(p['value']), 2)) for p in ps)
    return (None if sig(new) == sig(old) else new), a


def run(a, store=None):
    store = store or L.SupabaseStore()
    S.set_note_rules(store.load_rules()); overrides = store.load_overrides()
    src = sources(store, a.export)
    old = stored_pieces(store, sorted(src))
    changes = []
    for k, ps in old.items():
        new, an = resplit(ps, *src[k], override=overrides.get(k))
        if new: changes.append((k, ps, new, an, src[k][0]))
    print(f'{len(src):,} lines with notes | {len(old):,} found in the ledger | {len(changes):,} need a new split')
    with open(a.report, 'w', encoding='utf-8-sig', newline='') as fh:
        w = csv.writer(fh); w.writerow(['line_key', 'receipt_id', 'item', 'main_date', 'notes', 'old_dates', 'new_dates', 'review_flags'])
        for k, ps, new, an, note in changes:
            w.writerow([k, ps[0]['receipt_id'], ps[0]['item_name'], src[k][1], note, ' '.join(str(p['service_date'])[:10] for p in ps),
                        ' '.join(p['service_date'] for p in new), ' '.join(sorted(an['flags']))])
    print('report:', a.report)
    if not a.apply: print('DRY RUN - nothing written.'); return changes
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for n, (k, ps, new, an, note) in enumerate(changes, 1):
        store.insert(new)      # upsert on (line_key, piece_no) first, then trim leftovers: the line is never missing
        if len(ps) > len(new): store._req('DELETE', f'audit_sf_service_lines?line_key=eq.{k}&piece_no=gte.{len(new)}')
        store._req('PATCH', f'audit_sf_line_notes?line_key=eq.{k}', data=json.dumps(
            {'kind': an['kind'], 'flags': sorted(an['flags']), 'dates': [p['service_date'] for p in new],
             'parser_version': S.PARSER_VERSION, 'updated_at': now}), headers={'Prefer': 'return=minimal'})
        if n % 200 == 0: print(f'   {n:,}/{len(changes):,}', flush=True)
    if changes: store.refresh_daily()
    print(f'rewritten: {len(changes):,} lines')
    return changes


def main():
    ap = argparse.ArgumentParser(description='Re-split stored ledger lines with the current notes parser.')
    ap.add_argument('--apply', action='store_true', help='write the changes (default: dry run)')
    ap.add_argument('--export', nargs='*', default=[], help='dispensed-items export files (globs allowed)')
    ap.add_argument('--report', default='sf_reparse_report.csv')
    run(ap.parse_args())


if __name__ == '__main__':
    main()
