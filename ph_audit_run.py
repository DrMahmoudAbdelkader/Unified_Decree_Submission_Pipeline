"""Pharmacy audit runner (DB only, no SMC login). Reads pha_dispensings + audit_sf_service_lines, writes pha_findings / pha_events / pha_billed_item_map / pha_med_keys.
Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY. Safe: never wipes findings when its inputs look empty; review marks (status / note) are never touched."""
import os, re, sys, json, math, time, datetime as dt
import numpy as np
import pandas as pd
import ph_audit_core as C

NID = re.compile(r'^\d{14}$')

# every column this runner WRITES; checked against the live tables before any work starts (see preflight)
EXPECT = {
    'pha_runs': 'status trigger started_at finished_at stats error',
    'pha_findings': 'national_id med_key patient_name patient_code pharmacies first_date last_date dispensed_value unbilled_value review_value unbilled_events billed_value active run_id',
    'pha_events': 'national_id med_key disp_date pharmacy quantity value unbilled review',
    'pha_billed_item_map': 'item_name med_key source updated_at',
    'pha_med_keys': 'med_key example lines value',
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

class Rest:
    def __init__(self):
        import requests
        self.rq, self.url = requests, os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1'; k = os.environ['SUPABASE_SERVICE_ROLE_KEY']
        self.H = {'apikey': k, 'Authorization': 'Bearer ' + k, 'Content-Type': 'application/json'}
    def _do(self, m, path, **kw):
        hdr = {**self.H, **kw.pop('headers', {})}                       # built ONCE: the old loop popped the headers on try 1, so a retry lost its Prefer header
        for t in range(4):
            try:
                r = self.rq.request(m, f'{self.url}/{path}', headers=hdr, timeout=180, **kw)
                if r.status_code >= 500 and t < 3: time.sleep(2 * (t + 1)); continue
                if r.status_code >= 400: raise ApiError(f'{m} {path[:140]} -> HTTP {r.status_code}: {str(r.text)[:600]}')
                return r
            except (self.rq.ConnectionError, self.rq.Timeout):
                if t == 3: raise
                time.sleep(2 * (t + 1))
    def schema(self):
        """{table: {columns}} from PostgREST's OpenAPI document; None when this endpoint does not serve it"""
        try:
            defs = (self._do('GET', '').json() or {}).get('definitions') or {}
            return {t: set((d.get('properties') or {}).keys()) for t, d in defs.items()} or None
        except Exception: return None
    def get_all(self, path, keyset=None, page=1000):
        rows, last = [], None
        while True:
            q = f'{path}&limit={page}' + (f'&order={keyset}.asc' + (f'&{keyset}=gt.{last}' if last is not None else '') if keyset else f'&offset={len(rows)}')
            p = self._do('GET', q).json()
            if not p: return rows
            rows += p; last = p[-1][keyset] if keyset else None
            if len(p) < page: return rows
    def post(self, table, rows, on_conflict=None, batch=1000):
        for i in range(0, len(rows), batch):
            self._do('POST', table + (f'?on_conflict={on_conflict}' if on_conflict else ''), data=wire(rows[i:i + batch]),
                     headers={'Prefer': 'return=minimal' + (',resolution=merge-duplicates' if on_conflict else '')})
    def patch(self, table, filt, body): self._do('PATCH', f'{table}?{filt}', data=wire(body), headers={'Prefer': 'return=minimal'})
    def delete(self, table, filt): self._do('DELETE', f'{table}?{filt}')

def load_inputs(db, log=print):
    disp = pd.DataFrame(db.get_all('pha_dispensings?select=id,patient_code,national_id,patient_name,unique_name,quantity,disp_date,pharmacy,total', keyset='id'))
    mp = pd.DataFrame(db.get_all('pharmacy_patient_code_mapping?select=patient_code,patient_id,national_id_raw', keyset=None))
    pt = pd.DataFrame(db.get_all('patients?select=id,national_id,bconnect_id', keyset='id'))      # bconnect_id = the pharmacy system's own patient code
    billed, d0, d1 = [], disp.disp_date.min() if len(disp) else None, disp.disp_date.max() if len(disp) else None
    if len(disp):
        a, b = pd.Timestamp(d0).replace(day=1) - pd.Timedelta(days=75), pd.Timestamp(d1) + pd.Timedelta(days=75)    # bills may sit up to 60 days away
        for m in pd.period_range(a, b, freq='M'):
            billed += db.get_all(f'audit_sf_service_lines?select=line_key,piece_no,patient_id,item_name,service_date,value&cat=eq.drug&removed_at=is.null&service_date=gte.{m.start_time.date()}&service_date=lte.{m.end_time.date()}&order=line_key.asc,piece_no.asc')
    manual = {r['item_name']: (None if r['med_key'] in (None, '-') else r['med_key']) for r in db.get_all('pha_billed_item_map?select=item_name,med_key&source=eq.manual', keyset=None)}
    return disp, mp, pt, pd.DataFrame(billed), manual

def prepare(disp, mp, pt, billed, manual):
    """-> events input, billed input, name map, stats"""
    st = {'dispensing_lines': int(len(disp))}
    code2nid = {}
    if len(mp):
        pid2n = dict(zip(pt.id.astype(str), pt.national_id.astype(str)))
        for r in mp.itertuples():
            n = pid2n.get(str(r.patient_id)) or str(r.national_id_raw or '')
            if NID.match(n or ''): code2nid[str(r.patient_code).strip()] = n
    if len(pt) and 'bconnect_id' in pt:                      # the patients table itself maps B-Connect code -> patient (a code the mapping table lacks is still found)
        for c, n in zip(pt.bconnect_id, pt.national_id):
            c, n = str(c or '').strip(), str(n or '')
            if c and c.lower() not in ('nan', 'none') and NID.match(n): code2nid.setdefault(re.sub(r'\.0$', '', c), n)
    d = disp.copy(); d['nid'] = [n if isinstance(n, str) and NID.match(n) else code2nid.get(str(c).strip()) for n, c in zip(d.national_id, d.patient_code)]
    st['unidentified_lines'] = int(d.nid.isna().sum()); d = d[d.nid.notna()]
    st['no_unique_name_lines'] = int(d.unique_name.isna().sum() + (d.unique_name.astype(str).str.strip() == '').sum())    # raw-built rows whose item is not in the catalogue yet
    d['med_key'] = d.unique_name.map(C.med_key); st['no_key_lines'] = int(d.med_key.isna().sum()); d = d[d.med_key.notna()]
    d['value'] = pd.to_numeric(d.total, errors='coerce'); st['unpriced_lines'] = int(d.value.isna().sum()); d = d[d.value.notna() & (d.value > 0)]
    d = d.rename(columns={'disp_date': 'date'}); d['quantity'] = pd.to_numeric(d.quantity, errors='coerce')
    keys = sorted(d.med_key.unique()); names = sorted(billed.item_name.dropna().unique()) if len(billed) else []
    nmap = C.map_billed_names(names, keys, manual)
    b = billed.assign(med_key=billed.item_name.map(nmap)) if len(billed) else pd.DataFrame(columns=['patient_id', 'item_name', 'service_date', 'value', 'med_key'])
    st['billed_lines'] = int(len(b)); st['billed_unmapped_lines'] = int(b.med_key.isna().sum()); b = b[b.med_key.notna()].rename(columns={'patient_id': 'nid', 'service_date': 'date'})
    b['value'] = pd.to_numeric(b.value, errors='coerce').fillna(0); b['nid'] = b.nid.astype(str)
    sf = set(b.nid) | (set(billed.patient_id.astype(str)) if len(billed) else set())               # State Fund patients = anyone with a billed drug line
    st['dispensed_no_sf_billing_value'] = round(float(d[~d.nid.isin(sf)].value.sum()), 2); d = d[d.nid.isin(sf)]
    return d.reset_index(drop=True), b.reset_index(drop=True), nmap, keys, st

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

def run(db, trigger='schedule', log=print):
    runs = db.get_all('pha_runs?select=id,status,started_at,requested_at&order=id.desc&limit=1', keyset=None)[:1]
    cur = runs[0] if runs and runs[0]['status'] == 'requested' else None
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
    try:
        preflight(db, log)
        disp, mp, pt, billed, manual = load_inputs(db, log)
        if disp.empty: raise RuntimeError('no dispensing lines imported - nothing to audit (existing findings kept)')
        if billed.empty: raise RuntimeError('no State Fund drug lines read - refusing to flag everything as unbilled (existing findings kept)')
        d, b, nmap, keys, st = prepare(disp, mp, pt, billed, manual)
        ev = C.compute(d, b); fi = C.findings(ev, b)
        st.update(events=int(len(ev)), findings=int(len(fi)), unbilled_value=float(fi.unbilled_value.sum()), review_value=float(fi.review_value.sum()), keys=len(keys))
        # mapping tables
        db.post('pha_billed_item_map', [{'item_name': n, 'med_key': k, 'source': 'auto', 'updated_at': now} for n, k in nmap.items() if n not in manual], on_conflict='item_name')
        kc = d.groupby('med_key').agg(example=('unique_name', 'first'), lines=('value', 'size'), value=('value', 'sum')).reset_index()
        db.post('pha_med_keys', kc.round(2).to_dict('records'), on_conflict='med_key')
        # findings: computed columns only - status / note / reviewed_* stay as the reviewer left them
        rows = records(fi.rename(columns={'nid': 'national_id'}).assign(active=True, run_id=rid).astype({'first_date': str, 'last_date': str}))
        db.post('pha_findings', rows, on_conflict='national_id,med_key')
        db.patch('pha_findings', f'or=(run_id.is.null,run_id.neq.{rid})', {'active': False})
        pair = set(zip(fi.nid, fi.med_key)); e = ev[[p in pair for p in zip(ev.nid, ev.med_key)]]; e = e[(e.unbilled > 0) | (e.review > 0)]
        db.delete('pha_events', 'id=gte.0')
        db.post('pha_events', [{'national_id': r.nid, 'med_key': r.med_key, 'disp_date': str(r.date)[:10], 'pharmacy': r.pharmacy, 'quantity': r.quantity, 'value': round(r.value, 2),
                                'unbilled': r.unbilled, 'review': r.review} for r in e.itertuples()])      # post() turns NaN (e.g. a missing quantity / pharmacy) into null
        db.patch('pha_runs', f'id=eq.{rid}', {'status': 'done', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z', 'stats': st}); log('done', json.dumps(st)); return st
    except Exception as ex:
        db.patch('pha_runs', f'id=eq.{rid}', {'status': 'error', 'finished_at': dt.datetime.utcnow().isoformat() + 'Z', 'error': str(ex)[:900]}); raise

if __name__ == '__main__':
    if not os.environ.get('SUPABASE_URL') or not os.environ.get('SUPABASE_SERVICE_ROLE_KEY'): sys.exit('SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set')
    run(Rest(), os.environ.get('PHA_TRIGGER', 'schedule'))
