"""Refused bills monitor split over parallel SMC sessions (same plan -> shards -> finish design as ph_audit_shard.py).
READ-ONLY on the SMC site. Discovery and monitoring are ONE pass: each decree's receipt list is read once.
   python rbrm_shard.py plan   --sessions 20 [--limit 3]     -> rbrm_plan.json + the job matrix
   python rbrm_shard.py shard  --site old --shard 1 [--dry-run]
   python rbrm_shard.py finish
The plan holds decree numbers only (no patient data)."""
import argparse, collections, datetime as dt, glob, json, os, random, sys, time
import rbrm_monitor as M
import rbrm_trace as T
import sf_receipt_sync as S
import supabase_client as db

SITES, PLAN, RESULTS = ("new", "old"), "rbrm_plan.json", "results"

def dashboard(smc):
    rows, total = smc.card_rows("R01", dt.date(2000, 1, 1), S.cairo_today())
    if len(rows) < total: raise RuntimeError(f"dashboard says {total} bills but only {len(rows)} rows were read")
    return {r["decree"]: r for r in rows}

def assign(tracked, listed):
    """-> {site: {decree: weight}}. Every decree goes to exactly ONE site, so two sessions never write the same bill.
    tracked: bills in the database. listed: {site: set of decrees on that site's R01 card}."""
    out, account, weight = {s: {} for s in SITES}, {}, {}
    for b in tracked:
        d = b["decree_number"]
        if b["state"] == "APPROVED": continue
        weight[d] = weight.get(d, 1) + 1
        if (b.get("site") or {}).get("account"): account[d] = b["site"]["account"]
    either = []
    for d in sorted(set(weight) | listed["new"] | listed["old"]):
        on = [s for s in SITES if d in listed[s]]
        if d in account: out[account[d]][d] = weight[d]
        elif len(on) == 2: either.append(d)                       # both sites list it: balances the two
        else: out[on[0] if on else "new"][d] = weight.get(d, 1)
    for d in either:
        out[min(SITES, key=lambda s: sum(out[s].values()))][d] = weight.get(d, 1)
    return out

def sessions_per_site(weights, total):
    """Sessions in proportion to each site's work, so both sites finish together. At least one for a site that has work."""
    load = {s: sum(weights[s].values()) for s in SITES}
    if not all(load.values()): return {s: total if load[s] else 0 for s in SITES}
    first = min(total - 1, max(1, round(total * load["new"] / sum(load.values()))))
    return {"new": first, "old": total - first}

def split(weights, n):
    """Heaviest decree first onto the lightest session."""
    bins, load = [[] for _ in range(n)], [0] * n
    for d in sorted(weights, key=lambda d: (-weights[d], d)):
        i = load.index(min(load)); bins[i].append(d); load[i] += weights[d]
    return [b for b in bins if b]

def plan(a):
    listed, review, errors = {}, {}, []
    for site in SITES:
        try:
            smc = M.login(site)
            listed[site] = set(dashboard(smc))
            try:
                review[site] = T.cards(smc, S.cairo_today())
                print(f"{site}: cards read, {sum(x[0] in T.REVIEW_CARDS for v in review[site].values() for x in v)} bills under review")
            except (Exception, SystemExit) as e:
                errors.append(f"{site}: review cards not read, bills under review may show as refused ({str(e)[:150]})")
        except (Exception, SystemExit) as e:
            listed[site] = set(); errors.append(f"{site}: dashboard not read, new refused bills were not looked for there ({str(e)[:150]})")
    if len(errors) == 2: raise SystemExit("\n".join(errors))
    shards = {}
    bills = M.every("rbrm_bills", "receipt_id")
    ctx = T.load()
    work = assign(bills + (T.extra(ctx, bills) if ctx.on else []), listed)
    per = sessions_per_site(work, max(2, min(a.sessions, 20)))
    for site, weights in work.items():
        parts = split(weights, per[site]) if per[site] else []
        shards[site] = [p[:a.limit] if a.limit else p for p in parts]
        print(f"{site}: {len(weights)} decrees over {len(parts)} session(s): {[len(p) for p in shards[site]]}")
    for e in errors: print("::warning::" + e)
    matrix = [{"site": s, "shard": i + 1} for s in SITES for i in range(len(shards[s]))]
    json.dump({"shards": shards, "review": review, "errors": errors}, open(PLAN, "w"))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f: f.write(f"count={len(matrix)}\nmatrix={json.dumps(matrix)}\n")

