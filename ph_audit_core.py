"""Pharmacy audit - pure matching logic (no network, no files). Used by ph_audit_run.py and unit-tested in tests/test_ph_audit_core.py.

Per patient and medication, in this order:
  1. TOTAL QUANTITY dispensed against total quantity claimed.
  2. TOTAL VALUE, +/- 100 EGP ignored (never used to ignore a quantity mismatch).
Outcomes: matched / value_diff / wrong_qty (quantity differs, value agrees) / unclaimed / wrong_item (claimed under another item name) / overclaimed.
Which dispensing is unclaimed: claimed quantity is placed first on dispensings within +/- 2 days, what is left on the nearest open dispensing;
whatever stays open is the unclaimed quantity, on its own dispensing date (so the sum always equals dispensed - claimed).
A CONFIRMED unclaimed entry has no doubt attached to it; every doubtful one is kept apart with its reason."""
import functools
import re
import numpy as np
import pandas as pd

STOP = set('MG ML MCG G GM IU L TABLET TABLETS TAB TABS CAPSULE CAPSULES CAP CAPS VIAL VIALS AMPOULE AMPOULES AMP AMPS INJ INJECTION INJECTIONS SYRINGE SYRINGES SOLUTION INFUSION IV I V ORAL '
           'SYRUP SUSPENSION CREAM BAG BOTTLE OINTMENT DROPS PRE FILLED PEN S C SR XR FILM COATED SUPPOSITORY PRICE PACK OF X FOR USE POWDER SOLN ORAL ML DISPERSIBLE'.split())

def tokens(text):
    return [t for t in re.findall(r'[A-Z]+', str(text).upper().replace('+', ' ')) if t not in STOP and len(t) > 1]

