"""The full pharmacy audit split over parallel runners: plan (one job) -> shard (N jobs at once) -> finish (one job).
Every patient belongs to exactly one shard, so the result is the same as in one job. A shard reads ONLY its patients' dispensings and ledger lines.
What the jobs hand to each other goes through the table pha_shard_io, never through workflow artifacts (patient data, public repository).
Usage: python ph_audit_shard.py plan | shard | finish | fail      Env: SHARDS, SHARD_INDEX, RUN_ID"""
import os, re, sys, json, time, datetime as dt
from urllib.parse import quote
import pandas as pd
import ph_audit_core as C
import ph_audit_run as R
import ph_audit_report as P

IN = 150          # ids per filter: keeps the request address short

def now(): return dt.datetime.utcnow().isoformat() + 'Z'
def chunks(values, n=IN):
    values = sorted(values)
    for i in range(0, len(values), n): yield values[i:i + n]
def inlist(values): return 'in.(' + quote(','.join('"' + str(v).replace('"', '') + '"' for v in values), safe=',') + ')'
def resolve(disp, code2nid):
    """the national id of every dispensing line, the same rule as ph_audit_run.prepare"""
    return [n if isinstance(n, str) and R.NID.match(n) else code2nid.get(str(c).strip()) for n, c in zip(disp.national_id, disp.patient_code)]
def manual_map(db):
    return {r['item_name']: (None if r['med_key'] in (None, '-') else r['med_key']) for r in db.get_all('pha_billed_item_map?select=item_name,med_key&source=eq.manual', keyset=None)}

def split(weights, n):
    """patients -> n groups of similar size (heaviest first into the lightest group)"""
    n = max(1, min(n, len(weights))); groups, load = [[] for _ in range(n)], [0] * n
    for k, w in sorted(weights.items(), key=lambda x: (-x[1], x[0])):
        i = load.index(min(load)); groups[i].append(k); load[i] += w
    return groups

def fail(db, rid, message):
    db.patch('pha_runs', f'id=eq.{rid}&status=eq.running', {'status': 'error', 'finished_at': now(), 'error': R.private(message)[:900]})

def plan_facts(db, log=print):
    """What the plan needs, WITHOUT reading the dispensing lines: pairs (national id as typed, pharmacy code, lines), the distinct Unique Names, the date range and the State Fund patients.
    One database aggregate (supabase/pha_plan_facts.sql) answers it in seconds. If the function is not installed yet, the lines are read as before (slow) so a run never fails for that."""
    try: f = db.rpc('pha_plan_facts')
    except R.ApiError as ex:
        if 'PGRST202' not in str(ex) and 'HTTP 404' not in str(ex): raise
        f = None
    if f is not None:
        pairs = pd.DataFrame(f['pairs'], columns=['national_id', 'patient_code', 'n']); sf = {re.sub(r'\D', '', str(x)) for x in f['sf']} - {''}
        sf |= R.load_sf_patients(db, log=log)         # the SQL function only knows the registry + billed drug lines: add the ledger patients and the hand-listed ids (the shards audit exactly this set)
        return dict(pairs=pairs, names=list(f['names']), d0=f['d0'], d1=f['d1'], lines=int(f['lines']), sf=sf, mode='aggregate')
    log('pha_plan_facts is not installed - reading every dispensing line instead (slow). Run supabase/pha_plan_facts.sql once.')
    disp = pd.DataFrame(db.get_all('pha_dispensings?select=id,patient_code,national_id,unique_name,disp_date', keyset='id'), columns=['id', 'patient_code', 'national_id', 'unique_name', 'disp_date'])
    if disp.empty: return dict(pairs=pd.DataFrame(columns=['national_id', 'patient_code', 'n']), names=[], d0=None, d1=None, lines=0, sf=R.load_sf_patients(db), mode='lines')
    nid = [x if isinstance(x, str) and x != '' else None for x in disp.national_id]
    code = [x.strip() if isinstance(x, str) and x.strip() else None for x in disp.patient_code]
    g = pd.DataFrame({'national_id': nid, 'patient_code': code}).groupby(['national_id', 'patient_code'], dropna=False).size().rename('n').reset_index()
    names = sorted({x for x in disp.unique_name if isinstance(x, str)})
    return dict(pairs=g, names=names, d0=str(disp.disp_date.min()), d1=str(disp.disp_date.max()), lines=int(len(disp)), sf=R.load_sf_patients(db), mode='lines')

