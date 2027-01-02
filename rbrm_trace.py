"""Status of every tracked bill, recorded during the daily monitor pass (READ-ONLY on the SMC site).
Writes only rbrm_trace, rbrm_trace_events and the verdict of rbrm_local_lines."""
import datetime as dt, os
from collections import Counter
import requests
import rbrm_core as C, rbrm_owner_prices as O, supabase_client as db

# verdicts that a fresh reading of the bill may still change
UNVERIFIED = ("NO_READING", "LINE_NOT_FOUND", "UNKNOWN_OLD_READING")
RECHECK = UNVERIFIED + ("NOT_REPRICED",)
SITES = ("new", "old")
# dashboard cards of the bills under review; R01 is the returns card
REVIEW_CARDS = {"A01": "مراجعة — طبيب", "A02": "مراجعة — صيدلي", "A0": "مراجعة — مالي وإداري"}

def cards(smc, today):
    """{decree: [[card, invoice value or None, [numbers in the row]], ...}} of every card that lists its bills.
    The paid card shows totals only, so it is not read. All of these are required: a missing card would look like acceptance."""
    out = {}
    for flag in (*REVIEW_CARDS, "P", "R01"):
        rows, total = smc.card_rows(flag, dt.date(2000, 1, 1), today)
        if len(rows) < total: raise RuntimeError(f"card {flag}: {total} bills but only {len(rows)} rows were read")
        print(f"  card {flag}: {len(rows)} row(s)", flush=True)
        for r in rows:
            v = r.get("invoice_value")
            out.setdefault(str(r["decree"]), []).append([flag, None if v is None else float(v), r.get("refs") or []])
    return out

def whole(value):
    """The cards print the invoice value WITHOUT its piasters (1440.88 shows as 1440), so both sides are compared that way."""
    return int(float(value) + 1e-6)

def on_cards(found, rows, complete=False, why=None):
    """Where each open bill of ONE decree is now. The decree's receipt list can keep an old R../A.. status, the cards are current.
    1. by BILL NUMBER, when the card row carries it (the value may differ: a bill on P or R01 can be edited).
    2. by value, only when it cannot belong to another bill.
    3. neither, and no card row of the decree is left unexplained: the bill is on no card -> accepted and paid (M0).
    complete: the cards of BOTH accounts were read; without that nothing is concluded from absence.
    -> (found, moved to review or accepted, left because it could not be told apart). why: Counter of reasons."""
    out, unclear, moved = dict(found), 0, 0
    why = Counter() if why is None else why
    open_ = {r: v for r, v in found.items() if v[0].upper().startswith(("R", "A", "P"))}
    left, at = list(rows), {}
    for row in list(left):
        for rid in open_:
            if len(row) > 2 and rid in row[2]:
                at[rid] = (row[0], "bill_no"); left.remove(row); break
    by_value = {}
    for rid, v in open_.items():
        if rid not in at and v[2].get("value") is not None: by_value.setdefault(whole(v[2]["value"]), []).append(rid)
    doubtful = set()
    for value, rids in by_value.items():
        hits = [x for x in left if x[1] is not None and whole(x[1]) == value]
        if not hits: continue
        if len(hits) >= len(rids) and len({x[0] for x in hits}) == 1:
            for rid, x in zip(rids, hits): at[rid] = (x[0], "value"); left.remove(x)
        else:
            doubtful.update(rids)
            for x in hits: left.remove(x)
    for rid, (code, notes, row) in open_.items():
        card, how = at.get(rid, (None, None))
        if card:
            new = card if card != "R01" else (code if code.upper().startswith("R") else "R01")
            label = REVIEW_CARDS.get(card) or {"P": "معلّقة لم ترسل", "R01": "مرتجعة للمستشفى"}[card]
        elif rid in doubtful: unclear += 1; why["why_same_value_as_another_bill"] += 1; continue
        elif code.upper().startswith("P"): why["why_unsent_not_on_a_card"] += 1; continue
        elif not complete: why["why_cards_incomplete"] += 1; continue
        elif left: why["why_card_row_not_matching_any_bill"] += 1; continue
        else: new, how, label = "M0", "absence", "مقبولة ومسددة (خرجت من كل الكروت)"
        why[f"why_{how}_{new[:1]}"] += 1
        if new != code:
            out[rid] = (new, notes, {**row, "status": new, "status_text": label})
            moved += new[:1] in "AM"
    return out, moved, unclear