# ───── one medicine, one key ─────
# Both sides (pharmacy unified names and claimed item names) pass through these rules, in this order. They cover spellings, brands
# and Arabic names found in the real claims. When a rule applies, its result is final: a name is never matched to another drug instead.
_AR = str.maketrans('أإآىة', 'ااايه')
_PERT = r'pert[a-z]*zumab|pertzumab|perjeta|برتازماب|برتوزوماب|بيرتوزوماب'
_TRAS = r'trast|herceptin|تراست|ترستوز|تراسز'
ALIASES = [(re.compile(p), k) for p, k in (
    (rf'^(?=.*(?:{_PERT}))(?=.*(?:{_TRAS}))|phesgo|فيسجو', 'PERTUZUMAB TRASTUZUMAB'),
    (r'deruxtecan|enhertu|ديروكستيكان|انهيرتو', 'TRASTUZUMAB DERUXTECAN'),
    (r'emtansine|kadcyla|\bado\b.*trast|ادو ?- ?تراست|كادسيلا', 'ADO TRASTUZUMAB EMTANSINE'),
    (r'trastuzumab|herceptin|تراستوزوماب|تراستزيوماب|ترستوزماب', 'TRASTUZUMAB'),
    (r'goser[eo]lin|zoladex|جاسرولين|جوسرلين|جوزيريلين', 'GOSERELIN'),
    (r'pembrolizumab|keytruda|بيمبروليزوماب', 'PEMBROLIZUMAB'),
    (r'panitumumab|vectib[ie]x|بانيتوموماب', 'PANITUMUMAB'),
    (r'ce[f]?tu[x]imab|erbitux', 'CETUXIMAB'),
    (r'nivolumab|opdivo|نيفولوماب', 'NIVOLUMAB'),
    (r'fulvestrant|faslodex|fa?lvestrant|فالفسترانت|فولفيسترانت', 'FULVESTRANT'),
    (r'anastr[ao]zole?\b|اناسترازول', 'ANASTROZOL'),
    (r'letrozole|ليترزول|ليتروزول', 'LETROZOLE'),
    (r'tamoxifen|تاموكسيفين', 'TAMOXIFEN'),
    (r'exemest?ane|exemstane|اكساميستان|اكسيميستان', 'EXEMESTANE'),
    (r'abiraterone|ابيراتيرون', 'ABIRATERONE'),
    (r'palbociclib|بالبوسيكليب|بابلوسيكليب', 'PALBOCICLIB'),
    (r'lapatinib|لابيتنيب|لاباتينيب', 'LAPATINIB'),
    (r'lorl?atinib|loratinib', 'LORLATINIB'),
    (r'nilotinib|نيلوتينب|نيلوتينيب', 'NILOTINIB'),
    (r'dasatinib|دازاتينيب', 'DASATINIB'),
    (r'imatinib|ايماتنيب|ايماتينيب', 'IMATINIB'),
    (r'everolimus|ايفيروليم', 'EVEROLIMUS'),
    (r'lenalidomide|ليناليدوميد', 'LENALIDOMIDE'),
    (r'bortezomib|velcade|بورتيزوميب', 'BORTEZOMIB'),
    (r'rituximab|ريتوكسيماب', 'RITUXIMAB'),
    (r'carboplatin\b|كاربوبلاتين', 'CARBOPLATIN'),
    (r'paclitaxel|باكليتاكسل', 'PACLITAXEL'),
    (r'docetaxel|دوسيتاكسل', 'DOCETAXEL'),
    (r'vinorelbine|فينوريلبين', 'VINORELBINE'),
    (r'doxorubicin|دوكسريبوسين|دوكسوروبيسين', 'DOXORUBICIN'),
    (r'cyclophosphamide|سيكلوفوسفاميد', 'CYCLOPHOSPHAMIDE'),
    (r'gemcitabine|جيميسيتابين', 'GEMCITABINE'),
    (r'capecitabine|كابيسيتابين', 'CAPECITABINE'),
    (r'azacitidine|ازاسيتيدين', 'AZACITIDINE'),
    (r'dacarbazine|داكاربازين', 'DACARBAZINE'),
    (r'\bmesna\b|ميسنا', 'MESNA'),
    (r'fl?urouracil|fluorouracil', 'FLUOROURACIL'),
    (r'leucov[eo]rin|folinate|folinic', 'LEUCOVORIN CALCIUM'),
    (r'filgrastim|فليجراستيم|فيلجراستيم', 'FILGRASTIM'),
    (r'heparin calcium', 'HEPARIN CALCIUM'),
    (r'calcium acetate', 'CALCIUM ACETATE'),
    (r'calcium chloride', 'CALCIUM CHLORIDE'),
    (r'enoxaparine?\b|clexane?\b|انوكسابارين', 'ENOXAPARIN'),
    (r'avibactam|zavicefta', 'ZAVICEFTA'),
    (r'tazobactam|tazocin', 'TAZOCIN'),
    (r'ti?y?gec?[iy]cline|tygacil|tygacycline', 'TIGECYCLINE'),
    (r'colistin|colomycin|كوليستين', 'COLOMYCIN'),
    (r'levofloxacine?\b', 'LEVOFLOXACIN'),
    (r'ac[iy]clovir', 'ACYCLOVIR'),
    (r'ondan[es]*[et]*rone?\b|ondase?t[e]?rone?\b|ondasetron|اوندانسيترون', 'ONDANSETRON'),
    (r'granisetron|جرانيستيرون', 'GRANISETRON'),
    (r'dexamethasone(?!.*(?:eye|drop))|ديكساميثازون', 'DEXAMETHASONE'),
    (r'chlorph?en[io]ramine|chlorophenramine|كلورفينيرامين', 'CHLORPHENIRAMINE'),
    (r'ipratropium|ibratrobuim', 'IPRATROPIUM'),
    (r'noradrenaline|noradrinale', 'NORADRENALINE'),
    (r'alpha-? ?calcidol|alfacalcidi?ol', 'ALFACALCIDOL'),
    (r'hydr?oxy ?urea|hydoxy urea', 'HYDROXYUREA'),
    (r'pantoprazole|(?:es)?omeprazole|rabeprazole|^ppi\b|بانتوبرازول', 'PPI'),
    (r'isoflu?r[ou]rane|isoflorurane', 'ISOFLURANE'),
    (r'sodium bicarb', 'SODIUM BICARBONATE'),
    (r'^normal saline(?!.*glucose)|^ملح ?[0-9]', 'SODIUM CHLORIDE'),
    (r'^محلول جلوكوز(?!.*(?:ملح|صوديوم))', 'GLUCOSE'),
)]
GENERIC_KEYS = {'ACETATE', 'ACID', 'CHLORIDE', 'SODIUM', 'OXIDE', 'RETARD', 'HEAVY', 'PUMP', 'BABY'}      # too vague to match as part of a longer name

