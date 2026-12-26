# -*- coding: utf-8 -*-
"""Treatment plan mapping workbook: make it, then turn your edits into SQL. No database or SMC access, no patient data.
  python decree_plan_mapping.py make requests.xlsx catalog.xlsx plan_mapping.xlsx
  python decree_plan_mapping.py apply plan_mapping.xlsx plan_mapping.sql      (then run the SQL in Supabase)"""
import collections
import sys

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

import decree_plan_rules as P

HOW = {'name_code': 'name and code', 'code': 'code only', 'name': 'name only', 'none': 'not in catalog'}
HEAD = ['Treatment plan (as written on SMC)', 'Code', 'Requests', 'Final decrees', 'Approved value (EGP)', 'Matched by', 'Catalog ID', 'Catalog plan name',
        'Current group', 'YOUR group', 'YOUR catalog ID', 'Plan key (do not edit)']
WIDTH = [70, 9, 10, 10, 16, 15, 11, 55, 28, 28, 15, 30]
FILL = PatternFill('solid', fgColor='FFF2CC')

def style(ws, widths):
    for i, w in enumerate(widths): ws.column_dimensions[chr(65 + i)].width = w
    for row in ws.iter_rows():
        for c in row: c.font = Font(name='Arial', size=10, bold=c.row == 1); c.alignment = Alignment(vertical='top', wrap_text=True)
    ws.freeze_panes = 'B2'
    if ws.max_row > 1: ws.auto_filter.ref = ws.dimensions

def make(requests_file, catalog_file, out):
    rq = pd.read_excel(requests_file, sheet_name='All Requests', dtype=str).fillna('')
    cat = [r for r in pd.read_excel(catalog_file, dtype=str).fillna('').to_dict('records') if r['id'].strip()]
    catalog = P.build_catalog(cat); byid = {str(r['id']): r for r in cat}
    plans = {}
    for t, ptype, c, v in zip(rq['Treatment Plan'], rq['Procedure Type'], rq['Category'], rq['Approved Value (EGP)']):
        p = plans.setdefault(P.plan_key(t), {'texts': collections.Counter(), 'types': collections.Counter(), 'n': 0, 'final': 0, 'value': 0.0})
        p['texts'][t] += 1; p['types'][ptype] += 1; p['n'] += 1
        if c == 'Final Decree': p['final'] += 1; p['value'] += float(v or 0)
    rows = []
    for key, p in plans.items():
        text = p['texts'].most_common(1)[0][0]; row, code, how = P.match_plan(text, catalog)
        group = P.classify(text, p['types'].most_common(1)[0][0], row)
        rows.append([text, code, p['n'], p['final'], round(p['value'], 2), HOW[how], int(row['id']) if row else None,
                     byid[str(row['id'])]['website_submission_treatment_plan'] if row else '', P.GROUPS[group], None, None, key])
    rows.sort(key=lambda r: -r[2])
    wb = Workbook(); info = wb.active; info.title = 'How to use'
    for line in ('Fill only the two yellow columns, on either plan sheet (a plan that is on both: fill it on "Not mapped").',
                 'YOUR group: pick from the list to move the plan to another group.',
                 'YOUR catalog ID: the id from the "Catalog" sheet, to link the plan to one of your saved plans.',
                 'Example: YOUR group = علاج موجه (حقن), YOUR catalog ID = 1442. Leave a cell empty to keep it as it is.',
                 'Then: python decree_plan_mapping.py apply plan_mapping.xlsx plan_mapping.sql and run the SQL in Supabase.',
                 'Counts come from the SMC requests extracted for 01-12-2026 to 26-12-2026.'):
        info.append([line])
    style(info, [110]); info.freeze_panes = None; info.auto_filter.ref = None
    groups = wb.create_sheet('Groups'); groups.append(['Group', 'Key'])
    for k, v in P.GROUPS.items(): groups.append([v, k])
    style(groups, [32, 22])
    for name, data in (('Not mapped', [r for r in rows if r[5] == HOW['none']]), ('All plans', rows)):
        ws = wb.create_sheet(name, 1 if name == 'Not mapped' else 2); ws.append(HEAD)
        for r in data: ws.append(r)
        style(ws, WIDTH)
        dv = DataValidation(type='list', formula1=f'=Groups!$A$2:$A${len(P.GROUPS) + 1}', allow_blank=True); ws.add_data_validation(dv)
        dv.add(f'J2:J{ws.max_row}')
        for row in ws.iter_rows(min_row=2, min_col=10, max_col=11):
            for c in row: c.fill = FILL
        for c in ws['E'][1:]: c.number_format = '#,##0.00'
    ref = wb.create_sheet('Catalog'); ref.append(['Catalog ID', 'Code', 'Plan name', 'Reception name', 'Cancer type'])
    for r in cat:
        ref.append([int(r['id']), r['website_protocol_code'], r['website_submission_treatment_plan'], r['reception_display_name'], r['cancer_type_group']])
    style(ref, [11, 9, 70, 60, 30])
    wb.save(out)
    return rows

def q(v): return "'" + str(v).replace("'", "''") + "'"

def changes(path):
    """-> {plan key: (group key, catalog id or None)} from the yellow columns"""
    wb = load_workbook(path, read_only=True, data_only=True); key_of = {v: k for k, v in P.GROUPS.items()}; out = {}
    for name in ('All plans', 'Not mapped'):                 # "Not mapped" is read last: it wins
        for r in wb[name].iter_rows(min_row=2, values_only=True):
            r = list(r) + [None] * (len(HEAD) - len(r))
            current, group, link, key = r[8], r[9], r[10], r[11]
            if not key or not (group or link): continue
            g = key_of.get(str(group or current).strip())
            if not g: raise SystemExit(f'unknown group "{group}" for plan key {key}')
            out[key] = (g, int(float(link)) if link not in (None, '') else None)
    return out

def apply(path, out):
    data = changes(path)
    lines = [f'-- {len(data)} plan(s) changed by hand. The tracker applies catalog links on its next run; groups change at once.']
    for key, (group, link) in data.items():
        lines.append(f'insert into public.decree_plan_group_overrides (plan_key, group_key, catalog_plan_id) values ({q(key)}, {q(group)}, {link if link else "null"}) '
                     f'on conflict (plan_key) do update set group_key = excluded.group_key, catalog_plan_id = coalesce(excluded.catalog_plan_id, decree_plan_group_overrides.catalog_plan_id), updated_at = now();')
        lines.append(f'update public.decree_request_month_seed set plan_group = {q(group)}' + (f", catalog_plan_id = {link}, plan_match = 'manual'" if link else '') + f' where plan_key = {q(key)};')
    with open(out, 'w', encoding='utf-8') as f: f.write('\n'.join(lines) + '\n')
    print(f'{out}: {len(data)} plan(s)')

if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == 'make': make(*sys.argv[2:])
    elif len(sys.argv) == 4 and sys.argv[1] == 'apply': apply(*sys.argv[2:])
    else: sys.exit(__doc__)
