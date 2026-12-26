"""Refused Bills Repricing Monitor: pure logic, no network or database."""
import re, unicodedata
from rbrm_rules import CATEGORY_RULES
TOL, PL = 0.05, "List_Price_Compliance"

def norm(t, collapse=True):
    t = unicodedata.normalize("NFKC", t or "")
    t = re.sub(r"^[^:：]{2,30}[:：]\s*", "", t)
    t = re.sub(r"[\u064B-\u0652\u0670\u0640]", "", t)
    for a, b in (("[إأآ]", "ا"), ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"), ("ئ", "ي")):
        t = re.sub(a, b, t)
    if collapse: t = re.sub(r"(.)\1+", r"\1", t)
    return re.sub(r"\s+", " ", t).strip().lower()

def classify(note):
    n = norm(note)
    for cat, groups in CATEGORY_RULES.items():
        if any(all(norm(k) in n for k in g) for g in groups):
            return cat
    return "Uncategorized"

def catalog(rows):
    """name -> row; a name claimed by two codes is ambiguous and left out."""
    seen = {}
    for r in rows:
        seen.setdefault(norm(r["name"], False), {})[r["code"]] = r
    return {k: next(iter(v.values())) for k, v in seen.items() if len(v) == 1}

def price_bill(items, cat):
    """items: (name, qty, LINE TOTAL). Prices are only ever lowered."""
    cut, unmapped = 0.0, []
    for name, qty, total in items:
        e = cat.get(norm(name, False))
        if not e:
            unmapped.append(name)
        elif total / qty > e["price_2017"] + TOL / qty:
            cut += total - qty * e["price_2017"]
    return {"reduction": round(cut, 2), "unmapped": unmapped}

def state(status_code, notes, remaining, seen_reduction=0.0):
    """What the website shows now. notes run oldest -> latest; the latest one decides.
    Returns None for a status code that is not recognised."""
    c = (status_code or "").upper()
    if re.match(r"M\d*$", c): return "APPROVED"
    if c == "P" or re.match(r"A\d*$", c): return "RESUBMITTED"
    if not re.match(r"R\d*$", c): return None
    if not notes or classify(notes[-1]) != PL: return "REFUSED_OTHER_REASON"
    if remaining <= TOL and seen_reduction > TOL: return "REPRICED_AWAITING_RESUBMIT"
    return "OUTSTANDING"