@functools.lru_cache(maxsize=None)          # a few thousand distinct names, asked for hundreds of thousands of times
def canon(text):
    """the fixed key of a name covered by the rules above, else None"""
    t = ' '.join(str(text).lower().translate(_AR).split())
    return next((k for rx, k in ALIASES if rx.search(t)), None)

def med_key(unique_name):
    """'SULFMETHOXAZOLE+TRIMETHOPRIME TABLETS' -> 'SULFMETHOXAZOLE TRIMETHOPRIME' ; 'SODIUM CHLORIDE 0.9% 100 ml' -> 'SODIUM CHLORIDE' ; '' -> None"""
    if not isinstance(unique_name, str): return None            # a missing Unique Name (NaN / None) must never become the key 'NAN' / 'NONE'
    fixed = canon(unique_name)
    if fixed: return fixed
    t = tokens(unique_name)[:3]
    return ' '.join(t) if t else None

def map_billed_names(names, keys, manual=None):
    """billed item name -> medication key. A key matches when ALL its words occur as whole words of the billed name; the key with the most words wins
    (GLUCOSE SODIUM beats GLUCOSE). Nothing is guessed from similar spelling: misspelt / brand names stay unmapped and are listed for a person to map once."""
    manual = {n: (med_key(v) or v) if isinstance(v, str) else v for n, v in (manual or {}).items()}      # a saved mapping to an old spelling follows the key
    keys = set(k for k in keys if k); kt = [(k, set(k.split())) for k in sorted(keys, key=lambda k: -len(k.split()))]
    norm = lambda s: ' '.join(str(s).lower().split())
    loose = {norm(k): v for k, v in manual.items()}             # the same item typed with other capitals / spacing keeps its mapping
    out = {}
    for n in names:
        if n in manual: out[n] = manual[n]; continue
        if norm(n) in loose: out[n] = loose[norm(n)]; continue
        w = set(tokens(n)); fixed = canon(n)
        if fixed: out[n] = fixed if fixed in keys else None; continue
        out[n] = next((k for k, ks in kt if ks <= w and (k not in GENERIC_KEYS or ks == w)), None)
    return out

DATE_TOL, VALUE_TOL, ITEM_WINDOW, DUE_DAYS, PRICE_RATIO, EPS = 2, 100.0, 14, 60, 1.5, 0.005
NO_CLAIM_DAYS = 30                                              # no drug at all claimed this close to the dispensing: the bill may not be in the ledger
BUNDLED = {'SEVOFLURANE', 'ISOFLURANE', 'DESFLURANE'}           # anaesthetic gases: almost never claimed as a drug line (usually inside the operation fee)
OUTCOMES = ('unclaimed', 'wrong_item', 'wrong_qty', 'value_diff', 'overclaimed', 'date_split')

def _num(v):
    try: x = float(v)
    except (TypeError, ValueError): return 0.0
    return 0.0 if x != x else x

def _net(rows):
    """returns / reversals (negative quantity or value) reduce the nearest earlier line (else the nearest one)"""
    pos = [dict(r) for r in rows if r['q'] >= 0 and r['v'] >= 0]
    for n in (r for r in rows if r['q'] < 0 or r['v'] < 0):
        q, v = abs(n['q']), abs(n['v'])
        for r in sorted(pos, key=lambda r: ((r['d'] > n['d']), abs((r['d'] - n['d']).days))):
            tq, tv = min(q, r['q']), min(v, r['v']); r['q'] -= tq; r['v'] -= tv; q -= tq; v -= tv
            if q <= EPS and v <= EPS: break
    return [r for r in pos if r['q'] > EPS or r['v'] > EPS]