def plan(db, shards, trigger='workflow_dispatch', log=print):
    """-> (run id, number of shards) ; (None, 0) when another run is active"""
    rid = R.claim_run(db, trigger, log)
    if rid is None: return None, 0
    t0 = time.time(); lap = lambda what: log(f'  plan {time.time() - t0:5.1f}s  {what}')
    try:
        R.preflight(db, log)
        facts = plan_facts(db, log); lap(f"{facts['lines']} dispensing lines counted ({facts['mode']})")
        if not facts['lines']: raise RuntimeError('no dispensing lines imported - nothing to audit (existing findings kept)')
        d0, d1 = pd.Timestamp(facts['d0']), pd.Timestamp(facts['d1'])
        top = min(pd.Timestamp.now().normalize(), d1 + pd.Timedelta(days=75)).date()
        last = db.first(f'audit_sf_service_lines?select=service_date&cat=eq.drug&removed_at=is.null&service_date=lte.{top}&order=service_date.desc')
        if not last: raise RuntimeError('no State Fund drug lines read - refusing to flag everything as unbilled (existing findings kept)')
        items = [r['item_name'] for r in db.get_all('pha_billed_item_stats?select=item_name&order=item_name.asc', keyset=None) if r.get('item_name')]
        if not items: raise RuntimeError('the billed item list is empty: run the workflow once with shards = 1, then use shards')
        mp = pd.DataFrame(db.get_all('pharmacy_patient_code_mapping?select=patient_code,patient_id,national_id_raw', keyset=None))
        pt = pd.DataFrame(db.get_all('patients?select=id,national_id,bconnect_id,financial_state', keyset='id')); manual = manual_map(db); sf = facts['sf']
        code2nid = R.code_map(mp, pt); lap(f'{len(code2nid)} patient codes, {len(pt)} patients, {len(sf)} State Fund patients')
        pairs = facts['pairs'].copy()      # the same rule as ph_audit_run.prepare, applied to the few thousand distinct pairs instead of every line
        pairs['nid'] = [n if isinstance(n, str) and R.NID.match(n) else code2nid.get(str(c).strip()) for n, c in zip(pairs.national_id, pairs.patient_code)]
        keys = sorted({k for k in (C.med_key(n) for n in facts['names']) if isinstance(k, str)})       # med_key gives None for a line without a name; never put a missing value in this set
        billed_keys = sorted({k for k in C.map_billed_names(items, keys, manual).values() if k})
        known = pairs[pairs.nid.notna()]; weights = known.groupby('nid').n.sum().to_dict()
        codes_of = {n: sorted({str(c).strip() for c in g if isinstance(c, str) and c.strip()}) for n, g in known.groupby('nid').patient_code}
        had = db.get_all('pha_findings?select=id,national_id&active=eq.true', keyset='id')
        for n in {n for n in sf if R.NID.match(n)} | {r['national_id'] for r in had}: weights[n] = weights.get(n, 0) + 1     # every ledger patient too: item totals and cleared findings
        groups = split({str(k): int(v) for k, v in weights.items()}, shards); lap(f'{len(weights)} patients to audit, split into {len(groups)} shards')
        context = {'d0': str(d0.date()), 'd1': str(d1.date()), 'reach': str(last[0]['service_date'])[:10], 'billed_keys': billed_keys, 'keys': keys}
        db.delete('pha_shard_io', f'run_id=neq.{rid}')
        for i, g in enumerate(groups):
            own = set(g); codes = sorted({c for c, n in code2nid.items() if n in own} | {c for n in own for c in codes_of.get(n, [])})
            prow = pt[pt.national_id.isin(own)] if len(pt) else pt
            db.post('pha_shard_io', [{'run_id': rid, 'shard': i, 'plan': {'nids': sorted(own), 'codes': codes, 'sf': sorted(own & sf), 'context': context,
                                      'code2nid': {c: code2nid[c] for c in codes if c in code2nid}, 'patients': R.records(prow)}, 'result': None}], on_conflict='run_id,shard')
        load = [sum(weights.get(n, 0) for n in g) for g in groups]
        lap(f'plans saved; dispensing lines per shard: min {min(load)}, max {max(load)}'); log(f'run {rid}: {len(weights)} patients in {len(groups)} shard(s)')
        return rid, len(groups)
    except Exception as ex:
        fail(db, rid, str(ex)); raise