def page(table, order, columns="*", **f):
    out = []
    while True:
        part = db.select(table, select=columns, filters={**f, "offset": str(len(out))}, order=order, limit=1000)
        out += part
        if len(part) < 1000: return out

class Context:
    def __init__(self):
        self.on, self.watch, self.prev, self.lines, self.todo, self.app = False, {}, {}, {}, set(), {}

def within(table, order, columns, field, values, **f):
    """page() for the rows whose `field` is one of `values` (None = every row)"""
    if values is None: return page(table, order, columns, **f)
    values, out = sorted(map(str, values)), []
    for i in range(0, len(values), 150):
        out += page(table, order, columns, **{**f, field: "in.(" + ",".join(values[i:i + 150]) + ")"})
    return out

def line_key(date, qty, total):
    return (str(date)[:10], float(qty), round(float(total), 2))

def load(decrees=None):
    """decrees: only what ONE session needs (None = everything, for the plan)"""
    ctx = Context()
    try: ctx.prev = {r["receipt_id"]: r for r in within("rbrm_trace", "receipt_id", "receipt_id,code,account", "decree_number", decrees)}
    except Exception as e:      # tracing SQL not installed yet: the monitor runs as before
        print("::warning::tracing off:", type(e).__name__); return ctx
    ctx.on = True
    columns = "line_key,receipt_id,decree_number,dispensing_date,item_name,qty,old_unit,new_unit,verdict"     # every session reads them all
    for l in within("rbrm_local_lines", "line_key", columns, "decree_number", decrees):
        ctx.lines.setdefault(str(l["receipt_id"]), []).append(l)
        ctx.watch.setdefault(str(l["decree_number"]), set()).add(str(l["receipt_id"]))
    for b in within("rbrm_bills", "receipt_id", "receipt_id,decree_number", "decree_number", decrees):
        ctx.watch.setdefault(str(b["decree_number"]), set()).add(str(b["receipt_id"]))
    for a in within("rbrm_reprice_lines", "bill_id,line_no", "receipt_id,dispensing_date,qty,cost_before", "receipt_id",
                    None if decrees is None else ctx.lines, phase="eq.apply", status="eq.REPRICED_OK"):
        if a.get("cost_before") is not None:
            ctx.app.setdefault(str(a["receipt_id"]), Counter())[line_key(a["dispensing_date"], a["qty"], a["cost_before"])] += 1
    accepted = {r for r, v in ctx.prev.items() if str(v["code"]).startswith("M")}
    ctx.todo = {r for r, ls in ctx.lines.items()
                if any(l["verdict"] in UNVERIFIED or (l["verdict"] == "NOT_REPRICED" and r not in accepted) for l in ls)}
    done = accepted - ctx.todo                       # accepted and fully understood: never read again
    ctx.watch = {d: ids - done for d, ids in ctx.watch.items() if ids - done}
    return ctx

def extra(ctx, bills, today=None):
    """Decrees to visit only for tracing, each with the account to look on (a decree with a tracked bill already has one)."""
    have = {str(b["decree_number"]) for b in bills if b.get("state") != "APPROVED"}
    want = sorted(set(ctx.watch) - have - {"None", ""})
    account = {str(r["decree_number"]): r["source_site"]
               for r in within("audit_sf_receipts", "source_site,receipt_id", "decree_number,source_site", "decree_number", want)}
    for b in bills:                                  # an approved bill was read on a known account
        if (b.get("site") or {}).get("account"): account[str(b["decree_number"])] = b["site"]["account"]
    for d in want:                                   # where a bill was actually found beats the ledger
        for rid in ctx.watch[d]:
            if (ctx.prev.get(rid) or {}).get("account"): account[d] = ctx.prev[rid]["account"]
    turn = (today or dt.date.today()).toordinal() % 2    # account unknown: try one site today, the other tomorrow
    return [{"decree_number": d, "state": "TRACE", "site": {"account": account.get(d) or SITES[turn]}} for d in want]

