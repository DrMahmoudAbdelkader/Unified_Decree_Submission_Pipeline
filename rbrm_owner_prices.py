"""Owner's 2017 decisions (Jan 2027). They override rbrm_catalog, so no database step is needed. Pure data + logic."""
import re
from collections import Counter
import rbrm_core as C

# name as the receipts portal writes it -> (code used only when the catalog has no entry for that name, unit price)
PRICES = {
    "كريتانيين بالسيروم": ("514", 25), "الكرياتنين بالسيرم": ("514", 25), "الكرياتنين بالسيروم": ("514", 25), "كرياتنين بالسيرم": ("514", 25),
    "موجات صوتية على الغدة الدرقية\\الرقبة": ("9101", 260), "موجات صوتية على الغدة الدرقية\\\\الرقبة": ("9101", 260),
    "دوبلكس على اوردة الذراع": ("9102", 260), "موجات صوتية عن طريق المهبل": ("9103", 240), "دوبلكس على اوردة الساق": ("9104", 470),
    "اشعة على الصدر": ("9105", 120), "ماموجرام على الثديين": ("9106", 310), "موجات صوتية على الاجزاء الصغيرة": ("9107", 260),
    "موجات صوتية على الثدى": ("9108", 310), "اشعة على اليد /القدم": ("9109", 120), "بي سي ار": ("9110", 650), "اشعة على مفصل الركبة": ("9111", 120),
    "اشعة مقطعية على الصدر بالصبغة": ("9112", 1175), "دوبلكس على اوردة وشرايين الرقبة": ("9113", 1100),
    "اشعة مقطعية على الصدر والبطن والحوض بالصبغة": ("9114", 1525), "اشعة مقطعية على المخ بدون صبغة": ("9115", 250),
    "تلفزيونيه على الراس والرقبه": ("9116", 260), "دوبلكس على شرايين الساق": ("9117", 470), "اشعة على الحوض": ("9118", 120),
    "اشعة مقطعية على المخ بالصبغة": ("9119", 1000), "رسم قلب بالمجهود": ("9120", 120), "موجات صوتيه على الرحم عن طريق المهبل": ("9121", 260),
    "اتش دي ال": ("9122", 35), "اشعة على الفقرات الصدرية": ("9123", 120), "اشعة على الفقرات العنقية": ("9124", 120),
    "اشعة على الفقرات القطنية": ("9125", 120), "اشعة على مفصل الحوض": ("9126", 120), "اشعة مقطعية على القلب بالصبغة": ("9127", 470),
    "دهون ثلاثيه": ("9128", 40), "سي ايه 15.3": ("580", 140), "سي ايه ايه": ("9129", 95), "مزرعة من السائل البلورى من الرئه": ("9130", 80),
    "TIBC": ("539", 80),
}
# never repriced, never counted as an unknown service
EXCLUDED = ("عينه صغرى", "جهاز مسح ذرى بوزيترونى", "مسح ذرى بوزيترونى", "اخذ عينه تحت الاشعه", "صبغ مناعى", "بذل نخاع من النسيج")
# decree-page (English) names whose cap the owner applied by hand: every line with that name above the cap is lowered
SITE_CAPS = {"CBC": 55, "T. Bilirubin": 25, "D. Bilirubin": 25, "blood gases": 140}
# decree-page name -> the portal (Arabic) names of the SAME line: a name rule on it must stand in for that recorded line, never add to it
SITE_ALIASES = {"creatinine clearance": tuple(n for n, (code, _) in PRICES.items() if code == "514")}
EXCLUDED_KEYS = frozenset(C.norm(n, False) for n in EXCLUDED)


def apply(cat):
    """change a C.catalog() dict in place and return it"""
    for name, (code, price) in PRICES.items():
        k = C.norm(name, False)
        cat[k] = {**cat.get(k, {"code": code, "name": name}), "price_2017": float(price)}
    for k in EXCLUDED_KEYS: cat.pop(k, None)
    return cat


def iso(t):
    m = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", str(t or ""))
    if m: return f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(t or ""))
    return m[0] if m else None


FIELDS = ("dispensing_date", "item_name", "service_code", "qty", "unit_2023", "price_2017")


def above(items, cat):
    """the bill's lines priced above the list, as rbrm_lines fields"""
    out = []
    for i in items:
        e = cat.get(C.norm(i.get("Item_Name"), False))
        try: qty, total = float(i.get("Quantity") or 1) or 1.0, float(i["Price"])
        except (KeyError, TypeError, ValueError): continue
        if e and total / qty > e["price_2017"] + C.TOL / qty:
            out.append(dict(zip(FIELDS, (iso(i.get("Dispensing_Date")), i["Item_Name"], e["code"], qty, round(total / qty, 2), e["price_2017"]))))
    return out


def merge(recorded, items, cat):
    """-> (lines, changed). Recorded lines are kept (they are the history), excluded services are dropped, and every line the site
    still shows above the list is added or takes the place of its old record (same date, quantity and service)."""
    sig = lambda ls: Counter((str(l.get("dispensing_date"))[:10], str(l.get("service_code")), float(l["qty"]), round(float(l["unit_2023"]), 2), float(l["price_2017"])) for l in ls)
    pool = [l for l in recorded if C.norm(l.get("item_name"), False) not in EXCLUDED_KEYS]
    now = above(items, cat)
    for n in now:
        same = [l for l in pool if str(l.get("dispensing_date"))[:10] == str(n["dispensing_date"]) and float(l["qty"]) == n["qty"]
                and (str(l.get("service_code")) == str(n["service_code"]) or C.norm(l.get("item_name"), False) == C.norm(n["item_name"], False))]
        if same: pool.remove(min(same, key=lambda l: abs(float(l["unit_2023"]) - n["unit_2023"])))
    lines = [{k: l.get(k) for k in FIELDS} for l in pool] + now
    return [{**l, "line_no": i} for i, l in enumerate(lines, 1)], sig(lines) != sig(recorded)


def totals(lines):
    old = sum(float(l["qty"]) * float(l["unit_2023"]) for l in lines); new = sum(float(l["qty"]) * float(l["price_2017"]) for l in lines)
    return {"lines_count": len(lines), "value_2023": round(old, 2), "value_2017": round(new, 2), "reduction": round(old - new, 2)}
