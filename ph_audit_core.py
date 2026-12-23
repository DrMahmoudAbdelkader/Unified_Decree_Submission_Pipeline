"""Pharmacy audit - pure matching logic (no network, no files). Used by ph_audit_run.py and unit-tested in tests/test_ph_audit_core.py.

IDEA  Per patient and medication, walk the time line: every dispensing adds its VALUE to a running 'dispensed' total, every State Fund billed line adds
its value to a running 'billed' total - but a bill is already counted 14 days BEFORE its service date (a bill may follow the dispensing by up to 14 days).
A dispensing is covered when billed >= dispensed (5 % short-fall tolerated per event). Whatever is not covered is UNBILLED.
Because the totals run, one bill for two months of tablets covers both months and one bill is never used twice (no double counting).
A dispensing covered only when the bill window is stretched to 60 days is REVIEW, not unbilled.
Value (qty x price) is compared, not quantity, so vial / mg / pack unit differences between the pharmacy and the billing staff cannot create false findings."""
import re
import numpy as np
import pandas as pd

WINDOW, REVIEW_WINDOW, TOL, THRESHOLD = 14, 60, 0.05, 200.0
STOP = set('MG ML MCG G GM IU L TABLET TABLETS TAB TABS CAPSULE CAPSULES CAP CAPS VIAL VIALS AMPOULE AMPOULES AMP AMPS INJ INJECTION INJECTIONS SYRINGE SYRINGES SOLUTION INFUSION IV I V ORAL '
           'SYRUP SUSPENSION CREAM BAG BOTTLE OINTMENT DROPS PRE FILLED PEN S C SR XR FILM COATED SUPPOSITORY PRICE PACK OF X FOR USE POWDER SOLN ORAL ML DISPERSIBLE'.split())

def tokens(text):
    return [t for t in re.findall(r'[A-Z]+', str(text).upper().replace('+', ' ')) if t not in STOP and len(t) > 1]

def med_key(unique_name):
    """'SULFMETHOXAZOLE+TRIMETHOPRIME TABLETS' -> 'SULFMETHOXAZOLE TRIMETHOPRIME' ; 'SODIUM CHLORIDE 0.9% 100 ml' -> 'SODIUM CHLORIDE' ; '' -> None"""
    if not isinstance(unique_name, str): return None            # a missing Unique Name (NaN / None) must never become the key 'NAN' / 'NONE'
    t = tokens(unique_name)[:3]
    return ' '.join(t) if t else None

def map_billed_names(names, keys, manual=None):
    """billed item name -> medication key. A key matches when ALL its words occur as whole words of the billed name; the key with the most words wins
    (GLUCOSE SODIUM beats GLUCOSE). Nothing is guessed from similar spelling: misspelt / brand names stay unmapped and are listed for a person to map once."""
    manual = manual or {}; kt = [(k, set(k.split())) for k in sorted(set(k for k in keys if k), key=lambda k: -len(k.split()))]
    out = {}
    for n in names:
        if n in manual: out[n] = manual[n]; continue
        w = set(tokens(n)); hit = next((k for k, ks in kt if ks <= w), None); out[n] = hit
    return out

def compute(disp, billed, window=WINDOW, review_window=REVIEW_WINDOW, tol=TOL):
    """disp: nid, med_key, date, value, quantity, pharmacy ;  billed: nid, med_key, date, value  ->  one row per dispensing event with unbilled / review value"""
    d = disp.assign(kind=1, t=pd.to_datetime(disp.date)); d['v'] = d.value.astype(float)
    def run(w):
        b = billed.assign(kind=0, t=pd.to_datetime(billed.date) - pd.Timedelta(days=w)); b['v'] = b.value.astype(float)
        keys = set(zip(d.nid, d.med_key)); b = b[pd.Series([k in keys for k in zip(b.nid, b.med_key)], index=b.index, dtype=bool)]
        tl = pd.concat([b[['nid', 'med_key', 't', 'kind', 'v']].assign(pos=-1), d[['nid', 'med_key', 't', 'kind', 'v']].assign(pos=d.index)], ignore_index=True)
        tl = tl.sort_values(['nid', 'med_key', 't', 'kind'], kind='stable')          # a bill dated on the same day counts first
        g = tl.groupby(['nid', 'med_key'], sort=False)
        tl['D'] = (tl.v * tl.kind).groupby([tl.nid, tl.med_key], sort=False).cumsum(); tl['B'] = (tl.v * (1 - tl.kind)).groupby([tl.nid, tl.med_key], sort=False).cumsum()
        e = tl[tl.kind == 1].copy(); gap = e.D - e.B
        gap = gap.where(gap > tol * e.v, 0.0)                           # short by <= 5 % of this dispensing: covered (pack rounding)
        e['unb'] = np.minimum(e.v, np.maximum(0.0, gap)); return e.set_index('pos').unb
    u14, u60 = run(window), run(review_window)
    out = d.copy(); out['unbilled'] = u14.reindex(out.index).fillna(0.0).round(2); out['review'] = (u14 - u60).clip(lower=0).reindex(out.index).fillna(0.0).round(2)
    out['unbilled'] = np.minimum(out.unbilled, out.v); return out.drop(columns=['kind', 't', 'v'])

