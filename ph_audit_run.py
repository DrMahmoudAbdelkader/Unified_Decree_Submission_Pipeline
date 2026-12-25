"""Pharmacy audit runner (DB only, no SMC login). Reads pha_dispensings + audit_sf_service_lines, writes pha_findings / pha_events / pha_billed_item_map / pha_med_keys.
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY. Safe: never wipes findings when its inputs look empty; review marks (status / note) are never touched."""
import os, re, sys, json, math, time, hashlib, datetime as dt
from urllib.parse import quote
import numpy as np
import pandas as pd
import ph_audit_core as C
import ph_audit_report as P

NID = re.compile(r'^\d{14}$')
WAITS = (5, 20, 60)        # seconds between retries: a 504 means the database is busy, and a few seconds is not enough for it to recover
LINE_KEY = ('service_date', 'line_key', 'piece_no')     # cursor for the ledger; matches the index in ph-audit-index.sql

# every column this runner WRITES; checked against the live tables before any work starts (see preflight)
EXPECT = {
    'pha_runs': 'status trigger started_at finished_at stats error',
    'pha_findings': 'national_id med_key patient_name patient_code pharmacies first_date last_date dispensed_value unbilled_value review_value unbilled_events billed_value active run_id '
                    'fin_category dispensed_lines billed_lines last_billed_date max_single_value dispensed_qty '
                    'outcome billed_qty qty_gap value_gap confirmed_qty detail',
    'pha_events': 'national_id med_key disp_date pharmacy quantity value unbilled review',
    'pha_billed_item_map': 'item_name med_key source updated_at',
    'pha_med_keys': 'med_key example lines value',
    'pha_billed_item_stats': 'item_name lines value first_date last_date updated_at',
    'pha_coverage': 'category status patients lines value',
    'pha_patients': 'pat_key national_id patient_code patient_name fin_category scope lines items dispensed_value billed_value unbilled_value review_value findings first_date last_date pharmacies',
    'pha_item_summary': 'med_key example lines patients dispensed_value billed_value unbilled_value review_value findings billed_lines',
    'pha_month_summary': 'month pharmacy status lines value unbilled review',
}

class ApiError(RuntimeError):
    """an HTTP error from the REST layer, WITH PostgREST's own explanation (the bare 'HTTPError 400' hid it)"""

def py(v):
    """one value -> something JSON can carry. pandas hands over NaN / NaT / pd.NA / numpy scalars; json.dumps writes NaN as the bare token NaN,
    which is NOT valid JSON, so PostgREST rejects the whole batch with 400 'Empty or invalid json'. Missing -> null."""
    if v is None or v is pd.NA or v is pd.NaT: return None
    if isinstance(v, np.generic): v = v.item()
    if isinstance(v, float): return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(v, (dt.datetime, dt.date)): return v.isoformat()
    if isinstance(v, dict): return {k: py(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)): return [py(x) for x in v]
    return v

def wire(rows):
    """the exact bytes sent to the REST layer; allow_nan=False makes any value py() missed fail HERE with a clear error instead of as a remote 400"""
    return json.dumps(py(rows), default=str, allow_nan=False)

def records(df): return [{k: py(v) for k, v in r.items()} for r in df.to_dict('records')]

def private(text):
    """error texts end up in the public run log: no national id in them"""
    return re.sub(r'(?<!\d)\d{14}(?!\d)', '*' * 14, text)