def _gap(a, b): return min(abs((d - a['d']).days) for d in b.get('dates') or [b['d']])

def _pool(rows):
    """A claim line whose note gives dates but no quantities cannot say how much belongs to each date (the stored shares are an equal guess).
    Such a line is ONE quantity with a list of dates; the dispensings decide how it is used. Lines with stated quantities stay as they are."""
    out, lines = [], {}
    for r in rows:
        if r.get('line') is None or r.get('lq', 0) <= EPS or r.get('lv', 0) <= EPS: out.append(r)
        else: lines.setdefault(r['line'], []).append(r)
    for g in lines.values():
        lq, lv = g[0]['lq'], g[0]['lv']; seen = sum(r['v'] for r in g)
        guessed = any(r['kind'] == 'dates' for r in g) or (lq == round(lq) and any(abs(r['q'] - round(r['q'])) > EPS for r in g))
        if not guessed or (len(g) == 1 and seen > lv - 0.01): out += g; continue
        # hospital rule: a note with dates only means the quantity was dispensed in equal parts. Held only when every date of the line
        # is inside the loaded dispensings and each part is a whole number of units; anything else stays one pooled quantity.
        n = round(lv / g[0]['v']) if g[0]['v'] > 0 else 0
        if (n == len(g) and lq == round(lq) and round(lq) % n == 0 and abs(seen - lv) <= 0.05
                and max(r['v'] for r in g) - min(r['v'] for r in g) <= 0.01):
            out += [{**r, 'q': lq / n, 'v': lv / n, 'noq': False, 'split': True} for r in g]; continue
        ds = sorted(r['d'] for r in g)
        out.append({**g[0], 'd': ds[0], 'dates': ds, 'q': lq, 'v': lv, 'noq': False, 'outside': seen < lv - 0.05})
    return out

# ───── ICU / BMT admissions: what was dispensed inside them is billed after discharge, so it is never a pharmacy finding ─────
ICU_TRACK_FROM = '2026-07-01'       # first discharge date the ICU audit reconciles (TRACK_FROM in icu_state_fund_audit.js)
HOLD_LABEL = {'icu_admitted': 'still in ICU: billed after discharge', 'bmt_admitted': 'still admitted for BMT: billed after discharge',
              'icu_stay': 'inside an ICU stay: followed up through the ICU bill'}

def mark_holds(disp, stays):
    """stays: [{nid, unit: 'icu'|'bmt', start, end (None = still admitted)}] -> disp with a 'hold' column (reason or None)"""
    by = {}
    for s in stays or ():
        unit, start, end = s['unit'], str(s.get('start') or '')[:10], str(s.get('end') or '')[:10]
        if not start: continue
        if not end: why = unit + '_admitted'
        elif unit == 'icu' and end >= ICU_TRACK_FROM: why = 'icu_stay'
        else: continue                      # discharged BMT, or ICU before the ICU audit starts: audited as usual
        by.setdefault(s['nid'], []).append((start, end or '9999-12-31', why))
    days = [str(x)[:10] for x in disp['date']]
    return disp.assign(hold=pd.Series([next((w for a, b, w in by.get(n, ()) if a <= d <= b), None) for n, d in zip(disp['nid'], days)], index=disp.index, dtype=object))

def _allocate(D, B):
    """place claimed quantity on dispensings: within DATE_TOL days first, then the nearest open one"""
    for r in D: r.update(open=r['q'], cq=0.0, cv=0.0, on=[])
    for b in B: b['left'] = b['q']
    pairs = sorted((_gap(a, b), abs(a['q'] - b['q']), a['d'], i, j) for i, a in enumerate(D) for j, b in enumerate(B))
    for near, pooled in ((True, False), (True, True), (False, False), (False, True)):
        # for claims on other days, held dispensings come last: they must not use up claims of auditable ones
        for gap, _, _, i, j in (pairs if near else sorted(pairs, key=lambda p: bool(D[p[3]].get('hold')))):
            if (gap <= DATE_TOL) is not near or bool(B[j].get('dates')) is not pooled: continue
            a, b = D[i], B[j]; x = min(a['open'], b['left'])
            if x <= EPS: continue
            a['open'] -= x; b['left'] -= x; a['cq'] += x; a['cv'] += x * (b['v'] / b['q']); a['on'].append((b, gap))