def findings(events, billed, threshold=THRESHOLD):
    """aggregate events per patient + medication; a finding needs unbilled value above the threshold (cumulative per patient and medication)."""
    g = events.groupby(['nid', 'med_key']).agg(patient_name=('patient_name', 'last'), patient_code=('patient_code', 'last'), pharmacies=('pharmacy', lambda s: ', '.join(sorted({x.strip() for x in s if isinstance(x, str) and x.strip()}))),
        first_date=('date', 'min'), last_date=('date', 'max'), dispensed_value=('value', 'sum'), unbilled_value=('unbilled', 'sum'), review_value=('review', 'sum'),
        unbilled_events=('unbilled', lambda s: int((s > 0).sum()))).reset_index()
    bv = billed.groupby(['nid', 'med_key']).value.sum().rename('billed_value'); g = g.join(bv, on=['nid', 'med_key']); g['billed_value'] = g.billed_value.fillna(0.0)
    for c in ('dispensed_value', 'unbilled_value', 'review_value', 'billed_value'): g[c] = g[c].round(2)
    return g[g.unbilled_value > threshold].sort_values('unbilled_value', ascending=False).reset_index(drop=True)


# ───────────── financial category scope + summaries for the module screens ─────────────
UNKNOWN_CAT, UNIDENT_CAT = 'غير محدد', 'غير معرّف الهوية'
SF_LIKE = re.compile(r'state|دولة|الدولة|نفقة|قومي|\bsf\b', re.I)

def sf_like(cat):
    """first guess for a NEW financial category (a person confirms or changes it in the module: pha_category_scope, source manual)"""
    return bool(isinstance(cat, str) and SF_LIKE.search(cat))

def in_scope(nid, cat, billed_nids, scope):
    """is this patient tested against State Fund receipts? A category a person switched OFF is never tested; otherwise anyone with a billed State Fund drug line is,
    and anyone whose category is switched ON (a State Fund patient with nothing billed at all is the worst case, so it must not be dropped)."""
    s = (scope or {}).get(cat)
    if s and s[1] == 'manual' and not s[0]: return False
    if nid in billed_nids: return True
    return bool(s[0]) if s else sf_like(cat)

def _s(x): return None if x is None or (isinstance(x, float) and np.isnan(x)) or x is pd.NaT else x

def enrich_findings(fi, ev, b, cat_by_nid):
    """add category + counts that let the screen sort / filter findings: dispensed lines, billed lines, last bill date, biggest single dispensing, quantity"""
    if fi.empty:
        for c in ('fin_category', 'dispensed_lines', 'billed_lines', 'last_billed_date', 'max_single_value', 'dispensed_qty'): fi[c] = None
        return fi
    k = ['nid', 'med_key']
    e = ev.assign(q=pd.to_numeric(ev.quantity, errors='coerce')).groupby(k).agg(dispensed_lines=('value', 'size'), max_single_value=('value', 'max'), dispensed_qty=('q', 'sum')).reset_index()
    bb = b.groupby(k).agg(billed_lines=('value', 'size'), last_billed_date=('date', 'max')).reset_index() if len(b) else pd.DataFrame(columns=k + ['billed_lines', 'last_billed_date'])
    out = fi.merge(e, on=k, how='left').merge(bb, on=k, how='left')
    out['billed_lines'] = out.billed_lines.fillna(0).astype(int); out['dispensed_lines'] = out.dispensed_lines.fillna(0).astype(int)
    out['max_single_value'] = out.max_single_value.round(2); out['dispensed_qty'] = out.dispensed_qty.round(3)
    out['last_billed_date'] = [None if _s(x) is None else str(x)[:10] for x in out.last_billed_date]
    out['fin_category'] = out.nid.map(lambda n: cat_by_nid.get(n) or UNKNOWN_CAT); return out

