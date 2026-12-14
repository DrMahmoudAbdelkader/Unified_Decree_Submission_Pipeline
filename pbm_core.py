# -*- coding: utf-8 -*-
"""
pbm_core.py  -  PURE logic of the Pending-Billing Reconciler (no database, no network, no clock).

QUESTION IT ANSWERS
    An Enhanced-Monitor entry (pending_decree_orders / pending_decree_items, status <> 'completed') is "waiting to be
    submitted".  Was it in fact already invoiced on SMC?  Evidence = the saved-receipts ledger (audit_sf_service_lines):
    one row per (receipt line, service-date piece) - the notes-dates split is ALREADY done there (sf_service_ledger.py).

WHAT IT NEVER DOES
    It never decides.  It returns a proposal + the evidence (which ledger pieces cover which pending item).  Writing
    'completed' is done by the user through the pbm_apply_decision() RPC.

IDENTITY  - patient (national id), NOT the decree number.  The decree is only an explanatory field.

ITEM IDENTITY  (the two catalogues use different names: Enhanced Monitor = service_items_backup, ledger = SMC Item_Name)
    canonical key  =  generic/base words + normalised strengths     e.g. 'letrozole|2.5mg'   'normal saline|0.9%,100ml'
    resolution order: explicit map row (user / seed)  ->  auto key if that key is a KNOWN SMC canonical  ->  UNMAPPED.
    UNMAPPED never means "not billed": the order is shown as CANNOT_EVALUATE and the item goes to the mapping queue.

CONSUMPTION (the false-positive guard)
    A ledger piece can pay for at most its own quantity.  The patient's COMPLETED orders are matched first (same rules)
    so a piece that already explains an earlier registered dose cannot also "prove" a new pending one (weekly dosing).

STATUSES
    item :  SOLID | STRONG | PARTIAL | NO_MATCH | UNMAPPED | TOO_NEW | STALE | NO_NID | IGNORED
    order:  ALL_SOLID | ALL_MATCHED | PARTLY_BILLED | NOT_FOUND | TOO_NEW | CANNOT_EVALUATE
"""
from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

EPS = 1e-6
TOL_DAYS_DEFAULT = 3            # accepted: exact date or +-3 days
STALE_HOURS_DEFAULT = 36        # ledger older than this cannot prove "not billed"
COVER_FULL = 0.999