class Rest:
    def __init__(self):
        import requests
        self.rq, self.url = requests, os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1'; k = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.H = {'apikey': k, 'Authorization': 'Bearer ' + k, 'Content-Type': 'application/json'}
    def _do(self, m, path, **kw):
        hdr = {**self.H, **kw.pop('headers', {})}                       # built ONCE: the old loop popped the headers on try 1, so a retry lost its Prefer header
        for t in range(len(WAITS) + 1):
            try:
                r = self.rq.request(m, f'{self.url}/{path}', headers=hdr, timeout=180, **kw)
                if r.status_code >= 500 and t < len(WAITS): time.sleep(WAITS[t]); continue
                if r.status_code >= 400: raise ApiError(private(f'{m} {path[:140]} -> HTTP {r.status_code}: {str(r.text)[:600]}'))
                return r
            except (self.rq.ConnectionError, self.rq.Timeout):
                if t == len(WAITS): raise
                time.sleep(WAITS[t])
    def schema(self):
        """{table: {columns}} from PostgREST's OpenAPI document; None when this endpoint does not serve it"""
        try:
            defs = (self._do('GET', '').json() or {}).get('definitions') or {}
            return {t: set((d.get('properties') or {}).keys()) for t, d in defs.items()} or None
        except Exception: return None
    def get_after(self, path, cols, page=1000):
        """cursor paging over several columns: every page starts where the last one ended, so page 200 costs the same as page 1 (offset paging re-reads all earlier rows)"""
        rows, last = [], None
        q_ = lambda v: quote('"' + str(v).replace('\\', '\\\\').replace('"', '\\"') + '"', safe='')
        while True:
            q = f"{path}&order={','.join(c + '.asc' for c in cols)}&limit={page}"
            if last:
                alts = []
                for i, c in enumerate(cols):
                    eq = [f'{k}.eq.{q_(last[k])}' for k in cols[:i]] + [f'{c}.gt.{q_(last[c])}']
                    alts.append(eq[0] if len(eq) == 1 else f"and({','.join(eq)})")
                q += f"&{cols[0]}=gte.{last[cols[0]]}&or=({','.join(alts)})"
            try: p = self._do('GET', q).json()
            except ApiError as ex:
                if 'HTTP 50' in str(ex) and page > 125: page //= 2; continue      # ask for less and go on from the same place
                raise
            rows += p
            if len(p) < page: return rows
            last = p[-1]
    def get_all(self, path, keyset=None, page=1000):
        if isinstance(keyset, tuple): return self.get_after(path, keyset, page)
        rows, last = [], None
        while True:
            q = f'{path}&limit={page}' + (f'&order={keyset}.asc' + (f'&{keyset}=gt.{last}' if last is not None else '') if keyset else f'&offset={len(rows)}')
            p = self._do('GET', q).json()
            if not p: return rows
            rows += p; last = p[-1][keyset] if keyset else None
            if len(p) < page: return rows
    def rpc(self, fn, body=None):
        """call a database function (the plan job uses one aggregate instead of downloading every dispensing line)"""
        return self._do('POST', f'rpc/{fn}', data=json.dumps(body or {})).json()
    def first(self, path):
        """exactly one request for at most one row (get_all pages on until a page comes back short)"""
        return self._do('GET', path + '&limit=1').json()[:1]
    def post(self, table, rows, on_conflict=None, batch=1000):
        for i in range(0, len(rows), batch):
            self._do('POST', table + (f'?on_conflict={on_conflict}' if on_conflict else ''), data=wire(rows[i:i + batch]),
                     headers={'Prefer': 'return=minimal' + (',resolution=merge-duplicates' if on_conflict else '')})
    def patch(self, table, filt, body): self._do('PATCH', f'{table}?{filt}', data=wire(body), headers={'Prefer': 'return=minimal'})
    def delete(self, table, filt): self._do('DELETE', f'{table}?{filt}')

class Sample:
    """TEST MODE: the same run on a few patients. Reads are real; NOTHING is written (rows are only converted to JSON, so a bad value still fails)."""
    def __init__(self, db, n, log=print):
        self.db, self.log = db, log
        recent = db._do('GET', 'pha_dispensings?select=national_id&order=id.desc&limit=1000').json()
        cand = list(dict.fromkeys(r['national_id'] for r in recent if NID.match(str(r.get('national_id') or ''))))[:200]
        if not cand: raise RuntimeError('test mode: no national id in the latest dispensing lines')
        hit = db._do('GET', f"audit_sf_service_lines?select=patient_id&cat=eq.drug&removed_at=is.null&patient_id=in.({','.join(cand)})&limit=1000").json()
        billed = {str(r['patient_id']) for r in hit}
        self.asked = n; self.ids = ([c for c in cand if c in billed] or cand)[:min(n * 8, 200)]      # most patients have no finding: examine more than asked
        log(f'TEST MODE: examining {len(self.ids)} patient(s) to show {n} with findings, nothing will be saved')
    def check_full_query(self, a, b):
        """two small pages of the FULL run's ledger query: its speed and its cursor are what the sample filter would otherwise hide"""
        q = (f'audit_sf_service_lines?select=line_key,piece_no,service_date&cat=eq.drug&removed_at=is.null&service_date=gte.{a}&service_date=lte.{b}'
             f"&order={','.join(c + '.asc' for c in LINE_KEY)}&limit=50")
        t = time.time(); p = self.db._do('GET', q).json()
        if p:
            x = p[-1]; k = quote('"' + str(x['line_key']) + '"', safe=''); d = x['service_date']
            self.db._do('GET', q + f"&service_date=gte.{d}&or=(service_date.gt.{d},and(service_date.eq.{d},line_key.gt.{k}),and(service_date.eq.{d},line_key.eq.{k},piece_no.gt.{x['piece_no']}))")
        self.log(f'full-run ledger query: two pages in {time.time() - t:.1f}s')
    def schema(self): return self.db.schema()
    def get_all(self, path, keyset=None, page=1000):
        tb, ids = path.split('?')[0], ','.join(self.ids)
        if tb == 'pha_runs': return [{'id': 0}] if path.startswith('pha_runs?select=id&') else []
        if tb == 'pha_dispensings': path += f'&national_id=in.({ids})'
        if tb in ('audit_sf_service_lines', 'audit_sf_receipts'): path += f'&patient_id=in.({ids})'
        if tb == 'pha_findings': path += f'&national_id=in.({ids})'
        t = time.time(); rows = self.db.get_all(path, keyset=keyset, page=page)
        self.log(f'read {tb}: {len(rows)} rows in {time.time() - t:.1f}s'); return rows
    def post(self, table, rows, on_conflict=None, batch=1000): wire(rows); self.log(f'would write {table}: {len(rows)} rows')
    def patch(self, table, filt, body): wire(body)
    def delete(self, table, filt): pass

