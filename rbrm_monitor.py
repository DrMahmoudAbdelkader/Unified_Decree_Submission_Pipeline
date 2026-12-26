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

def judge(bill, code, notes, details, cat):
    """-> new state, or None when it cannot be decided (the stored state is kept)."""
    first = C.state(code, notes, 1)
    if first != "OUTSTANDING": return first
    d = details()
    if not d or not d["items"]: return None
    items = [(i["Item_Name"], float(i["Quantity"]) or 1, float(i["Price"])) for i in d["items"]]
    p = C.price_bill(items, cat)
    # "repriced" needs proof: nothing above 2017 AND enough lines recognised
    if len(items) - len(p["unmapped"]) < bill["lines_count"]: return "OUTSTANDING"
    return C.state(code, notes, p["reduction"], float(bill["reduction"]))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shard", type=int, default=1); ap.add_argument("--of", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0); ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cat = C.catalog([{"code": r["service_code"], "name": r["name_ar"], "price_2017": float(r["price_2017"])} for r in every("rbrm_catalog", "service_code,name_ar")])
    groups = {}
    for b in every("rbrm_bills", "receipt_id"):
        if b["state"] != "APPROVED": groups.setdefault(b["decree_number"], []).append(b)
    todo = sorted(groups)[a.shard - 1::a.of]
    if a.limit: todo = todo[:a.limit]
    smc = S.SMC(os.environ.get("SMC_BASE_URL", S.BASE_URL_DEFAULT), os.environ["SMC_RECEIPTS_USERNAME"], os.environ["SMC_RECEIPTS_PASSWORD"], *S.SITE_DEFAULTS["new"])
    if not smc.login_retry(): raise SystemExit("SMC login failed")
    n = {"read": 0, "missing": 0, "undecided": 0}
    for decree in todo:
        found = receipts(smc, decree)
        for b in groups[decree]:
            rid = b["receipt_id"]
            if found is None or rid not in found: n["missing"] += 1; continue
            code, notes, row = found[rid]
            seen = {}
            def details():
                d = smc.receipt_details(rid)
                if d: seen.update(header={k: v for k, v in d.items() if k != "items"}, items=d["items"])
                return d
            st = judge(b, code, notes, details, cat)
            if not st: n["undecided"] += 1; continue
            n["read"] += 1
            if a.dry_run: print(rid, code, b["state"], "->", st)
            else: db.update("rbrm_bills", rid, {"state": st, "site": {**(b.get("site") or {}), **row, "notes": notes, **seen}, "latest_note": notes[-1] if notes else None, "checked_at": dt.datetime.now(dt.timezone.utc).isoformat()}, "receipt_id")
    print(n, "decrees:", len(todo))

if __name__ == "__main__": main()