def read_shard(db, p, log=print):
    """the dispensing lines and ledger lines of this shard's patients"""
    own, ctx = set(p['nids']), p['context']
    cols = 'id,patient_code,national_id,patient_name,unique_name,quantity,disp_date,pharmacy,total'
    lines = {}
    for field, values in (('national_id', p['nids']), ('patient_code', p['codes'])):
        for c in chunks(values):
            for r in db.get_all(f'pha_dispensings?select={cols}&{field}={inlist(c)}', keyset='id'): lines[r['id']] = r
    disp = pd.DataFrame([lines[k] for k in sorted(lines)], columns=cols.split(','))
    if len(disp): disp = disp[[n in own for n in resolve(disp, p['code2nid'])]].reset_index(drop=True)
    a = pd.Timestamp(ctx['d0']).replace(day=1) - pd.Timedelta(days=75); b = pd.Timestamp(ctx['d1']) + pd.Timedelta(days=75); billed = []
    for c in chunks(p['nids']):
        billed += db.get_all('audit_sf_service_lines?select=line_key,piece_no,patient_id,receipt_id,item_name,service_date,value,line_value,quantity,kind&cat=eq.drug&removed_at=is.null'
                             f'&service_date=gte.{a.date()}&service_date=lte.{b.date()}&patient_id={inlist(c)}', keyset=R.LINE_KEY)
    return disp, pd.DataFrame(R.with_line_qty(db, billed))

def shard(db, rid, index, log=print):
    p = db.get_all(f'pha_shard_io?select=plan&run_id=eq.{rid}&shard=eq.{index}', keyset=None)[0]['plan']
    own, ctx = sorted(p['nids']), p['context']
    disp, billed = read_shard(db, p, log); manual = manual_map(db)
    log(f'{len(own)} patients, {len(disp)} dispensing lines, {len(billed)} ledger lines')
    # the mapping of codes and categories was resolved once by the plan job
    mp = pd.DataFrame([{'patient_code': c, 'patient_id': None, 'national_id_raw': n} for c, n in p['code2nid'].items()], columns=['patient_code', 'patient_id', 'national_id_raw'])
    pt = pd.DataFrame(p['patients'], columns=['id', 'national_id', 'bconnect_id', 'financial_state'])
    keep = {}; names = sorted(billed.item_name.dropna().unique()) if len(billed) else []
    nmap = C.map_billed_names(names, ctx['keys'], manual)
    if len(disp):
        # item names are matched against ALL medication keys, not only those of this shard's patients
        d, b, _, _, st = R.prepare(disp, mp, pt, billed, {**{n: k for n, k in nmap.items() if k}, **manual}, set(p['sf']), keep, R.load_stays(db, pt, log))
    else: d, b, st = pd.DataFrame(columns=['id', 'nid', 'med_key']), pd.DataFrame(columns=['nid', 'med_key', 'date', 'value', 'qty']), {}
    if len(d): ev, fi = C.audit(d, b, keep['unmapped'], context=ctx); fi = C.enrich_findings(fi, ev, b, keep['cat_by_nid'])
    else: ev, fi = d.assign(unbilled=0.0, review=0.0), pd.DataFrame(columns=C.FIND_COLS)
    rows = fi.to_dict('records')
    previous, state = [], {}
    for c in chunks(own):
        previous += db.get_all(f'pha_findings?select=id,national_id,med_key,outcome,unbilled_value,review_value&active=eq.true&national_id={inlist(c)}', keyset='id')
        state.update({(r['national_id'], r['med_key']): r for r in db.get_all(f'pha_pair_state?select=national_id,med_key,fp&national_id={inlist(c)}', keyset=('national_id', 'med_key'))})
    status, cleared = P.changes(rows, previous)
    changed = {s: sum(1 for v in status.values() if v == s) for s in ('new', 'changed', 'same')}; changed['cleared'] = len(cleared)
    write(db, rid, d, ev, fi, state, os.environ.get('PHA_FORCE') == 'true', own)
    # what the finish job needs to rebuild the summary screens without reading the ledger
    pairs = b.groupby(['nid', 'med_key']).value.agg(['sum', 'size']).reset_index() if len(b) else pd.DataFrame()
    result = {'events': [[int(r.id), float(r.unbilled), float(r.review)] for r in ev.itertuples() if r.unbilled > 0 or r.review > 0],
              'billed': [[r.nid, r.med_key, round(float(r['sum']), 2), int(r['size'])] for _, r in pairs.iterrows()] if len(pairs) else [],
              'items': R.item_stats(billed), 'billed_nids': sorted(set(billed.patient_id.astype(str))) if len(billed) else [],
              'changed': changed, 'billed_lines': st.get('billed_lines', 0), 'billed_unmapped_lines': st.get('billed_unmapped_lines', 0)}
    db.patch('pha_shard_io', f'run_id=eq.{rid}&shard=eq.{index}', {'result': result})
    log(f'shard {index + 1}: {len(rows)} findings')