def _mixed(rows):
    u = [r['v'] / r['q'] for r in rows if r['q'] > EPS and r['v'] > EPS]
    return bool(u) and max(u) > PRICE_RATIO * min(u)

def _pair(D, B):
    D.sort(key=lambda r: r['d']); B.sort(key=lambda r: r['d']); _allocate(D, B)
    dq, dv, bq, bv = (sum(r[c] for r in X) for X, c in ((D, 'q'), (D, 'v'), (B, 'q'), (B, 'v')))
    notes = []
    for b in B:
        if not b.get('dates'): continue
        listed = [a for a in D if _gap(a, b) <= DATE_TOL]
        if len(listed) > 1:                                  # the line lists several dispensings but does not cover them all: which one is missing is unknown
            for a in listed:
                if a['open'] > EPS: a['amb'] = True
        if b.get('outside') and b['left'] > EPS:             # the rest may belong to a listed date outside the imported dispensings
            bq -= b['left']; bv -= b['left'] * b['v'] / b['q']; b['left'] = 0.0
            notes.append(f'receipt {b.get("receipt")}: the note lists a date outside the imported dispensings')
    qg, vg = dq - bq, dv - bv
    if abs(qg) <= EPS: out = 'matched' if abs(vg) <= VALUE_TOL else 'value_diff'
    elif bv > EPS and abs(vg) <= VALUE_TOL: out = 'wrong_qty'
    else: out = 'unclaimed' if qg > 0 else 'overclaimed'
    # totals agree, but an equal part of a claim line had to be used for a dispensing on another date
    if out == 'matched' and any(b.get('split') and gap > DATE_TOL for a in D for b, gap in a['on']): out = 'date_split'
    lost = sum(1 for b in B if b['q'] <= EPS and b['v'] > EPS)
    if lost: notes.append(f'{lost} claimed line(s) have no saved quantity')
    if lost and abs(vg) <= VALUE_TOL:           # value agrees: nothing to claim. A value gap stays visible, as doubtful
        for a in D: a['open'] = 0.0
        for b in B: b['left'] = 0.0
        out, qg = 'matched', 0.0
    return {'D': D, 'B': B, 'dq': dq, 'dv': dv, 'bq': bq, 'bv': bv, 'qg': qg, 'vg': vg, 'outcome': out, 'notes': notes}

def _wrong_item(key, p, pairs, loose):
    """unclaimed dispensings explained by a claim of the same value (+/- VALUE_TOL) under another item name, within ITEM_WINDOW days"""
    cand = [b for k, o in pairs.items() if k != key and (not o['D'] or o['bv'] - o['dv'] > VALUE_TOL) for b in o['B'] if b['left'] > EPS]
    cand = [(b, b['left'] * b['v'] / b['q']) for b in cand] + [(b, b['v']) for b in loose]
    for a in (a for a in p['D'] if a['open'] > EPS and not a.get('hold')):
        short = a['open'] * a['v'] / a['q'] if a['q'] > EPS else a['v']
        hits = [(abs((b['d'] - a['d']).days), abs(v - short), i, b, v) for i, (b, v) in enumerate(cand)
                if not b.get('used') and abs((b['d'] - a['d']).days) <= ITEM_WINDOW and abs(v - short) <= VALUE_TOL and v >= short / 2]
        if hits:
            _, _, _, b, v = min(hits, key=lambda h: h[:3]); b['used'] = True; a['wrong'] = (b, v)
            for o in pairs.values():
                if any(b is x for x in o['B']): o['notes'].append(f'claim of {b["d"]:%Y-%m-%d} explains unclaimed {key}')