def load_inputs(db, log=print, ledger=True):
    disp = pd.DataFrame(db.get_all('pha_dispensings?select=id,patient_code,national_id,patient_name,unique_name,quantity,disp_date,pharmacy,total', keyset='id'))
    mp = pd.DataFrame(db.get_all('pharmacy_patient_code_mapping?select=patient_code,patient_id,national_id_raw', keyset=None))
    pt = pd.DataFrame(db.get_all('patients?select=id,national_id,bconnect_id,financial_state', keyset='id'))      # bconnect_id = the pharmacy system's own patient code
    billed, d0, d1 = [], disp.disp_date.min() if len(disp) else None, disp.disp_date.max() if len(disp) else None
    if len(disp) and ledger:
        a, b = pd.Timestamp(d0).replace(day=1) - pd.Timedelta(days=75), pd.Timestamp(d1) + pd.Timedelta(days=75)    # bills may sit up to 60 days away
        if hasattr(db, 'check_full_query'): db.check_full_query(a.date(), b.date())
        billed = db.get_all(f'audit_sf_service_lines?select=line_key,piece_no,patient_id,receipt_id,item_name,service_date,value,line_value,quantity,kind&cat=eq.drug&removed_at=is.null'
                            f'&service_date=gte.{a.date()}&service_date=lte.{b.date()}', keyset=LINE_KEY)
        billed = with_line_qty(db, billed)
    manual = {r['item_name']: (None if r['med_key'] in (None, '-') else r['med_key']) for r in db.get_all('pha_billed_item_map?select=item_name,med_key&source=eq.manual', keyset=None)}
    return disp, mp, pt, pd.DataFrame(billed), manual

def load_sf_patients(db, log=print):
    """THE State Fund rule: whoever has ANY receipt in the saved State Fund data is a State Fund patient. -> set of national ids (digits only)
    Three sources, all read-only, a missing one is only a warning:
      1. the receipts registry (audit_sf_receipts.patient_id)         - only receipts the dashboard sync has READ carry a patient
      2. every patient with a stored ledger line of ANY kind / date    - rpc pha_ledger_patients (service-only patients, receipts outside the dispensing window)
      3. pha_scope_ids: national ids listed by hand as claimed        - patients whose bills are not in the ledger yet (e.g. the claimed-ids list)"""
    clean = lambda ids: {re.sub(r'\D', '', str(i)) for i in ids if i} - {''}
    rows = db.get_all('audit_sf_receipts?select=patient_id&removed_at=is.null&order=source_site.asc,receipt_id.asc', keyset=None)
    reg, ledger, listed = clean(r.get('patient_id') for r in rows), set(), set()
    try:
        got = db.rpc('pha_ledger_patients')
        ledger = clean((x.get('patient_id') if isinstance(x, dict) else x) for x in (got or []))
    except Exception as e: log(f'WARNING: ledger patients not read ({type(e).__name__}: {str(e)[:100]}) - run pha_scope_migration.sql; the registry + billed drug lines decide')
    try: listed = clean(r.get('national_id') for r in db.get_all('pha_scope_ids?select=national_id', keyset=None))
    except Exception as e: log(f'note: pha_scope_ids not readable ({type(e).__name__}) - no hand-listed State Fund patients')
    sf = reg | ledger | listed
    log(f'State Fund patients: registry {len(reg):,} | ledger {len(ledger):,} | listed {len(listed):,} -> {len(sf):,} together')
    return sf