def build_summaries(a, ev, b, fi):
    """a: EVERY dispensing line (nid, patient_code, patient_name, pharmacy, date, value, med_key, unique_name, cat, status, scope) ; ev: audited events ; b: billed lines ; fi: findings.
    -> record lists for pha_coverage, pha_patients, pha_item_summary, pha_month_summary."""
    a = a.copy(); a['pharmacy'] = a.pharmacy.where(a.pharmacy.map(lambda x: isinstance(x, str) and x.strip() != ''), '—')
    a['v'] = pd.to_numeric(a.value, errors='coerce').fillna(0.0); a['pkey'] = [n if isinstance(n, str) else 'code:' + str(c) for n, c in zip(a.nid, a.patient_code)]
    cov = a.groupby(['cat', 'status']).agg(patients=('pkey', 'nunique'), lines=('v', 'size'), value=('v', 'sum')).reset_index().round(2)
    pairs = set(zip(ev.nid, ev.med_key)) if len(ev) else set()
    bm = b[[p in pairs for p in zip(b.nid, b.med_key)]] if len(b) and pairs else b.iloc[0:0]
    ph = a.groupby('pkey').agg(national_id=('nid', 'first'), patient_code=('patient_code', 'last'), patient_name=('patient_name', 'last'), fin_category=('cat', 'first'), scope=('scope', 'first'),
        lines=('v', 'size'), items=('med_key', lambda s: s.dropna().nunique()), dispensed_value=('v', 'sum'), first_date=('date', 'min'), last_date=('date', 'max'),
        pharmacies=('pharmacy', lambda s: ', '.join(sorted(set(s))))).reset_index()
    for col, src, key in (('unbilled_value', ev, 'unbilled'), ('review_value', ev, 'review')):
        ph[col] = ph.national_id.map(src.groupby('nid')[key].sum()).fillna(0.0) if len(src) else 0.0
    ph['billed_value'] = ph.national_id.map(bm.groupby('nid').value.sum()).fillna(0.0) if len(bm) else 0.0
    ph['findings'] = ph.national_id.map(fi.groupby('nid').size()).fillna(0).astype(int) if len(fi) else 0
    for c in ('dispensed_value', 'billed_value', 'unbilled_value', 'review_value'): ph[c] = ph[c].round(2)
    ph['first_date'] = ph.first_date.astype(str).str[:10]; ph['last_date'] = ph.last_date.astype(str).str[:10]
    it = pd.DataFrame(columns=['med_key', 'example', 'lines', 'patients', 'dispensed_value', 'billed_value', 'unbilled_value', 'review_value', 'findings', 'billed_lines'])
    if len(ev):
        ex = a[a.status == 'audited'].groupby('med_key').unique_name.first()
        it = ev.groupby('med_key').agg(lines=('value', 'size'), patients=('nid', 'nunique'), dispensed_value=('value', 'sum'), unbilled_value=('unbilled', 'sum'), review_value=('review', 'sum')).reset_index()
        it['example'] = it.med_key.map(ex); it['billed_value'] = it.med_key.map(bm.groupby('med_key').value.sum()).fillna(0.0) if len(bm) else 0.0
        it['billed_lines'] = it.med_key.map(bm.groupby('med_key').size()).fillna(0).astype(int) if len(bm) else 0
        it['findings'] = it.med_key.map(fi.groupby('med_key').size()).fillna(0).astype(int) if len(fi) else 0
        for c in ('dispensed_value', 'billed_value', 'unbilled_value', 'review_value'): it[c] = it[c].round(2)
    a['month'] = a.date.astype(str).str[:7] + '-01'
    mo = a.groupby(['month', 'pharmacy', 'status']).agg(lines=('v', 'size'), value=('v', 'sum')).reset_index()
    if len(ev):
        e = ev.assign(month=ev.date.astype(str).str[:7] + '-01', pharmacy=ev.pharmacy.where(ev.pharmacy.map(lambda x: isinstance(x, str) and x.strip() != ''), '—'), status='audited')
        mo = mo.merge(e.groupby(['month', 'pharmacy', 'status']).agg(unbilled=('unbilled', 'sum'), review=('review', 'sum')).reset_index(), on=['month', 'pharmacy', 'status'], how='left')
    else: mo['unbilled'] = 0.0; mo['review'] = 0.0
    mo['unbilled'] = mo.unbilled.fillna(0.0).round(2); mo['review'] = mo.review.fillna(0.0).round(2); mo['value'] = mo.value.round(2)
    rec = lambda df: df.to_dict('records')
    return {'pha_coverage': rec(cov.rename(columns={'cat': 'category'})), 'pha_patients': rec(ph.rename(columns={'pkey': 'pat_key'})), 'pha_item_summary': rec(it), 'pha_month_summary': rec(mo)}
