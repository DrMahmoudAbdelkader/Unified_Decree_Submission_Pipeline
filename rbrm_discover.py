"""Adds every refused bill on the dashboard (card R01) that the database does not have yet.
   python rbrm_discover.py [--dry-run]"""
import datetime as dt, os, sys
import rbrm_monitor as M
import sf_receipt_sync as S
import supabase_client as db

def new_stubs(smc, rows, known):
    patients = {r["decree"]: r for r in rows}
    stubs, unread, refused = [], [], 0
    for decree, p in patients.items():
        found = M.receipts(smc, decree)
        if found is None: unread.append(decree); continue
        for rid, (code, notes, row) in found.items():
            if not code.upper().startswith("R"): continue
            refused += 1
            if rid not in known:
                stubs.append({"receipt_id": rid, "decree_number": decree, "national_id": p["patient_id"], "lines_count": 0, "value_2023": 0, "value_2017": 0,
                              "reduction": 0, "site": {**row, "notes": notes, "patient_name": p["patient_name"]}})
    return stubs, unread, refused

def main():
    smc = S.SMC(os.environ.get("SMC_BASE_URL", S.BASE_URL_DEFAULT), os.environ["SMC_RECEIPTS_USERNAME"], os.environ["SMC_RECEIPTS_PASSWORD"], *S.SITE_DEFAULTS["new"])
    if not smc.login_retry(): raise SystemExit("SMC login failed")
    rows, total = smc.card_rows("R01", dt.date(2000, 1, 1), S.cairo_today())
    if len(rows) < total: raise SystemExit(f"dashboard says {total} bills but only {len(rows)} rows were read")
    known = {b["receipt_id"] for b in M.every("rbrm_bills", "receipt_id")}
    stubs, unread, refused = new_stubs(smc, rows, known)
    print(f"dashboard bills {total} | refused receipts found {refused} | new {len(stubs)} | decrees not read {len(unread)}")
    if "--dry-run" not in sys.argv:
        for i in range(0, len(stubs), 200): db.insert_many("rbrm_bills", stubs[i:i + 200])
    if refused < total or unread: print(f"::warning::{total - refused} dashboard bills not accounted for")

if __name__ == "__main__": main()