def code_map(mp, pt):
    """pharmacy patient code -> national id"""
    code2nid = {}
    if len(mp):
        pid2n = dict(zip(pt.id.astype(str), pt.national_id.astype(str))) if len(pt) else {}
        for r in mp.itertuples():
            n = pid2n.get(str(r.patient_id)) or str(r.national_id_raw or '')
            if NID.match(n or ''): code2nid[str(r.patient_code).strip()] = n
    if len(pt) and 'bconnect_id' in pt:                      # the patients table itself maps B-Connect code -> patient (a code the mapping table lacks is still found)
        for c, n in zip(pt.bconnect_id, pt.national_id):
            c, n = str(c or '').strip(), str(n or '')
            if c and c.lower() not in ('nan', 'none') and NID.match(n): code2nid.setdefault(re.sub(r'\.0$', '', c), n)
    return code2nid

def load_stays(db, pt, log=print):
    """ICU and BMT admissions of State Fund patients (financial category 4, or not filled) from the admission module."""
    units = {'العناية المركزة': 'icu', 'زرع النخاع': 'bmt'}
    try:
        dep = {r['id']: units[str(r.get('name_ar') or '').strip()] for r in db.get_all('departments?select=id,name_ar', keyset='id') if str(r.get('name_ar') or '').strip() in units}
        if len(set(dep.values())) < 2: raise RuntimeError('ICU / BMT departments not found in departments - audit stopped, admitted patients would be flagged')
        rows = db.get_all('patient_admissions?select=id,patient_id,department_id,check_in_date,check_out_date,financial_category_id'
                          f"&department_id=in.({','.join(str(i) for i in dep)})&or=(check_out_date.is.null,check_out_date.gte.{C.ICU_TRACK_FROM})", keyset='id')
    except KeyError: log('no admission tables: ICU / BMT holds skipped'); return []
    nid = {str(i): str(n) for i, n in zip(pt['id'], pt['national_id'])} if len(pt) else {}
    return [{'nid': nid.get(str(r['patient_id'])), 'unit': dep[r['department_id']], 'start': r.get('check_in_date'), 'end': r.get('check_out_date')}
            for r in rows if r.get('department_id') in dep and r.get('financial_category_id') in (4, None)]

