# -*- coding: utf-8 -*-
"""Every multi-date State Fund drug line next to its original note, one row per date. READ ONLY, writes an Excel file on YOUR computer.
The file holds patient data: never commit it or upload it as a workflow artifact.

  python sf_split_review.py                      # all multi-date lines
  python sf_split_review.py --check-only         # only the lines with a reason to look
  python sf_split_review.py --receipt 24140021
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY"""
import argparse, re
import pandas as pd
import sf_service_ledger as S
import ph_audit_run as R

FLAGS = {'far_date_review': 'a date is more than 92 days from the line date', 'token_skipped_as_dose': 'a number was taken as a dose, it may be a date',
         'far_or_invalid_dropped': 'an impossible date was left out', 'out_of_window_dropped': 'a date before June 2025 or in the future was left out'}
UNREAD = re.compile(r'عدد|\d+\s*\+\s*\d+(?!\s*[/\-.])')

def reasons(line, note, flags):
    """why a person should look at this line, most serious first"""
    out = []
    if line['kind'] == 'dates' and UNREAD.search(str(note or '').translate(S.AR)): out.append('the note seems to state quantities that were NOT read')
    out += [v for k, v in FLAGS.items() if k in (flags or [])]
    if line['kind'] == 'dates' and line['quantity'] < line['n']: out.append('fewer units than dates')
    return out

def rows(pieces, notes, check_only=False):
    lines = {}
    for p in pieces: lines.setdefault(p['line_key'], []).append(p)
    detail, shapes = [], {}
    for key, g in lines.items():
        if len(g) < 2: continue
        g.sort(key=lambda p: p['piece_no']); head = g[0]; n = notes.get(key) or {}
        qty, total = float(head.get('quantity') or 0), float(head.get('line_value') or 0)
        line = {'kind': head.get('kind'), 'quantity': qty, 'n': len(g)}
        why = reasons(line, n.get('notes'), n.get('flags'))
        if line['kind'] == 'dates':
            sh = shapes.setdefault(S.note_shape(n.get('notes')), [0, n.get('notes')]); sh[0] += 1
        if check_only and not why: continue
        stated = line['kind'] != 'dates'
        for p in g:
            share = float(p['value']) / total if total else 0
            detail.append({'Check': '; '.join(why), 'Receipt': head.get('receipt_id'), 'National ID': head.get('patient_id'), 'Item': head.get('item_name'),
                           'Line quantity': qty, 'Line value': total, 'Dates': len(g), 'Service date': str(p['service_date'])[:10],
                           'Quantity for this date': round(qty * share, 3) if stated else None, 'Value share': round(float(p['value']), 2),
                           'Basis': 'stated in the note' if stated else 'NOT STATED (equal value share is a placeholder)', 'Original note': n.get('notes'), 'line_key': key})
    detail.sort(key=lambda r: (not r['Check'], 'NOT read' not in r['Check'], str(r['Receipt']), r['line_key'], r['Service date']))
    shape = [{'Note shape (# = number)': k, 'Lines': v[0], 'Example': v[1]} for k, v in sorted(shapes.items(), key=lambda x: -x[1][0])]
    return detail, shape

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--check-only', action='store_true'); ap.add_argument('--receipt'); ap.add_argument('--out', default='sf_split_review.xlsx')
    a = ap.parse_args(); db = R.Rest(); flt = f'&receipt_id=eq.{int(a.receipt)}' if a.receipt else ''
    pieces = db.get_all('audit_sf_service_lines?select=line_key,piece_no,receipt_id,patient_id,item_name,kind,service_date,value,line_value,quantity&cat=eq.drug&removed_at=is.null' + flt, keyset=R.LINE_KEY)
    notes = {r['line_key']: r for r in db.get_all('audit_sf_line_notes?select=line_key,notes,flags&removed_at=is.null' + flt, keyset='line_key')}
    detail, shape = rows(pieces, notes, a.check_only)
    with pd.ExcelWriter(a.out, engine='openpyxl') as x:
        for name, data in (('Splits', detail), ('Note shapes', shape)):
            pd.DataFrame(data).to_excel(x, sheet_name=name, index=False); ws = x.sheets[name]; ws.freeze_panes = 'A2'
            if data: ws.auto_filter.ref = ws.dimensions
    print(f'{a.out}: {len(detail):,} rows, {len({r["line_key"] for r in detail}):,} lines, {len(shape):,} note shapes')

if __name__ == '__main__':
    main()