def judge(lines, items, app):
    """Re-judge the still open plan lines of ONE bill against the bill as the site shows it now.
    Lines already settled use up their item first; an app repricing is never counted as a local one."""
    key = lambda d, n, q: (str(d)[:10], C.norm(n, False), float(q))
    pool = [(key(O.iso(i.get("Dispensing_Date")), i["Item_Name"], i.get("Quantity") or 1), float(i["Price"])) for i in items]
    app = Counter(app)
    def take(l, field):
        k, total = key(l["dispensing_date"], l["item_name"], l["qty"]), float(l[field]) * float(l["qty"])
        hit = next((p for p in pool if p[0] == k and abs(p[1] - total) < 0.05), None)
        if hit: pool.remove(hit)
        return hit is not None
    by_app = lambda l: line_key(l["dispensing_date"], l["qty"], float(l["old_unit"]) * float(l["qty"]))
    for l in lines:
        if l["verdict"] in ("LOCAL_REPRICED", "APP_REPRICED"):
            take(l, "new_unit")
            if l["verdict"] == "APP_REPRICED": app[by_app(l)] -= 1
    changed = [dict(l) for l in lines if l["verdict"] in RECHECK]
    for l in changed:
        if app[by_app(l)] > 0:
            app[by_app(l)] -= 1; take(l, "new_unit"); l["verdict"] = "APP_REPRICED"
        else: l["verdict"] = None
    for field, verdict in (("new_unit", "LOCAL_REPRICED"), ("old_unit", "NOT_REPRICED")):
        for l in changed:
            if l["verdict"] is None and take(l, field): l["verdict"] = verdict
    for l in changed: l["verdict"] = l["verdict"] or "LINE_NOT_FOUND"
    return changed

def unread_first(ctx, decrees):
    """if a session runs out of time, the next run reaches what it never read"""
    return sorted(decrees, key=lambda d: all(r in ctx.prev for r in ctx.watch.get(str(d), ())))

def record(smc, decree, found, ids, ctx, account, dry):
    if not ctx.on or dry: return
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows, events = [], []
    for rid in sorted(map(str, ids)):
        if rid not in found: continue                # not listed on this account: keep what we know
        code, notes, row = found[rid]
        old = (ctx.prev.get(rid) or {}).get("code")
        if old != code: events.append({"receipt_id": rid, "from_code": old, "to_code": code})
        rows.append({"receipt_id": rid, "decree_number": decree, "account": account, "code": code, "status_text": row.get("status_text"),
                     "value": row.get("value"), "submitted_at": row.get("registered_at") or None,
                     "category": C.classify(notes[-1]) if notes else None, "note": notes[-1] if notes else None,
                     "refusals": len(notes), "read_at": now})
        if rid in ctx.todo:
            d = smc.receipt_details(rid)
            if d and d["items"]:
                changed = judge(ctx.lines[rid], d["items"], ctx.app.get(rid, {}))
                if changed: db.upsert("rbrm_local_lines", [{**l, "checked_source": "trace", "read_at": now} for l in changed], "line_key")
    if events: db.insert_many("rbrm_trace_events", events)
    if rows: db.upsert("rbrm_trace", rows, "receipt_id")

def refresh():
    """rebuild the snapshot the app reads"""
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    r = requests.post(os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/rpc/rbrm_refresh", json={},
                      headers={"apikey": key, "Authorization": "Bearer " + key}, timeout=300)
    r.raise_for_status()