def prepare(disp, mp, pt, billed, manual, sf_nids=(), keep=None, stays=()):
    """-> events input, billed input, name map, stats"""
    st = {'dispensing_lines': int(len(disp))}
    code2nid = code_map(mp, pt)
    fin = {}                                            # national id -> financial category (patients.financial_state, kept in step with the category by a trigger)
    if len(pt) and 'financial_state' in pt:
        fin = {str(n): str(c).strip() for n, c in zip(pt.national_id, pt.financial_state) if isinstance(c, str) and c.strip()}
    a = disp.copy(); a['nid'] = [n if isinstance(n, str) and NID.match(n) else code2nid.get(str(c).strip()) for n, c in zip(a.national_id, a.patient_code)]
    billed_nids = set(billed.patient_id.astype(str)) if len(billed) else set()          # anyone with a billed State Fund drug line
    sf = set(sf_nids) | billed_nids                                                       # State Fund patient = has a receipt (or a billed drug line, which is a receipt too)
    a['cat'] = [C.UNIDENT_CAT if not isinstance(n, str) else fin.get(n, C.UNKNOWN_CAT) for n in a.nid]      # financial category: information only, it no longer decides anything
    a['scope'] = ['unidentified' if not isinstance(n, str) else ('audited' if n in sf else 'out_of_scope') for n in a.nid]
    st['unidentified_lines'] = int((a.scope == 'unidentified').sum()); d = a[a.scope != 'unidentified'].copy()
    st['no_unique_name_lines'] = int(d.unique_name.isna().sum() + (d.unique_name.astype(str).str.strip() == '').sum())    # raw-built rows whose item is not in the catalogue yet
    d['med_key'] = d.unique_name.map(C.med_key); st['no_key_lines'] = int(d.med_key.isna().sum()); d = d[d.med_key.notna()]
    d['value'] = pd.to_numeric(d.total, errors='coerce'); st['unpriced_lines'] = int(d.value.isna().sum()); d = d[d.value.notna() & (d.value != 0)]                                              # negative = a return: netted by the engine
    d = d.rename(columns={'disp_date': 'date'}); d['quantity'] = pd.to_numeric(d.quantity, errors='coerce')
    keys = sorted(d.med_key.unique()); names = sorted(billed.item_name.dropna().unique()) if len(billed) else []
    nmap = C.map_billed_names(names, keys, manual)
    b = billed.assign(med_key=billed.item_name.map(nmap), qty=piece_qty(billed)) if len(billed) else pd.DataFrame(columns=['patient_id', 'item_name', 'service_date', 'value', 'med_key', 'qty', 'receipt_id'])
    b = b.rename(columns={'patient_id': 'nid', 'service_date': 'date', 'item_name': 'item', 'receipt_id': 'receipt'}); b['nid'] = b.nid.astype(str); b['value'] = pd.to_numeric(b.value, errors='coerce').fillna(0)
    st['billed_lines'] = int(len(b)); st['billed_unmapped_lines'] = int(b.med_key.isna().sum())
    not_drug = {n for n, k in manual.items() if k is None}                              # mapped by a person to '-': never a candidate for a wrong item name
    if keep is not None: keep['unmapped'] = b[b.med_key.isna() & ~b.item.isin(not_drug)].reset_index(drop=True)
    b = b[b.med_key.notna()]
    st['dispensed_non_sf_value'] = round(float(d[d.scope == 'out_of_scope'].value.sum()), 2)      # not tested: the national id has no receipt in the State Fund receipts
    st['out_of_scope_lines'] = int((d.scope == 'out_of_scope').sum()); st['out_of_scope_patients'] = int(d[d.scope == 'out_of_scope'].nid.nunique())
    st['sf_patients_without_drug_billing'] = int(d[(d.scope == 'audited') & ~d.nid.isin(billed_nids)].nid.nunique()); st['sf_patients_known'] = len(sf)    # have receipts, but no drug is billed to them
    if keep is not None:
        full = disp.copy(); full['nid'] = a.nid; full['cat'] = a.cat; full['scope'] = a.scope; full['med_key'] = full.unique_name.map(C.med_key)
        full['value'] = pd.to_numeric(full.total, errors='coerce'); full = full.rename(columns={'disp_date': 'date'})
        full['status'] = np.select([full.scope == 'unidentified', full.med_key.isna(), full.value.isna() | (full.value <= 0), full.scope == 'out_of_scope'], ['unidentified', 'no_key', 'unpriced', 'out_of_scope'], 'audited')
        keep.update(all=full, cat_by_nid=fin, categories=sorted(set(a.cat) - {C.UNIDENT_CAT}), billed_stats=item_stats(billed))
    d = C.mark_holds(d[d.scope == 'audited'], stays)
    st['held_lines'] = {str(k): int(v) for k, v in d.hold.value_counts().items()}; st['held_value'] = round(float(d[d.hold.notna()].value.sum()), 2)
    return d.reset_index(drop=True), b.reset_index(drop=True), nmap, keys, st

def with_line_qty(db, rows):
    """A line's quantity sits on piece 0. When that piece's date is outside the loaded period, read it separately,
    otherwise the line's other dates would have no quantity."""
    q0 = {r['line_key']: r.get('quantity') for r in rows if r.get('piece_no') == 0}
    missing = sorted({r['line_key'] for r in rows} - set(q0))
    for i in range(0, len(missing), 80):
        for r in db.get_all('audit_sf_service_lines?select=line_key,piece_no,quantity&piece_no=eq.0&line_key=in.(' + ','.join(missing[i:i + 80]) + ')', keyset='line_key'):
            if r.get('piece_no') == 0: q0[r['line_key']] = r.get('quantity')
    return [{**r, 'line_qty': q0.get(r['line_key'])} for r in rows]        # copies: the rows that were read are never edited

def piece_qty(billed):
    """the ledger keeps a line's quantity on its first piece only: give every note-dated piece its share (by value)"""
    if 'quantity' not in billed or 'line_key' not in billed: return billed.quantity if 'quantity' in billed else np.nan
    q = pd.to_numeric(billed.quantity, errors='coerce')
    total = pd.to_numeric(billed.line_qty, errors='coerce') if 'line_qty' in billed else billed.line_key.map(q[billed.piece_no == 0].groupby(billed.line_key).first())
    if 'line_value' not in billed: return q
    lv = pd.to_numeric(billed.line_value, errors='coerce'); v = pd.to_numeric(billed.value, errors='coerce')
    share = (v / lv).where(lv != 0)
    return (total * share).where(share.notna(), q)

