"""Run report of the pharmacy audit (pure: no network). Written to the GitHub run page ($GITHUB_STEP_SUMMARY) or, on your own computer, to pha_report.md.
THE RUN PAGE OF A PUBLIC REPOSITORY CAN BE READ BY OTHERS: unless show_ids is on, names are left out and national id / pharmacy code are masked."""

LABEL = {'unclaimed': 'Unclaimed dispensing', 'wrong_item': 'Claimed under wrong item name', 'wrong_qty': 'Wrong quantity, value matches',
         'value_diff': 'Quantity matches, value differs', 'overclaimed': 'Claimed more than dispensed',
         'date_split': 'Totals agree, quantities per date differ'}
LIMIT = 900_000                                   # GitHub refuses a step summary above 1 MiB

def _n(v):
    try: x = float(v)
    except (TypeError, ValueError): return 0.0
    return 0.0 if x != x else x

def money(v): return f'{_n(v):,.2f}'
def qty(v): return f'{_n(v):,.3f}'.rstrip('0').rstrip('.')
def cell(v): return str('' if v is None else v).replace('|', '/').replace('\n', ' ').replace('<', '&lt;')
def table(head, rows): return ['| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head)] + ['| ' + ' | '.join(cell(c) for c in r) + ' |' for r in rows] + ['']
def tail(v, n): return '…' + str(v)[-n:] if v else '—'

def changes(findings, previous):
    """findings of this run against the active findings saved earlier -> {(nid, med): 'new' | 'changed' | 'same'}, cleared keys"""
    old = {(r['national_id'], r['med_key']): r for r in previous}
    status = {}
    for f in findings:
        k = (f['nid'], f['med_key']); o = old.get(k)
        if o is None: status[k] = 'new'
        else:
            same = o.get('outcome') == f['outcome'] and all(abs(_n(o.get(c)) - _n(f.get(c))) <= 0.01 for c in ('unbilled_value', 'review_value'))
            status[k] = 'same' if same else 'changed'
    return status, sorted(set(old) - set(status))

def _was(o):
    return f"{LABEL.get(o.get('outcome'), 'old value-only rule')}, unclaimed {money(o.get('unbilled_value'))}"

def _entry(e):
    if e.get('confirmed'): return 'UNCLAIMED'
    if e.get('wrong_item'): return f"claimed as {e['wrong_item']['item']} on {e['wrong_item']['date']}"
    if e.get('unclaimed_qty', 0) > 0: return 'doubtful: ' + '; '.join(e['doubts']) if e.get('doubts') else 'quantity not claimed'
    if abs(e.get('value_diff', 0)) > 100: return 'value differs'
    if (e.get('max_date_gap') or 0) > 2: return f"claimed {e['max_date_gap']} days apart"
    return ''

def build(findings, previous, patients, stats, sample=None, show_ids=False, totals=None):
    """findings: engine rows (dicts) ; previous: saved active findings, or None if they could not be read ; patients: national ids to detail, in order
    sample: {'asked': n, 'examined': n} in test mode, None for a full run ; totals: change counts already added up by a sharded run"""
    status, cleared = changes(findings, previous or [])
    by = {}
    for f in findings: by.setdefault(f['nid'], []).append(f)
    out = [f"## Pharmacy audit: {'TEST run, nothing saved' if sample else 'full run, saved'}", '']
    if not show_ids: out += ['Patient names are hidden and identifiers masked, because this page can be read by others. Full details are in the Pharmacy Audit module.', '']
    if sample:
        out += [f"Asked for **{sample['asked']}** patient(s) with findings. Examined {sample['examined']}; {len(by)} returned findings; {len(patients)} shown below.", '']
    scope = [f for f in findings if f['nid'] in set(patients)] if sample else findings
    counts = {}
    for f in scope:
        c = counts.setdefault(f['outcome'], [0, set(), 0.0, 0.0]); c[0] += 1; c[1].add(f['nid']); c[2] += _n(f['unbilled_value']); c[3] += _n(f['review_value'])
    out += ['### Outcomes', ''] + (table(['Outcome', 'Findings', 'Patients', 'Confirmed unclaimed (EGP)', 'Doubtful (EGP)'],
                                         [[LABEL[k], v[0], len(v[1]), money(v[2]), money(v[3])] for k in LABEL for v in [counts.get(k)] if v]) if counts else ['No findings.', ''])
    if totals is not None:
        out += ['### Change against the saved results', '', f"New: **{totals['new']}** · Changed: **{totals['changed']}** · Unchanged: **{totals['same']}** · No longer a finding: **{totals['cleared']}**", '']
    elif previous is None: out += ['Comparison with the saved results was not possible (they could not be read).', '']
    else:
        keys = {(f['nid'], f['med_key']) for f in scope}; gone = [k for k in cleared if not sample or k[0] in set(patients)]
        t = {s: sum(1 for k in keys if status[k] == s) for s in ('new', 'changed', 'same')}
        out += ['### Change against the saved results', '', f"New: **{t['new']}** · Changed: **{t['changed']}** · Unchanged: **{t['same']}** · No longer a finding: **{len(gone)}**", '']
    old = {(r['national_id'], r['med_key']): r for r in previous or []}
    size = sum(len(x) + 1 for x in out)
    for i, nid in enumerate(patients, 1):
        fs = sorted(by.get(nid, []), key=lambda f: (-_n(f['unbilled_value']), -_n(f['review_value']), f['med_key'])); f0 = fs[0] if fs else {}
        who = f"{f0.get('patient_name')} · {nid} · code {f0.get('patient_code') or '—'}" if show_ids else f"national ID {tail(nid, 4)} · pharmacy code {tail(f0.get('patient_code'), 3)}"
        block = ['<details' + (' open' if i == 1 else '') + '>', f"<summary><b>Patient {i}</b> · {cell(who)} · {len(fs)} finding(s) · confirmed unclaimed {money(sum(_n(f['unbilled_value']) for f in fs))} EGP</summary>", '']
        rows = []
        for f in fs:
            s = status[(nid, f['med_key'])]; o = old.get((nid, f['med_key']))
            note = '—' if previous is None else s if s != 'changed' else f'changed (was: {_was(o)})'
            rows.append([f['med_key'], LABEL.get(f['outcome'], f['outcome']), f"{qty(f['dispensed_qty'])} / {qty(f['billed_qty'])}", f"{money(f['dispensed_value'])} / {money(f['billed_value'])}",
                         money(f['unbilled_value']), money(f['review_value']), note])
        block += table(['Medication', 'Outcome', 'Qty disp / claimed', 'Value disp / claimed', 'Confirmed', 'Doubtful', 'Change'], rows)
        for f in fs:
            det = f.get('detail') or {}; entries = det.get('disp') or []
            block += [f"**{cell(f['med_key'])}** dispensings", ''] + table(['Date', 'Qty', 'Claimed', 'Value', 'Claimed value', 'Claim date(s)', 'Finding'],
                [[e['date'], qty(e['qty']), qty(e['claimed_qty']), money(e['value']), money(e['claimed_value']), ', '.join(e['claim_dates']), _entry(e)] for e in entries[:40]])
            if len(entries) > 40: block += [f'{len(entries) - 40} more entries not shown.', '']
        gone = [k for k in cleared if k[0] == nid]
        if gone: block += ['No longer findings: ' + ', '.join(cell(m) for _, m in gone), '']
        block += ['</details>', '']
        n = sum(len(x.encode()) + 1 for x in block)
        if size + n > LIMIT: out += [f'{len(patients) - i + 1} more patient(s) not shown: the run page is full.', '']; break
        out += block; size += n
    return '\n'.join(out) + '\n'