def _doubts(a, p, key, loose, billed_keys, due, claimed_days):
    why = []
    if key in BUNDLED: why.append('anaesthetic gas: usually inside the operation fee, not claimed as a drug')
    if not any(abs((d - a['d']).days) <= NO_CLAIM_DAYS for d in claimed_days): why.append(f'no drug at all is claimed for this patient within {NO_CLAIM_DAYS} days: bill not submitted, not yet extracted, or another payer')
    if a['q'] <= EPS: why.append('dispensed quantity missing')
    if a.get('amb'): why.append('a claim line lists this date but does not cover every date it lists: which one was missed is unknown')
    if due is not None and a['d'] > due: why.append('dispensed recently, claim may not be due yet')
    if any(r['q'] <= EPS for r in p['B']) or any(r.get('noq') for r in p['B']): why.append('claimed quantity missing')
    if p['bq'] > EPS and p['dq'] > EPS:
        ratio = (p['bv'] / p['bq']) / (p['dv'] / p['dq']) if p['dv'] > EPS else 0
        if not 1 / PRICE_RATIO <= ratio <= PRICE_RATIO: why.append('claim and pharmacy seem to count different units')
    if _mixed(p['D']) or _mixed(p['B']): why.append('mixed strengths / packs under one medication name')
    if key not in billed_keys: why.append('no claimed item is mapped to this medication')
    if p['bq'] > EPS and p['vg'] < -VALUE_TOL: why.append('claimed value is higher than dispensed')
    short = a['open'] * a['v'] / a['q'] if a['q'] > EPS else a['v']
    if any(not b.get('used') and abs((b['d'] - a['d']).days) <= DATE_TOL and short / 2 <= b['v'] <= short * 2 for b in loose): why.append('an unmapped claimed item of similar value exists on that date')
    return why

def _d(t): return t.strftime('%Y-%m-%d')

def _detail(p):
    disp, bills = [], []
    for a in p['D']:
        unit = a['v'] / a['q'] if a['q'] > EPS else 0.0; short = a['open'] * unit
        x = {'date': _d(a['d']), 'pharmacy': a.get('ph'), 'item': a.get('item'), 'qty': round(a['q'], 3), 'value': round(a['v'], 2), 'claimed_qty': round(a['cq'], 3),
             'claimed_value': round(a['cv'], 2), 'claim_dates': sorted({_d(min(b.get('dates') or [b['d']], key=lambda d: abs((d - a['d']).days))) for b, _ in a['on']}), 'receipts': sorted({str(b['receipt']) for b, _ in a['on'] if b.get('receipt')}),
             'max_date_gap': max((g for _, g in a['on']), default=None), 'unclaimed_qty': round(a['open'], 3), 'unclaimed_value': round(short, 2),
             'value_diff': round(a['v'] - a['cv'], 2), 'confirmed': bool(a.get('confirmed')), 'doubts': a.get('doubts') or []}
        if a.get('wrong'):
            b, v = a['wrong']; x['wrong_item'] = {'item': b.get('item'), 'date': _d(b['d']), 'receipt': b.get('receipt'), 'value': round(v, 2)}
        disp.append(x)
    for b in p['B']:
        bills.append({'date': ', '.join(_d(d) for d in b.get('dates') or [b['d']]), 'split': 'quantity per date not stated' if b.get('dates') else '', 'receipt': b.get('receipt'), 'item': b.get('item'), 'qty': round(b['q'], 3), 'value': round(b['v'], 2), 'unused_qty': round(max(0.0, b.get('left', 0)), 3)})
    return {'disp': disp, 'bills': bills, 'notes': p['notes']}