def item_stats(billed):
    """per billed item name: lines, value, first / last date - feeds the mapping screen (the old query grouped 460k rows on every open and timed out)"""
    if not len(billed): return []
    x = billed.assign(v=pd.to_numeric(billed.value, errors='coerce').fillna(0.0), l=(billed.piece_no == 0).astype(int) if 'piece_no' in billed else 1)
    g = x.groupby('item_name').agg(lines=('l', 'sum'), value=('v', 'sum'), first_date=('service_date', 'min'), last_date=('service_date', 'max')).reset_index()
    g['value'] = g.value.round(2); g['lines'] = g.lines.astype(int); g['first_date'] = g.first_date.astype(str).str[:10]; g['last_date'] = g.last_date.astype(str).str[:10]
    return g.to_dict('records')

def preflight(db, log=print):
    """BEFORE any heavy work: every column the runner writes must exist. One message listing every gap, instead of a 400 per table after minutes of work."""
    sc = db.schema() if hasattr(db, 'schema') else None
    if not sc: log('schema check skipped (the endpoint serves no OpenAPI document)'); return
    gaps = []
    for t, cols in EXPECT.items():
        if t not in sc: gaps.append(f'{t}: table not exposed'); continue
        gone = [c for c in cols.split() if c not in sc[t]]
        if gone: gaps.append(f'{t}: missing column(s) {", ".join(gone)}')
    if gaps: raise RuntimeError('schema mismatch - ' + ' | '.join(gaps))

# ───── incremental writing: only (patient, medication) pairs whose result changed are written again ─────
def saved_findings(db, log=print):
    """the active findings as they are BEFORE this run writes anything (for the report); None when they cannot be read"""
    try: return db.get_all('pha_findings?select=id,national_id,med_key,outcome,unbilled_value,review_value&active=eq.true', keyset='id')
    except Exception as ex: log(f'saved findings not readable, no comparison in the report: {ex.__class__.__name__}'); return None

def report(db, fi, previous, st, log=print):
    """write the run report; a failure here never fails the audit"""
    try:
        rows = fi.to_dict('records'); sample = None
        order = list(dict.fromkeys(r['nid'] for r in rows))                 # engine order: biggest confirmed unclaimed first
        if isinstance(db, Sample):
            # show different kinds of outcome, not only the biggest amounts
            pick = []
            for kind in P.LABEL:
                n = next((r['nid'] for r in rows if r['outcome'] == kind and r['nid'] not in pick), None)
                if n and len(pick) < db.asked: pick.append(n)
            order = (pick + [n for n in order if n not in pick])[:db.asked]; sample = {'asked': db.asked, 'examined': len(db.ids)}
        else: order = order[:10]
        target = os.environ.get('GITHUB_STEP_SUMMARY')
        show = os.environ.get('PHA_SHOW_IDS') == 'true' or not os.environ.get('GITHUB_ACTIONS')
        text = P.build(rows, previous, order, st, sample, show)
        with open(target or 'pha_report.md', 'a' if target else 'w', encoding='utf-8') as f: f.write(text)
        log('report written to ' + ('the run page (Summary)' if target else 'pha_report.md'))
    except Exception as ex: log(f'report not written: {ex.__class__.__name__}: {ex}')

def rules_version():
    return hashlib.sha256(b''.join(open(p, 'rb').read() for p in (C.__file__, __file__))).hexdigest()

def result_prints(pairs, fi, rules):
    """{(nid, med_key): fingerprint of what was concluded}. The whole audit is recomputed every run (one claim can affect several medications);
    only pairs whose conclusion changed are written."""
    res = {(r['nid'], r['med_key']): json.dumps(py(r), default=str, sort_keys=True) for r in fi.to_dict('records')}
    return {k: hashlib.sha1((rules + res.get(k, '')).encode()).hexdigest() for k in pairs}

def load_state(db):
    """what the last successful run saw and concluded; None when the table does not exist (then every run is a full one)"""
    try: rows = db.get_all('pha_pair_state?select=national_id,med_key,fp,res', keyset=('national_id', 'med_key'))
    except KeyError: return None
    except ApiError as ex:
        if 'PGRST205' in str(ex) or 'HTTP 404' in str(ex): return None
        raise
    return {(r['national_id'], r['med_key']): r for r in rows}