# ───────────────────────────────────────────────────────────── text normalisation / canonical key
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")
_DIAC = re.compile(r"[\u064b-\u065f\u0670\u06d6-\u06ed]")
_STRENGTH = re.compile(
    r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*(mg|mcg|µg|μg|ug|gm|g|iu|ml|units?|u|%)(?![a-z])", re.I)
_FORM_WORDS = re.compile(
    r"\b(tablets?|tabs?|caps?|capsules?|film|coated|f\.?c|injection|inj|infusion|infus|solution|soln|vials?|amps?|"
    r"ampoules?|ampule|syrup|suspension|sachets?|cream|oral|iv|i\.v|im|i\.m|sc|bottles?|bottel|rubber|with|for|of|and|"
    r"dose|pre-?filled|syringe|pen|powder|concentrate|lyophilized|sterile|single|use)\b", re.I)


def norm_text(s) -> str:
    s = unicodedata.normalize("NFKC", "" if s is None else str(s)).translate(_AR_DIGITS).lower()
    s = _DIAC.sub("", s.replace("ـ", ""))
    s = re.sub(r"[أإآ]", "ا", s).replace("ى", "ي").replace("ة", "ه")
    return re.sub(r"\s+", " ", s).strip()


def _strength_token(num: str, unit: str) -> str:
    v = float(num.replace(",", "."))
    u = unit.lower()
    if u in ("gm", "g"):
        v, u = v * 1000.0, "mg"
    elif u in ("ug", "µg", "μg"):
        u = "mcg"
    elif u in ("unit", "units", "u"):
        u = "unit"
    return f"{v:g}{u}"


def item_key(raw) -> str:
    """Canonical auto key.  Same generic + same strengths => same key, whatever the brand/form wording."""
    s = norm_text(raw)
    if not s:
        return ""
    st = sorted({_strength_token(a, b) for a, b in _STRENGTH.findall(s)})
    base = _STRENGTH.sub(" ", s)
    base = re.sub(r"[\[\(].*?[\]\)]", " ", base)                  # brand / pack remarks in brackets
    base = _FORM_WORDS.sub(" ", base)
    base = re.sub(r"[^a-z\u0600-\u06ff ]", " ", base)
    base = re.sub(r"\s+", " ", base).strip()
    if not base and not st:
        return ""
    return base + ("|" + ",".join(st) if st else "")


def _split_key(k: str) -> Tuple[str, str]:
    b, _, st = k.partition("|")
    return b, st


def key_similarity(a: str, b: str) -> float:
    """0..1.  Used for suggestions and for the (conservative) seed clustering - never for matching."""
    ba, sa = _split_key(a)
    bb, sb_ = _split_key(b)
    ra = difflib.SequenceMatcher(None, ba.replace(" ", ""), bb.replace(" ", "")).ratio()
    ta, tb = set(ba.split()), set(bb.split())
    tj = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    base = max(ra, tj)
    if sa and sb_:
        base = base * (1.0 if sa == sb_ else 0.55)
    elif sa or sb_:
        base *= 0.85
    return base


def suggest(key: str, canon_labels: Dict[str, str], n: int = 3, floor: float = 0.55) -> List[dict]:
    out = []
    for c, label in canon_labels.items():
        sc = key_similarity(key, c)
        if sc >= floor:
            out.append((sc, c, label))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [{"canonical": c, "label": l, "score": round(sc, 3)} for sc, c, l in out[:n]]


def cluster_keys(counts: Dict[str, int], min_ratio: float = 0.86) -> Dict[str, str]:
    """key -> cluster representative (most frequent member).  Merges only keys with IDENTICAL strengths whose base
    names are near-identical spellings ('alfacalcidol' ~ 'alpha calcidol').  Conservative on purpose."""
    keys = sorted(counts, key=lambda k: (-counts[k], k))
    by_strength: Dict[str, List[str]] = {}
    rep: Dict[str, str] = {}
    for k in keys:
        base, st = _split_key(k)
        if not st:                                   # services / labs without strength: never fuzzy-merge
            rep[k] = k
            continue
        placed = False
        for r in by_strength.setdefault(st, []):
            rb, _ = _split_key(r)
            if base[:1] == rb[:1] and difflib.SequenceMatcher(None, base.replace(" ", ""), rb.replace(" ", "")).ratio() >= min_ratio:
                rep[k] = r
                placed = True
                break
        if not placed:
            by_strength[st].append(k)
            rep[k] = k
    return rep


# ───────────────────────────────────────────────────────────── data classes
@dataclass
class Piece:                         # one ledger row (a receipt line x service date)
    line_key: str
    piece_no: int
    receipt_id: str
    decree: str
    item_name: str
    canon: str
    date: dt.date
    main_date: Optional[dt.date]
    value: float
    qty: Optional[float]             # derived piece quantity (None = unknown)
    kind: str = ""
    site: str = ""
    rem_q: Optional[float] = None
    rem_v: float = 0.0

    def __post_init__(self):
        self.rem_q = self.qty
        self.rem_v = self.value


@dataclass
class Item:                          # one Enhanced-Monitor item
    order_id: int
    item_id: int
    name: str
    qty: float
    value: float
    date: Optional[dt.date]
    canon: Optional[str] = None
    conf: str = "unresolved"         # mapped | auto | unresolved | ignored
    # filled by the matcher
    need_q: float = 0.0
    need_v: float = 0.0
    used: List[dict] = field(default_factory=list)
    cov_q: float = 0.0
    cov_v: float = 0.0
    qty_unverified: bool = False
    status: str = ""
    reasons: List[str] = field(default_factory=list)
    coverage: float = 0.0
    done: bool = False               # belongs to an already-completed order (pre-consumption only)

    def __post_init__(self):
        self.reset()

    def reset(self):
        self.need_q = self.qty if self.qty and self.qty > 0 else 0.0
        self.need_v = self.value if self.value and self.value > 0 else 0.0
        self.used, self.cov_q, self.cov_v, self.qty_unverified = [], 0.0, 0.0, False


# ───────────────────────────────────────────────────────────── ledger pieces: quantity per piece
def derive_piece_quantities(rows: List[dict]) -> List[Optional[float]]:
    """rows = the pieces of ONE ledger line (same line_key), any order.
    The sync stores the LINE quantity on piece 0 (sf_receipt_sync sums `quantity` over piece 0 for its unit totals);
    other pieces may carry nothing.  Piece quantity = line quantity x the piece's share of the line value
    (shares are exactly what sf_service_ledger.allocate() produced: by token quantity or equal over the dates)."""
    rows = sorted(rows, key=lambda r: int(r.get("piece_no") or 0))
    n = len(rows)

    def f(x):
        try:
            return None if x is None else float(x)
        except (TypeError, ValueError):
            return None

    q0 = f(rows[0].get("quantity"))
    if q0 is None or q0 <= 0:
        known = [f(r.get("quantity")) for r in rows if f(r.get("quantity")) and f(r.get("quantity")) > 0]
        q0 = max(known) if known else None
    if q0 is None:
        return [None] * n
    if n == 1:
        return [q0]
    lv = f(rows[0].get("line_value"))
    if not lv or lv <= 0:
        lv = sum(f(r.get("value")) or 0.0 for r in rows)
    out = []
    for r in rows:
        v = f(r.get("value")) or 0.0
        share = (v / lv) if lv and lv > 0 else 1.0 / n
        out.append(round(q0 * share, 6))
    return out


# ───────────────────────────────────────────────────────────── the matcher
def _score(it: Item, pc: Piece, dd: int) -> float:
    sc = 1000.0 - 100.0 * dd
    if it.need_q > 0 and pc.rem_q is not None:
        if abs(pc.rem_q - it.need_q) < EPS:
            sc += 60
        elif pc.rem_q > it.need_q:
            sc += 25
    elif it.need_q <= 0 and it.need_v > 0 and pc.rem_v > 0:
        r = pc.rem_v / it.need_v
        if 0.85 <= r <= 1.15:
            sc += 40
    if it.value > 0 and pc.value > 0 and it.need_q > 0 and pc.qty:
        # price plausibility only breaks ties (Enhanced Monitor prices are not reliable)
        r = (pc.value / pc.qty) / (it.value / it.qty) if it.qty else 1.0
        if 0.85 <= r <= 1.15:
            sc += 10
    return sc


def assign(items: List[Item], pieces: List[Piece], tol: int = TOL_DAYS_DEFAULT):
    """Greedy global assignment, best pairs first (score, then oldest item, then lowest receipt)."""
    pairs = []
    for it in items:
        if it.date is None or it.conf not in ("mapped", "auto"):
            continue
        for pc in pieces:
            dd = abs((pc.date - it.date).days)
            if dd > tol:
                continue
            pairs.append((-_score(it, pc, dd), it.date, it.order_id, it.item_id, pc.receipt_id, pc.line_key, pc.piece_no, dd, it, pc))
    pairs.sort(key=lambda p: p[:7])
    for *_k, dd, it, pc in pairs:
        qty_mode = it.qty and it.qty > 0
        if qty_mode:
            if it.need_q <= EPS:
                continue
            if pc.qty is None:                                   # quantity of the ledger line unknown
                if pc.rem_v <= EPS:
                    continue
                take, taken_v = it.need_q, pc.rem_v
                pc.rem_v = 0.0
                it.qty_unverified = True
            else:
                if (pc.rem_q or 0) <= EPS:
                    continue
                take = min(pc.rem_q, it.need_q)
                taken_v = pc.value * take / pc.qty if pc.qty else 0.0
                pc.rem_q -= take
                pc.rem_v = max(pc.rem_v - taken_v, 0.0)
            it.need_q -= take
            it.cov_q += take
            it.cov_v += taken_v
        else:
            if it.need_v <= EPS or pc.rem_v <= EPS:
                continue
            take_v = min(pc.rem_v, it.need_v)
            pc.rem_v -= take_v
            it.need_v -= take_v
            it.cov_v += take_v
            take, taken_v = None, take_v
            it.qty_unverified = True
        it.used.append({"line_key": pc.line_key, "piece_no": pc.piece_no, "receipt_id": pc.receipt_id, "decree": pc.decree,
                        "item": pc.item_name, "date": pc.date.isoformat(), "dd": dd, "qty": take, "value": round(taken_v, 2),
                        "piece_qty": pc.qty, "piece_value": round(pc.value, 2), "kind": pc.kind, "site": pc.site})


def _finish_item(it: Item, order_decree: str):
    if it.conf == "ignored":
        it.status = "IGNORED"
        return
    if it.conf == "unresolved":
        it.status = "UNMAPPED"
        return
    if it.qty and it.qty > 0:
        it.coverage = min(it.cov_q / it.qty, 1.0)
    elif it.value and it.value > 0:
        it.coverage = min(it.cov_v / it.value, 1.0)
    else:
        it.coverage = 1.0 if it.used else 0.0
    if not it.used or it.coverage <= EPS:
        it.status = "NO_MATCH"
        return
    if it.coverage < COVER_FULL:
        it.status = "PARTIAL"
        it.reasons.append(f"covered {it.coverage:.0%}")
        return
    solid = all(u["dd"] == 0 for u in it.used) and not it.qty_unverified
    if it.value and it.value > 0 and it.cov_v > 0:
        r = it.cov_v / it.value
        if r < 0.33 or r > 3.0:
            solid = False
            it.reasons.append("value_far_from_receipt")
        elif r < 0.85 or r > 1.15:
            it.reasons.append("value_differs")
    if it.qty_unverified:
        it.reasons.append("receipt_quantity_unknown")
    if any(u["dd"] for u in it.used):
        it.reasons.append("date_shifted")
    if order_decree and any(u["decree"] and u["decree"] != order_decree for u in it.used):
        it.reasons.append("other_decree")
    it.status = "SOLID" if solid else "STRONG"


def evaluate_patient(pending: List[Item], done: List[Item], pieces: List[Piece], *, tol: int = TOL_DAYS_DEFAULT) -> None:
    """Mutates `pending` items (status / used / coverage).  `done` = the patient's completed orders' items (pre-consumption)."""
    by_canon: Dict[str, List[Piece]] = {}
    for pc in pieces:
        by_canon.setdefault(pc.canon, []).append(pc)
    d_by, p_by = {}, {}
    for it in done:
        if it.canon:
            d_by.setdefault(it.canon, []).append(it)
    for it in pending:
        if it.canon:
            p_by.setdefault(it.canon, []).append(it)
    for canon in set(d_by) | set(p_by):
        pcs = by_canon.get(canon, [])
        if not pcs:
            continue
        for it in d_by.get(canon, []):
            it.reset()
        assign(d_by.get(canon, []), pcs, tol)          # phase A: registered doses use their pieces first
        assign(p_by.get(canon, []), pcs, tol)          # phase B: pending items get what is left


# ───────────────────────────────────────────────────────────── order level
ITEM_POINTS = {"SOLID": 100, "STRONG": 80}


def summarize_order(items: List[Item], *, has_nid: bool, created_at: Optional[dt.datetime], ledger_asof: Optional[dt.datetime],
                    now: dt.datetime, stale_hours: int = STALE_HOURS_DEFAULT, order_decree: str = "") -> dict:
    """Final per-item statuses (TOO_NEW / STALE / NO_NID refine NO_MATCH) and the order status."""
    stale = ledger_asof is None or (now - ledger_asof) > dt.timedelta(hours=stale_hours)
    too_new = bool(created_at and ledger_asof and created_at > ledger_asof)
    for it in items:
        _finish_item(it, order_decree)
        if not has_nid and it.status not in ("IGNORED",):
            it.status = "NO_NID"
        elif it.status == "NO_MATCH":
            if too_new:
                it.status = "TOO_NEW"
                it.reasons.append("saved after the last ledger sync")
            elif stale:
                it.status = "STALE"
                it.reasons.append("ledger older than %dh" % stale_hours)
    live = [i for i in items if i.status != "IGNORED"]
    if not live:
        return {"status": "CANNOT_EVALUATE", "score": 0.0, "reasons": ["all_items_ignored"]}
    st = [i.status for i in live]
    reasons: List[str] = []
    n_ok = sum(s in ("SOLID", "STRONG") for s in st)
    n_part = st.count("PARTIAL")
    n_no = st.count("NO_MATCH")
    n_u = sum(s in ("UNMAPPED", "TOO_NEW", "STALE", "NO_NID") for s in st)
    if not has_nid:
        reasons.append("no_national_id")
    if "UNMAPPED" in st:
        reasons.append(f"unmapped_items:{st.count('UNMAPPED')}")
    if "STALE" in st:
        reasons.append("ledger_stale")
    if "TOO_NEW" in st:
        reasons.append("too_new")
    if st and all(s == "SOLID" for s in st):
        status = "ALL_SOLID"
    elif st and all(s in ("SOLID", "STRONG") for s in st):
        status = "ALL_MATCHED"
    elif n_ok or n_part:
        status = "PARTLY_BILLED"
    elif n_u:
        status = "TOO_NEW" if all(x == "TOO_NEW" for x in st) else "CANNOT_EVALUATE"
    else:
        status = "NOT_FOUND"
    pts = []
    for i in live:
        if i.status in ITEM_POINTS:
            pts.append(ITEM_POINTS[i.status])
        elif i.status == "PARTIAL":
            pts.append(50 * i.coverage)
        else:
            pts.append(0)
    score = round(sum(pts) / len(pts), 1) if pts else 0.0
    for i in live:
        for r in i.reasons:
            if r in ("other_decree", "value_differs", "value_far_from_receipt", "date_shifted", "receipt_quantity_unknown") and r not in reasons:
                reasons.append(r)
    return {"status": status, "score": score, "reasons": reasons}


def evidence_sig(order_status: str, items: List[Item]) -> str:
    parts = [order_status]
    for it in sorted(items, key=lambda x: x.item_id):
        parts.append(f"{it.item_id}:{it.status}:" + ",".join(sorted(f"{u['line_key']}.{u['piece_no']}" for u in it.used)))
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:20]


def item_json(it: Item) -> dict:
    return {"item_id": it.item_id, "name": it.name, "qty": it.qty, "value": round(it.value or 0, 2),
            "date": it.date.isoformat() if it.date else None, "canon": it.canon, "conf": it.conf, "status": it.status,
            "coverage": round(it.coverage, 3), "reasons": it.reasons, "pieces": it.used}