def shard(a):
    planned = json.load(open(PLAN))
    decrees, read = planned["shards"][a.site][a.shard - 1], planned.get("review", {})
    complete = all(s in read for s in SITES)                      # absence proves something only if both accounts were read
    why = collections.Counter()
    cat, oos, bills = M.catalogue(), M.out_of_scope(), M.every("rbrm_bills", "receipt_id")
    known, groups = {b["receipt_id"] for b in bills}, {}
    for b in bills:
        if b["state"] != "APPROVED": groups.setdefault(b["decree_number"], []).append(b)
    ctx = T.load(decrees)
    decrees = T.unread_first(ctx, decrees) if ctx.on else decrees
    time.sleep(random.uniform(0, a.stagger))                      # the sessions do not all log in in the same second
    smc = M.login(a.site)
    n = {"decrees": 0, "read": 0, "missing": 0, "undecided": 0, "new": 0, "failed": 0, "on_review": 0, "review_unclear": 0}
    patients = None
    for decree in decrees:
        try:
            found = M.receipts(smc, decree)
            if found is None: n["failed"] += 1; continue
            found, moved, unclear = T.on_cards(found, [r for s in SITES for r in read.get(s, {}).get(str(decree), [])], complete, why)
            n["on_review"] += moved; n["review_unclear"] += unclear
            refused = {r: v for r, v in found.items() if r not in known and v[0].upper().startswith("R")}
            todo = list(groups.get(decree, []))
            if refused:
                if patients is None: patients = dashboard(smc)
                p = patients.get(decree)
                if p:
                    stubs = [{"receipt_id": r, "decree_number": decree, "national_id": p["patient_id"], "lines_count": 0, "value_2023": 0, "value_2017": 0, "reduction": 0,
                              "site": {**row, "notes": notes, "patient_name": p["patient_name"], "account": a.site}} for r, (_, notes, row) in refused.items()]
                    saved = [{**s, "state": "OUTSTANDING"} for s in stubs] if a.dry_run else db.insert_many("rbrm_bills", stubs)
                    n["new"] += len(saved); todo += saved
            M.check_decree(smc, found, todo, cat, a.site, a.dry_run, n, oos)
            T.record(smc, decree, found, ctx.watch.get(str(decree), set()) | {b["receipt_id"] for b in todo}, ctx, a.site, a.dry_run)
            n["decrees"] += 1
        except S.FetchFailed: raise
        except Exception as e:
            n["failed"] += 1; print(f"::warning::decree {decree}: {type(e).__name__}: {str(e)[:150]}", flush=True)
        if (n["decrees"] + n["failed"]) % 25 == 0: print(f"  {n['decrees'] + n['failed']}/{len(decrees)}", flush=True)
    os.makedirs(RESULTS, exist_ok=True)
    n.update(why)
    json.dump(n, open(f"{RESULTS}/result_{a.site}_{a.shard}.json", "w"))
    print(n)

def finish(a):
    p = json.load(open(PLAN))
    wanted = sum(len(v) for v in p["shards"].values())
    files = glob.glob(f"{RESULTS}/**/result_*.json", recursive=True)
    total = {}
    for f in files:
        for k, v in json.load(open(f)).items(): total[k] = total.get(k, 0) + v
    text = f"Refused bills: {len(files)}/{wanted} sessions finished | {total}"
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f: f.write(text + "\n" + "".join(f"- {e}\n" for e in p["errors"]))
    try: T.refresh()
    except Exception as e: print("::warning::tracing snapshot not refreshed:", type(e).__name__)
    if len(files) < wanted or total.get("failed") or p["errors"]: sys.exit(1)

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan", "shard", "finish"])
    ap.add_argument("--sessions", type=int, default=20); ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--site", choices=SITES); ap.add_argument("--shard", type=int)
    ap.add_argument("--stagger", type=float, default=20); ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    {"plan": plan, "shard": shard, "finish": finish}[a.cmd](a)

if __name__ == "__main__": main()