def write(db, rid, d, ev, fi, state, force, own):
    """findings and events of this shard's patients only; unchanged results are not written again"""
    pairs = set(zip(d.nid, d.med_key))
    fps = R.result_prints(pairs, fi, R.rules_version())
    dirty = {k for k, f in fps.items() if force or (state.get(k) or {}).get('fp') != f}
    removed = set(state) - set(fps)
    touched = sorted(dirty | removed)
    for c in chunks(touched, 500):                     # if this job dies half way, these pairs are written again next time
        db.post('pha_pair_state', [{'national_id': n, 'med_key': k, 'fp': '', 'res': {}} for n, k in c], on_conflict='national_id,med_key')
    out = R.records(fi.rename(columns={'nid': 'national_id'}).assign(active=True, run_id=rid)) if len(fi) else []
    db.post('pha_findings', [r for r in out if (r['national_id'], r['med_key']) in dirty], on_conflict='national_id,med_key', batch=200)
    found = set(zip(fi.nid, fi.med_key))
    for flt in R.by_patient((dirty | removed) - found): db.patch('pha_findings', flt, {'active': False})
    # findings left from before pha_pair_state existed
    for c in chunks(own):
        old = db.get_all(f'pha_findings?select=id,national_id,med_key&active=eq.true&national_id={inlist(c)}', keyset='id')
        for flt in R.by_patient({(r['national_id'], r['med_key']) for r in old} - found): db.patch('pha_findings', flt, {'active': False})
    for flt in R.by_patient(dirty | removed): db.delete('pha_events', flt)
    e = ev[[p in dirty and p in found for p in zip(ev.nid, ev.med_key)]] if len(ev) else ev
    if len(e): e = e[(e.unbilled > 0) | (e.review > 0)]
    db.post('pha_events', [{'national_id': r.nid, 'med_key': r.med_key, 'disp_date': str(r.date)[:10], 'pharmacy': r.pharmacy, 'quantity': r.quantity, 'value': round(r.value, 2),
                            'unbilled': r.unbilled, 'review': r.review} for r in e.itertuples()])
    for c in chunks(dirty, 500): db.post('pha_pair_state', [{'national_id': n, 'med_key': k, 'fp': fps[(n, k)], 'res': {}} for n, k in c], on_conflict='national_id,med_key')
    for flt in R.by_patient(removed): db.delete('pha_pair_state', flt)

