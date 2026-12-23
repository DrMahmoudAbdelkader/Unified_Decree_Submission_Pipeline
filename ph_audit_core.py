"""Pharmacy audit - pure matching logic (no network, no files). Used by ph_audit_run.py and unit-tested in tests/test_ph_audit_core.py.

IDEA  Per patient and medication every State Fund billed line is used once: it first pays the dispensing nearest to it in date, and what is left covers
other open dispensings (later ones, or up to 14 days before the bill). Each dispensing reports only ITS OWN shortfall (5 % tolerated).
A dispensing covered only when the bill window is stretched to 60 days stays in unbilled and is also marked REVIEW.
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
    norm = lambda s: ' '.join(str(s).lower().split())
    loose = {norm(k): v for k, v in manual.items()}             # the same item typed with other capitals / spacing keeps its mapping
    out = {}
    for n in names:
        if n in manual: out[n] = manual[n]; continue
        if norm(n) in loose: out[n] = loose[norm(n)]; continue
        w = set(tokens(n)); hit = next((k for k, ks in kt if ks <= w), None); out[n] = hit
    return out

def _uncovered(dt, dv, bt, bv, window, tol):
    """allocate billed value to dispensings (every bill is used once) -> what each dispensing is still short of, on its own"""
    need, left = list(dv), list(bv)
    def take(i, j):
        x = max(0.0, min(need[i], left[j])); need[i] -= x; left[j] -= x
    # 1. each bill first pays the dispensing closest to it in date
    for _, _, i, j in sorted((abs((bt[j] - dt[i]).days), dt[i], i, j) for i in range(len(dt)) for j in range(len(bt)) if abs((bt[j] - dt[i]).days) <= window): take(i, j)
    # 2. what is left of a bill covers still-open dispensings, oldest first: later ones (multi-month supply) or up to `window` days before the bill
    for j in sorted(range(len(bt)), key=lambda j: bt[j]):
        for i in sorted(range(len(dt)), key=lambda i: dt[i]):
            if (bt[j] - dt[i]).days <= window: take(i, j)
    return [0.0 if n <= tol * v + 0.005 else n for n, v in zip(need, dv)]      # short by <= 5 % of this dispensing: covered

def compute(disp, billed, window=WINDOW, review_window=REVIEW_WINDOW, tol=TOL):
    """disp: nid, med_key, date, value, quantity, pharmacy ;  billed: nid, med_key, date, value  ->  one row per dispensing event with unbilled / review value.
    unbilled = not covered within the window ; review = the PART OF unbilled that a bill up to review_window days later would cover."""
    bills = {}
    for n, k, t, v in zip(billed.nid, billed.med_key, pd.to_datetime(billed.date), billed.value.astype(float)):
        bills.setdefault((n, k), []).append((t, v))
    out = disp.copy(); unb = pd.Series(0.0, index=out.index); rev = pd.Series(0.0, index=out.index)
    t_all, v_all = pd.to_datetime(out.date), out.value.astype(float)
    for key, idx in out.groupby(['nid', 'med_key'], sort=False).groups.items():
        idx = list(idx); dt = list(t_all.loc[idx]); dv = list(v_all.loc[idx]); bt = [t for t, _ in bills.get(key, [])]; bv = [v for _, v in bills.get(key, [])]
        short = _uncovered(dt, dv, bt, bv, window, tol); late = _uncovered(dt, dv, bt, bv, review_window, tol)
        for i, s, l in zip(idx, short, late): unb[i] = s; rev[i] = max(0.0, s - l)
    out['unbilled'] = unb.round(2); out['review'] = rev.round(2); return out

def findings(events, billed, threshold=THRESHOLD):
    """aggregate events per patient + medication; a finding needs unbilled value above the threshold (cumulative per patient and medication)."""
    g = events.groupby(['nid', 'med_key']).agg(patient_name=('patient_name', 'last'), patient_code=('patient_code', 'last'), pharmacies=('pharmacy', lambda s: ', '.join(sorted({x.strip() for x in s if isinstance(x, str) and x.strip()}))),
        first_date=('date', 'min'), last_date=('date', 'max'), dispensed_value=('value', 'sum'), unbilled_value=('unbilled', 'sum'), review_value=('review', 'sum'),
        unbilled_events=('unbilled', lambda s: int((s > 0).sum()))).reset_index()
    bv = billed.groupby(['nid', 'med_key']).value.sum().rename('billed_value'); g = g.join(bv, on=['nid', 'med_key']); g['billed_value'] = g.billed_value.fillna(0.0)
    for c in ('dispensed_value', 'unbilled_value', 'review_value', 'billed_value'): g[c] = g[c].round(2)
    return g[g.unbilled_value > threshold].sort_values('unbilled_value', ascending=False).reset_index(drop=True)


# ───────────── summaries for the module screens (State Fund patient = has a receipt; the financial category is shown for information only) ─────────────
UNKNOWN_CAT, UNIDENT_CAT = 'غير محدد', 'غير معرّف الهوية'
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