def audit(disp, billed, unmapped=None, today=None, context=None):
    """disp: nid, med_key, date, value, quantity, pharmacy, patient_name, patient_code [, unique_name]
    billed: nid, med_key, date, value, qty [, item, receipt] ; unmapped: claimed lines with no medication key (nid, date, value, qty, item, receipt)
    context: {d0, d1, billed_keys, reach} of the WHOLE audit, given when only some of the patients are passed in (a shard)
    -> (disp + unbilled [confirmed unclaimed value] / review [doubtful unclaimed value], findings)"""
    disp, billed = disp.reset_index(drop=True), billed.reset_index(drop=True)
    unb, rev = [0.0] * len(disp), [0.0] * len(disp)
    def rows(df, qcol):
        if df is None or not len(df): return
        cols = {c: df[c].tolist() for c in df.columns}; t = pd.to_datetime(df.date).tolist()
        for i in range(len(df)):
            noq = cols.get(qcol, [None] * len(df))[i]
            yield i, cols['nid'][i], {'d': t[i], 'v': _num(cols['value'][i]), 'q': _num(noq), 'noq': noq is None or noq != noq,
                                      'item': (cols.get('item') or cols.get('unique_name') or [None] * len(df))[i], 'receipt': (cols.get('receipt') or [None] * len(df))[i]}, cols
    D, B, L, who = {}, {}, {}, {}
    for i, n, r, c in rows(disp, 'quantity'):
        h = c['hold'][i] if 'hold' in c else None
        r.update(i=i, ph=c['pharmacy'][i], hold=h if isinstance(h, str) else None); D.setdefault(n, {}).setdefault(c['med_key'][i], []).append(r); who[(n, c['med_key'][i])] = i
    if not D: return disp.assign(unbilled=unb, review=rev), pd.DataFrame(columns=FIND_COLS)
    ctx = context or {}
    d0, d1 = pd.to_datetime(ctx.get('d0') or pd.to_datetime(disp.date).min()), pd.to_datetime(ctx.get('d1') or pd.to_datetime(disp.date).max())
    lo, hi = d0 - pd.Timedelta(days=DATE_TOL), d1 + pd.Timedelta(days=60)          # claims outside the dispensing period belong to dispensings that were not imported
    for i, n, r, c in rows(billed, 'qty'):
        if 'line_key' in c: r.update(line=c['line_key'][i], kind=c.get('kind', [None] * (i + 1))[i], lq=_num(c.get('line_qty', [0] * (i + 1))[i]), lv=_num(c.get('line_value', [0] * (i + 1))[i]))
        if lo <= r['d'] <= hi: B.setdefault(n, {}).setdefault(c['med_key'][i], []).append(r)
    for _, n, r, c in rows(unmapped, 'qty'):
        if lo <= r['d'] <= hi and r['v'] > 0: L.setdefault(n, []).append(r)
    billed_keys = (set(billed.med_key) if len(billed) else set()) | set(ctx.get('billed_keys') or ())
    now = pd.Timestamp(today) if today is not None else pd.Timestamp.now().normalize()
    seen = pd.to_datetime(pd.Series([x for t in (billed, unmapped) if t is not None and len(t) for x in t.date], dtype=object)); seen = seen[seen <= now]     # how far the whole ledger reaches
    reach = pd.Timestamp(ctx['reach']) if ctx.get('reach') else (seen.max() if len(seen) else None)
    due = reach - pd.Timedelta(days=DUE_DAYS) if reach is not None else None
    found = []
    for n, meds in D.items():
        pairs = {k: _pair(_net(meds.get(k, [])), _pool(_net(B.get(n, {}).get(k, [])))) for k in sorted(set(meds) | set(B.get(n, {})))}
        loose = L.get(n, [])
        claimed_days = sorted({r['d'] for rs in B.get(n, {}).values() for r in rs} | {r['d'] for r in loose})
        for k, p in pairs.items():
            if k in meds and p['outcome'] == 'unclaimed': _wrong_item(k, p, pairs, loose)
        for k, p in pairs.items():
            if k not in meds or not p['D'] or p['outcome'] == 'matched': continue
            if all(a.get('hold') for a in p['D']): continue
            held = [a for a in p['D'] if a.get('hold') and a['open'] > EPS]
            qg, vg = p['qg'], p['vg']
            if held:
                if p['outcome'] == 'unclaimed' and not any(a['open'] > EPS and not a.get('hold') for a in p['D']): continue
                hv = sum(a['open'] * a['v'] / a['q'] if a['q'] > EPS else a['v'] for a in held)
                qg -= sum(a['open'] for a in held); vg -= hv
                for a in held: a['doubts'] = [HOLD_LABEL[a['hold']]]
                p['notes'].append(f'{hv:,.2f} EGP dispensed inside ICU / BMT admission is not counted')
            conf_q = conf_v = doubt_v = 0.0
            if p['outcome'] == 'unclaimed':
                gone = [a for a in p['D'] if a['open'] > EPS and not a.get('hold')]
                for a in gone:
                    if a.get('wrong'): continue
                    short = a['open'] * a['v'] / a['q'] if a['q'] > EPS else a['v']
                    a['doubts'] = _doubts(a, p, k, loose, billed_keys, due, claimed_days); a['confirmed'] = not a['doubts']
                    if a['confirmed']: conf_q += a['open']; conf_v += short; unb[a['i']] = round(short, 2)
                    else: doubt_v += short; rev[a['i']] = round(short, 2)
                if gone and all(a.get('wrong') for a in gone): p['outcome'] = 'wrong_item'
            meta = who[(n, k)]
            found.append({'nid': n, 'med_key': k, 'patient_name': disp.patient_name.iat[meta], 'patient_code': disp.patient_code.iat[meta],
                          'pharmacies': ', '.join(sorted({a['ph'].strip() for a in p['D'] if isinstance(a['ph'], str) and a['ph'].strip()})),
                          'first_date': _d(p['D'][0]['d']), 'last_date': _d(p['D'][-1]['d']), 'dispensed_value': round(p['dv'], 2), 'billed_value': round(p['bv'], 2),
                          'dispensed_qty': round(p['dq'], 3), 'billed_qty': round(p['bq'], 3), 'qty_gap': round(qg, 3), 'value_gap': round(vg, 2), 'outcome': p['outcome'],
                          'confirmed_qty': round(conf_q, 3), 'unbilled_value': round(conf_v, 2), 'review_value': round(doubt_v, 2),
                          'unbilled_events': sum(1 for a in p['D'] if a.get('confirmed')), 'detail': _detail(p)})
    fi = pd.DataFrame(found, columns=FIND_COLS).sort_values(['unbilled_value', 'review_value', 'nid', 'med_key'], ascending=[False, False, True, True]).reset_index(drop=True)
    return disp.assign(unbilled=unb, review=rev), fi