def finish(db, rid, log=print):
    try:
        parts = [r['result'] for r in db.get_all(f'pha_shard_io?select=shard,result&run_id=eq.{rid}&order=shard.asc', keyset=None)]
        if not parts or any(x is None for x in parts): raise RuntimeError('a shard did not finish: summary screens left as they were')
        t0 = time.time(); disp, mp, pt, _, manual = R.load_inputs(db, log, ledger=False); log(f'  finish: {len(disp)} dispensing lines read in {time.time() - t0:.0f}s')
        keep = {}; sf = R.load_sf_patients(db) | {n for x in parts for n in x['billed_nids']}
        none = pd.DataFrame(columns=['patient_id', 'item_name', 'service_date', 'value'])
        d, _, _, keys, st = R.prepare(disp, mp, pt, none, manual, sf, keep, R.load_stays(db, pt, log))
        drugs = {n for x in parts for n in x['billed_nids']}            # prepare() had no claim lines here, so this count is made from the shards' results
        st['sf_patients_without_drug_billing'] = int(d[~d.nid.isin(drugs)].nid.nunique())
        res = {i: (u, v) for x in parts for i, u, v in x['events']}
        ev = d.assign(unbilled=[res.get(int(i), (0.0, 0.0))[0] for i in d.id], review=[res.get(int(i), (0.0, 0.0))[1] for i in d.id])
        b = pd.DataFrame([r for x in parts for r in x['billed']], columns=['nid', 'med_key', 'value', 'lines'])
        found = db.get_all('pha_findings?select=id,national_id,med_key,patient_name,patient_code,outcome,unbilled_value,review_value&active=eq.true', keyset='id')
        fi = pd.DataFrame(found, columns=['national_id', 'med_key', 'patient_name', 'patient_code', 'outcome', 'unbilled_value', 'review_value']).rename(columns={'national_id': 'nid'})
        items = pd.DataFrame([r for x in parts for r in x['items']], columns=['item_name', 'lines', 'value', 'first_date', 'last_date'])
        if len(items):
            items = items.groupby('item_name').agg(lines=('lines', 'sum'), value=('value', 'sum'), first_date=('first_date', 'min'), last_date=('last_date', 'max')).reset_index().round(2)
        stamp = now()
        db.post('pha_billed_item_map', [{'item_name': n, 'med_key': k, 'source': 'auto', 'updated_at': stamp} for n, k in C.map_billed_names(list(items.item_name), keys, manual).items() if n not in manual], on_conflict='item_name')
        db.post('pha_med_keys', d.groupby('med_key').agg(example=('unique_name', 'first'), lines=('value', 'size'), value=('value', 'sum')).reset_index().round(2).to_dict('records'), on_conflict='med_key')
        db.post('pha_billed_item_stats', [{**r, 'updated_at': stamp} for r in items.to_dict('records')], on_conflict='item_name')
        sm = C.build_summaries(keep['all'], ev, b, fi)
        for tb, flt in (('pha_coverage', 'category=not.is.null'), ('pha_patients', 'pat_key=not.is.null'), ('pha_item_summary', 'med_key=not.is.null'), ('pha_month_summary', 'month=not.is.null')):
            db.delete(tb, flt); db.post(tb, sm[tb])
        total = {k: sum(x['changed'][k] for x in parts) for k in ('new', 'changed', 'same', 'cleared')}
        st.update(shards=len(parts), billed_lines=sum(x['billed_lines'] for x in parts), billed_unmapped_lines=sum(x['billed_unmapped_lines'] for x in parts), categories=len(keep['categories']),
                  events=int(len(ev)), findings=int(len(fi)), unbilled_value=float(fi.unbilled_value.astype(float).sum()), review_value=float(fi.review_value.astype(float).sum()), keys=len(keys),
                  outcomes={str(k): int(v) for k, v in fi.outcome.value_counts().items()}, changes=total)
        db.patch('pha_runs', f'id=eq.{rid}', {'status': 'done', 'finished_at': now(), 'stats': st}); log('done', json.dumps(st))
    except Exception as ex:
        fail(db, rid, str(ex)); raise
    report(db, fi, total, st, log)
    try: db.delete('pha_shard_io', f'run_id=eq.{rid}')
    except Exception as ex: log(f'staging rows not removed (the next run removes them): {ex.__class__.__name__}')
    return st

def report(db, fi, total, st, log=print):
    """run page: totals of everything + entry detail of the 10 patients with the highest confirmed unclaimed value"""
    try:
        rows = fi.to_dict('records')
        top = list(dict.fromkeys(r['nid'] for r in sorted(rows, key=lambda r: (-P._n(r['unbilled_value']), -P._n(r['review_value']), r['nid']))))[:10]
        detail = {(r['national_id'], r['med_key']): r for r in db.get_all(f'pha_findings?select=id,national_id,med_key,dispensed_qty,billed_qty,dispensed_value,billed_value,detail&active=eq.true&national_id={inlist(top)}', keyset='id')} if top else {}
        for r in rows:
            x = detail.get((r['nid'], r['med_key'])) or {}
            r.update({k: x.get(k) for k in ('dispensed_qty', 'billed_qty', 'dispensed_value', 'billed_value', 'detail')})
        target = os.environ.get('GITHUB_STEP_SUMMARY')
        show = os.environ.get('PHA_SHOW_IDS') == 'true' or not os.environ.get('GITHUB_ACTIONS')
        with open(target or 'pha_report.md', 'a' if target else 'w', encoding='utf-8') as f: f.write(P.build(rows, None, top, st, None, show, totals=total))
    except Exception as ex: log(f'report not written: {ex.__class__.__name__}')

def output(**kv):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f: f.writelines(f'{k}={v}\n' for k, v in kv.items())

if __name__ == '__main__':
    if not os.environ.get('SUPABASE_URL') or not os.environ.get('SUPABASE_SERVICE_ROLE_KEY'): sys.exit('SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set')
    step, db = sys.argv[1], R.Rest()
    if step == 'plan':
        rid, n = plan(db, max(1, min(20, int(os.environ.get('SHARDS') or 20))), os.environ.get('PHA_TRIGGER', 'workflow_dispatch'))
        output(run_id=rid or '', count=n, matrix=json.dumps(list(range(n))))
    elif step == 'shard': shard(db, int(os.environ['RUN_ID']), int(os.environ['SHARD_INDEX']))
    elif step == 'finish': finish(db, int(os.environ['RUN_ID']))
    else: fail(db, int(os.environ['RUN_ID']), 'a shard job failed: see the workflow run. "Re-run failed jobs" is not enough, start a new run.')