def by_patient(pairs):
    """-> PostgREST filters, one per patient"""
    g = {}
    for n, k in pairs: g.setdefault(n, []).append(k)
    for n, ks in g.items():
        yield f"national_id=eq.{n}&med_key=in.({quote(','.join(chr(34) + k + chr(34) for k in sorted(ks)), safe=',')})"

def claim_run(db, trigger, log=print):
    """-> id of the pha_runs row now marked 'running', or None when there is nothing to do"""
    runs = db.get_all('pha_runs?select=id,status,started_at,requested_at&order=id.desc&limit=1', keyset=None)[:1]
    cur = runs[0] if runs and runs[0]['status'] == 'requested' else None
    if runs and runs[0]['status'] == 'running' and os.environ.get('PHA_SINGLE') == '1':     # the workflow runs one full audit at a time, so this row belongs to a dead run
        log(f"run {runs[0]['id']} was left as 'running' - closing it")
        db.patch('pha_runs', f"id=eq.{runs[0]['id']}", {'status': 'error', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z', 'error': 'run stopped before finishing'})
        runs = [{**runs[0], 'status': 'error'}]
    if runs and runs[0]['status'] == 'running' and runs[0].get('started_at') and (dt.datetime.utcnow() - dt.datetime.fromisoformat(runs[0]['started_at'].replace('Z', '')[:19])).total_seconds() < 1800:
        log('another run is active - exit'); return None
    if not cur and trigger == 'schedule':                  # the 3-hourly poll: nothing was requested -> recompute only if the last good run is older than 6 h
        ok = db.get_all('pha_runs?select=finished_at&status=eq.done&order=id.desc&limit=1', keyset=None)[:1]
        if ok and ok[0].get('finished_at') and (dt.datetime.utcnow() - dt.datetime.fromisoformat(ok[0]['finished_at'].replace('Z', '')[:19])).total_seconds() < 6 * 3600:
            log('no request and a fresh run exists - skip'); return None
    now = dt.datetime.utcnow().isoformat() + 'Z'
    if cur: db.patch('pha_runs', f"id=eq.{cur['id']}", {'status': 'running', 'started_at': now}); rid = cur['id']
    else:
        db.post('pha_runs', [{'status': 'running', 'trigger': trigger, 'started_at': now}]); rid = db.get_all('pha_runs?select=id&order=id.desc&limit=1', keyset=None)[0]['id']
    return rid

def run(db, trigger='schedule', log=print):
    rid = claim_run(db, trigger, log)
    if rid is None: return None
    now = dt.datetime.utcnow().isoformat() + 'Z'
    try:
        preflight(db, log)
        disp, mp, pt, billed, manual = load_inputs(db, log)
        if disp.empty: raise RuntimeError('no dispensing lines imported - nothing to audit (existing findings kept)')
        if billed.empty: raise RuntimeError('no State Fund drug lines read - refusing to flag everything as unbilled (existing findings kept)')
        sf, keep = load_sf_patients(db), {}
        if not sf: log('WARNING: audit_sf_receipts returned no national ids - State Fund patients are recognised only through their billed drug lines')
        d, b, nmap, keys, st = prepare(disp, mp, pt, billed, manual, sf, keep, load_stays(db, pt, log))
        if d.empty: raise RuntimeError('no dispensing line belongs to a patient with State Fund receipts - check that the dispensing data carries national ids (existing findings kept)')
        state = None if isinstance(db, Sample) else load_state(db)
        previous = saved_findings(db, log)
        ev, fi = C.audit(d, b, keep.get('unmapped'))
        fi = C.enrich_findings(fi, ev, b, keep['cat_by_nid'])
        pairs = set(zip(d.nid, d.med_key))
        if state is None: fps, dirty, removed, full = {}, pairs, set(), True
        else:
            fps = result_prints(pairs, fi, rules_version()); force = os.environ.get('PHA_FORCE') == 'true'
            dirty = {k for k, f in fps.items() if force or (state.get(k) or {}).get('fp') != f}; removed = set(state) - set(fps)
            full = not state or force or len({n for n, _ in dirty | removed}) > 500      # many changes: rewriting everything is faster
        st.update(pairs_total=len(pairs), pairs_matched=len(dirty), pairs_removed=len(removed))
        log(f'{len(dirty)} changed pair(s), {len(removed)} removed, of {st["pairs_total"]}')
        st.update(categories=len(keep['categories']), events=int(len(ev)), findings=int(len(fi)), unbilled_value=float(fi.unbilled_value.sum()), review_value=float(fi.review_value.sum()), keys=len(keys),
                  outcomes={str(k): int(v) for k, v in fi.outcome.value_counts().items()})
        # mapping tables
        db.post('pha_billed_item_map', [{'item_name': n, 'med_key': k, 'source': 'auto', 'updated_at': now} for n, k in nmap.items() if n not in manual], on_conflict='item_name')
        kc = d.groupby('med_key').agg(example=('unique_name', 'first'), lines=('value', 'size'), value=('value', 'sum')).reset_index()
        db.post('pha_med_keys', kc.round(2).to_dict('records'), on_conflict='med_key')
        if keep['billed_stats']: db.post('pha_billed_item_stats', [{**r, 'updated_at': now} for r in keep['billed_stats']], on_conflict='item_name')
        sm = C.build_summaries(keep['all'], ev, b, fi.rename(columns={'nid': 'nid'}))
        for tb, flt in (('pha_coverage', 'category=not.is.null'), ('pha_patients', 'pat_key=not.is.null'), ('pha_item_summary', 'med_key=not.is.null'), ('pha_month_summary', 'month=not.is.null')):
            db.delete(tb, flt); db.post(tb, sm[tb])
        # findings: computed columns only - status / note / reviewed_* stay as the reviewer left them
        rows = records(fi.rename(columns={'nid': 'national_id'}).assign(active=True, run_id=rid).astype({'first_date': str, 'last_date': str}))
        if state is not None and (dirty or removed):        # if this run dies half way, these pairs are matched again next time
            db.post('pha_pair_state', [{'national_id': n, 'med_key': k, 'fp': '', 'res': {}} for n, k in dirty | removed], on_conflict='national_id,med_key')
        if not full: rows = [r for r in rows if (r['national_id'], r['med_key']) in dirty]
        db.post('pha_findings', rows, on_conflict='national_id,med_key', batch=200)      # each row carries its entry-by-entry detail
        if full: db.patch('pha_findings', f'or=(run_id.is.null,run_id.neq.{rid})', {'active': False})
        else:
            for flt in by_patient((dirty | removed) - set(zip(fi.nid, fi.med_key))): db.patch('pha_findings', flt, {'active': False})
        pair = set(zip(fi.nid, fi.med_key)); e = ev[[p in pair for p in zip(ev.nid, ev.med_key)]]; e = e[(e.unbilled > 0) | (e.review > 0)]
        if full: db.delete('pha_events', 'id=gte.0')
        else:
            for flt in by_patient(dirty | removed): db.delete('pha_events', flt)
            e = e[[p in dirty for p in zip(e.nid, e.med_key)]]
        db.post('pha_events', [{'national_id': r.nid, 'med_key': r.med_key, 'disp_date': str(r.date)[:10], 'pharmacy': r.pharmacy, 'quantity': r.quantity, 'value': round(r.value, 2),
                                'unbilled': r.unbilled, 'review': r.review} for r in e.itertuples()])      # post() turns NaN (e.g. a missing quantity / pharmacy) into null
        if state is not None:                               # remember, only after every result was written
            db.post('pha_pair_state', [{'national_id': n, 'med_key': k, 'fp': fps[(n, k)], 'res': {}} for n, k in dirty], on_conflict='national_id,med_key')
            for flt in by_patient(removed): db.delete('pha_pair_state', flt)
        db.patch('pha_runs', f'id=eq.{rid}', {'status': 'done', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z', 'stats': st}); log('done', json.dumps(st))
        report(db, fi, previous, st, log); return st
    except Exception as ex:
        try: db.patch('pha_runs', f'id=eq.{rid}', {'status': 'error', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z', 'error': str(ex)[:900]})
        except Exception as ex2: log(f'could not record the error on run {rid}: {ex2}')     # the database is down: keep the FIRST error as the one reported
        raise

if __name__ == '__main__':
    if not os.environ.get('SUPABASE_URL') or not os.environ.get('SUPABASE_SERVICE_ROLE_KEY'): sys.exit('SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set')
    n = int(os.environ.get('PHA_SAMPLE') or 0)
    if n > 0: run(Sample(Rest(), min(n, 50)), 'test')
    else: run(Rest(), os.environ.get('PHA_TRIGGER', 'schedule'))