FIND_COLS = ['nid', 'med_key', 'patient_name', 'patient_code', 'pharmacies', 'first_date', 'last_date', 'dispensed_value', 'billed_value', 'dispensed_qty', 'billed_qty', 'qty_gap',
             'value_gap', 'outcome', 'confirmed_qty', 'unbilled_value', 'review_value', 'unbilled_events', 'detail']

# ───────────── summaries for the module screens (State Fund patient = has a receipt; the financial category is shown for information only) ─────────────
UNKNOWN_CAT, UNIDENT_CAT = 'غير محدد', 'غير معرّف الهوية'
def _s(x): return None if x is None or (isinstance(x, float) and np.isnan(x)) or x is pd.NaT else x

def enrich_findings(fi, ev, b, cat_by_nid):
    """add category + counts that let the screen sort / filter findings: dispensed lines, billed lines, last bill date, biggest single dispensing"""
    if fi.empty:
        for c in ('fin_category', 'dispensed_lines', 'billed_lines', 'last_billed_date', 'max_single_value'): fi[c] = None
        return fi
    k = ['nid', 'med_key']
    e = ev.groupby(k).agg(dispensed_lines=('value', 'size'), max_single_value=('value', 'max')).reset_index()
    bb = b.groupby(k).agg(billed_lines=('value', 'size'), last_billed_date=('date', 'max')).reset_index() if len(b) else pd.DataFrame(columns=k + ['billed_lines', 'last_billed_date'])
    out = fi.merge(e, on=k, how='left').merge(bb, on=k, how='left')
    out['billed_lines'] = out.billed_lines.fillna(0).astype(int); out['dispensed_lines'] = out.dispensed_lines.fillna(0).astype(int)
    out['max_single_value'] = out.max_single_value.round(2)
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
    if 'lines' not in bm: bm = bm.assign(lines=1)                      # a sharded run passes one summed row per patient and medication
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
        it['billed_lines'] = it.med_key.map(bm.groupby('med_key').lines.sum()).fillna(0).astype(int) if len(bm) else 0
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
