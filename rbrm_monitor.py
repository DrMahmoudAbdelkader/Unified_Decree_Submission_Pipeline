"""Reads each tracked bill on the SMC site and stores its real state. READ-ONLY on the site.
   python rbrm_monitor.py --shard 1 --of 5 [--limit 3] [--dry-run]"""
import argparse, datetime as dt, os, re
from bs4 import BeautifulSoup
import rbrm_core as C
import sf_receipt_sync as S
import supabase_client as db

def every(table, order):
    out = []
    while True:
        part = db.select(table, filters={"offset": str(len(out))}, order=order, limit=1000)
        out += part
        if len(part) < 1000: return out

def receipts(smc, decree):
    """receipt_id -> (status code, notes oldest..latest); None = page not read."""
    r = smc.request("POST", "/smc//HospDecreeReceipts/GetHospitalDecreeReceipts", data={"decreeId": decree},
                    headers={"Referer": f"{smc.base}/smc/HospDecreeReceipts/Create?decreeId={decree}"})
    rows = S.parse_receipts_list(r.text) if r.status_code == 200 else None
    if rows is None: return None
    notes = {}
    for tr in BeautifulSoup(r.text, "html.parser").select("#hospDecreeReceiptTblId tr.item"):
        td = tr.find_all("td")
        if len(td) < 8: continue
        i = tr.find("input", class_="ID")
        rid = S.digits((i and i.get("value")) or td[0].get_text())
        parts = [BeautifulSoup(p, "html.parser").get_text(" ").strip() for p in re.split(r"<br\s*/?>", td[4].decode_contents())]
        notes[rid] = [p for p in parts if p]
    return {x["receipt_id"]: (x["status"], notes.get(x["receipt_id"], []), x) for x in rows}

def judge(bill, code, notes, details, cat, oos=frozenset()):
    """-> new state, or None when it cannot be decided (the stored state is kept).
    oos = normalised names of services the owner decided have NO 2017 price (table rbrm_out_of_scope_services): they are not "unknown" any more."""
    first = C.state(code, notes, 1)
    if first != "OUTSTANDING": return first
    d = details()
    if not d or not d["items"]: return None
    items = [(i["Item_Name"], float(i["Quantity"]) or 1, float(i["Price"])) for i in d["items"]]
    p = C.price_bill(items, cat)
    # lab / scan lines carry no drug unit; medicines and supplies are not on the 2017 service list
    unknown = [i["Item_Name"] for i in d["items"] if str(i.get("Unit") or "N/A").strip() == "N/A" and "مستلزمات" not in i["Item_Name"] and i["Item_Name"] in p["unmapped"] and C.norm(i["Item_Name"], False) not in oos]
    bill["unknown_services"] = unknown
    if p["reduction"] > C.TOL or unknown: return "OUTSTANDING"
    if len(items) - len(p["unmapped"]) < bill["lines_count"]: return "OUTSTANDING"
    # nothing above the 2017 list: either it was repriced, or the refusal was wrong from the start
    return "REPRICED_AWAITING_RESUBMIT" if float(bill["reduction"] or 0) > C.TOL else "ALREADY_COMPLIANT"

def fill(bill, items, cat, dry):
    """A discovered bill has no lines yet: store the lines priced above the 2017 list."""
    lines = []
    for i in items:
        e = cat.get(C.norm(i["Item_Name"], False)); qty = float(i["Quantity"]) or 1; unit = float(i["Price"]) / qty
        if not e or unit <= e["price_2017"] + C.TOL / qty: continue
        m = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", i.get("Dispensing_Date") or "")
        lines.append({"receipt_id": bill["receipt_id"], "line_no": len(lines) + 1, "dispensing_date": f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}" if m else None,
                      "item_name": i["Item_Name"], "service_code": e["code"], "qty": qty, "unit_2023": round(unit, 2), "price_2017": e["price_2017"]})
    if not lines or len(lines) <= (bill.get("lines_count") or 0): return      # never shrink what was recorded
    old = sum(x["qty"] * x["unit_2023"] for x in lines); new = sum(x["qty"] * x["price_2017"] for x in lines)
    totals = {"lines_count": len(lines), "value_2023": round(old, 2), "value_2017": round(new, 2), "reduction": round(old - new, 2)}
    bill.update(totals)
    if not dry:
        db.upsert("rbrm_lines", lines, "receipt_id,line_no")
        db.update("rbrm_bills", bill["receipt_id"], totals, "receipt_id")

def login(account):
    k = "SMC_OLD" if account == "old" else "SMC_RECEIPTS"
    base = (os.environ.get("SMC_OLD_BASE_URL") if account == "old" else os.environ.get("SMC_BASE_URL")) or S.BASE_URL_DEFAULT
    smc = S.SMC(base, os.environ[k + "_USERNAME"], os.environ[k + "_PASSWORD"], *S.SITE_DEFAULTS[account])
    if not smc.login_retry(): raise SystemExit("SMC login failed: " + account)
    return smc

def check_decree(smc, found, bills, cat, site, dry, n, oos=frozenset()):
    """Judge every tracked bill of ONE decree from its receipt list (`found`) and store the result."""
    for b in bills:
        rid = b["receipt_id"]
        if found is None or rid not in found: n["missing"] += 1; continue
        code, notes, row = found[rid]
        seen = {}
        def details():
            d = smc.receipt_details(rid)
            if d: fill(b, d["items"], cat, dry)
            if d: seen.update(header={k: v for k, v in d.items() if k != "items"}, items=d["items"])
            return d
        st = judge(b, code, notes, details, cat, oos)
        if not st: n["undecided"] += 1; continue
        if code.upper().startswith("R") and not seen and not (b.get("site") or {}).get("items"): details()
        n["read"] += 1
        if dry: print(rid, code, b["state"], "->", st)
        else: db.update("rbrm_bills", rid, {"state": st, "site": {**(b.get("site") or {}), **row, "notes": notes, "account": site, "category": C.classify(notes[-1]) if notes else None, "unknown_services": b.get("unknown_services", []), **seen}, "latest_note": notes[-1] if notes else None, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}, "receipt_id")

def catalogue():
    return C.catalog([{"code": r["service_code"], "name": r["name_ar"], "price_2017": float(r["price_2017"])} for r in every("rbrm_catalog", "service_code,name_ar")])

def out_of_scope():
    """services the owner marked as having no 2017 price; the table may not exist yet (then nothing is excluded)"""
    try: return frozenset(r["name_key"] for r in every("rbrm_out_of_scope_services", "name_key"))
    except Exception: return frozenset()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="new", choices=["new", "old"]); ap.add_argument("--shard", type=int, default=1); ap.add_argument("--of", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0); ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cat = catalogue(); oos = out_of_scope()
    groups = {}
    for b in every("rbrm_bills", "receipt_id"):
        if b["state"] != "APPROVED" and ((b.get("site") or {}).get("account") or "new") == a.site: groups.setdefault(b["decree_number"], []).append(b)
    todo = sorted(groups)[a.shard - 1::a.of]
    if a.limit: todo = todo[:a.limit]
    smc = login(a.site)
    n = {"read": 0, "missing": 0, "undecided": 0}
    for decree in todo:
        check_decree(smc, receipts(smc, decree), groups[decree], cat, a.site, a.dry_run, n, oos)
    print(n, "decrees:", len(todo))

if __name__ == "__main__": main()
