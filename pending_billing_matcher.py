# -*- coding: utf-8 -*-
"""
pending_billing_matcher.py  -  nightly engine of the Pending-Billing Reconciler.      (the screen only READS what this writes)

    python pending_billing_matcher.py [--run-id N] [--trigger schedule|workflow_run|manual|dispatch] [--force] [--dry-run] [--report out.json]
    env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   (+ optional PBM_SCOPE = '{"order_ids":[1,2]}' | '{"national_id":"..."}')

FLOW (every step is bounded - this must stay light on the database)
  1  claim a run (pbm_run_claim): never two at once; a scheduled run is skipped if a fresh one finished < 6 h ago
  2  ledger freshness: newest OK row of audit_sf_ingest_log per site (2 tiny reads)
  3  pending orders + items (status <> 'completed') in pages of 500, ONE embedded query, nothing else of the orders table
  4  patients with pending entries only: their COMPLETED orders (pre-consumption) and their ledger pieces from
     (oldest pending date - tolerance) on, in chunks of 40 patients, paged 1000 rows, columns limited, index (patient_id, service_date)
  5  match in memory (pbm_core), then write ONLY findings whose evidence changed (merge-duplicates upsert, 200 per request)
  6  unresolved Enhanced-Monitor item names -> pbm_item_map (status pending) with suggestions; new SMC names -> pbm_item_map (auto)
  Rows it never touches: user_state / user_note / decisions (the user's choices).  It re-opens a rejected proposal only if the evidence changed.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import sys
import time
from typing import Dict, List, Optional

import requests

import pbm_core as C

SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
PAGE = 1000
THROTTLE_S = float(os.environ.get("PBM_THROTTLE_S", "0.05"))
MAX_LEDGER_ROWS = int(os.environ.get("PBM_MAX_LEDGER_ROWS", "700000"))
PATIENT_CHUNK = 40


# ───────────────────────────────────────────────────────────── REST (counts every request: the cost is reported)
class Rest:
    def __init__(self, dry: bool = False):
        self.dry = dry
        self.reqs = 0
        self.rows_read = 0
        self.rows_written = 0
        self.s = requests.Session()

    def _h(self, extra=None):
        h = {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
        h.update(extra or {})
        return h

    def _do(self, method, url, **kw):
        for attempt in range(4):
            self.reqs += 1
            try:
                r = self.s.request(method, url, timeout=60, **kw)
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 500 and attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {url.split('?')[0]} -> {r.status_code}: {r.text[:400]}")
            time.sleep(THROTTLE_S)
            return r
        raise RuntimeError("unreachable")

    def get_all(self, table: str, select: str, filters: Optional[dict] = None, order: Optional[str] = None, cap: int = 10 ** 9) -> List[dict]:
        out, off = [], 0
        while True:
            p = {"select": select, "limit": str(PAGE), "offset": str(off)}
            p.update(filters or {})
            if order:
                p["order"] = order
            rows = self._do("GET", f"{SUPABASE_URL}/rest/v1/{table}", headers=self._h(), params=p).json() or []
            out += rows
            self.rows_read += len(rows)
            if len(rows) < PAGE or len(out) >= cap:
                return out
            off += PAGE

    def upsert(self, table: str, rows: List[dict], on_conflict: str, ignore_dups: bool = False):
        if self.dry:
            self.rows_written += len(rows)           # counted as "would write"
            return
        for i in range(0, len(rows), 200):
            part = rows[i:i + 200]
            pref = "resolution=ignore-duplicates" if ignore_dups else "resolution=merge-duplicates"
            self._do("POST", f"{SUPABASE_URL}/rest/v1/{table}", headers=self._h({"Prefer": pref + ",return=minimal"}),
                     params={"on_conflict": on_conflict}, data=json.dumps(part, default=str))
            self.rows_written += len(part)

    def patch(self, table: str, filters: dict, body: dict):
        if self.dry:
            self.rows_written += 1
            return
        self._do("PATCH", f"{SUPABASE_URL}/rest/v1/{table}", headers=self._h({"Prefer": "return=minimal"}), params=filters, data=json.dumps(body, default=str))
        self.rows_written += 1

    def rpc(self, fn: str, body: dict):
        return self._do("POST", f"{SUPABASE_URL}/rest/v1/rpc/{fn}", headers=self._h(), data=json.dumps(body)).json()


def chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def in_list(vals) -> str:
    return "in.(" + ",".join('"' + str(v).replace('"', "") + '"' if not str(v).lstrip("-").isdigit() else str(v) for v in vals) + ")"


def d(x) -> Optional[dt.date]:
    if not x:
        return None
    try:
        return dt.date.fromisoformat(str(x)[:10])
    except ValueError:
        return None


def ts(x) -> Optional[dt.datetime]:
    if not x:
        return None
    try:
        t = dt.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return t.astimezone(dt.timezone.utc).replace(tzinfo=None) if t.tzinfo else t
    except ValueError:
        return None


# ───────────────────────────────────────────────────────────── item identity resolver
class Resolver:
    def __init__(self, rows: List[dict], links: Optional[List[dict]] = None):
        self.links = collections.defaultdict(set)
        for x in links or []:
            self.links[C.norm_text(x["em_name"])].add(x["canonical"])
        self.em, self.smc_raw, self.smc_key = {}, {}, {}
        self.labels: Dict[str, str] = {}
        self.known = set()
        for r in rows:
            if r["side"] == "em":
                self.em.setdefault(C.norm_text(r["raw_text"]), r)
            else:
                self.smc_raw.setdefault(r["raw_text"], r)
                if r.get("canonical"):
                    self.smc_key.setdefault(r["norm_key"], r["canonical"])
                    self.known.add(r["canonical"])
                    self.labels.setdefault(r["canonical"], r.get("label") or r["raw_text"])
        self.new_smc: Dict[str, dict] = {}

    def smc_canon(self, raw: str) -> str:
        r = self.smc_raw.get(raw)
        if r and r.get("canonical"):
            return r["canonical"]
        k = C.item_key(raw)
        c = self.smc_key.get(k, k)
        if raw not in self.new_smc and raw not in self.smc_raw:
            self.new_smc[raw] = {"side": "smc", "raw_text": raw, "norm_key": k, "canonical": c, "label": raw, "status": "auto", "source": "engine:new_name", "n_seen": 0}
        return c

    def em_resolve(self, raw: str, patient_canons: set):
        r = self.em.get(C.norm_text(raw))
        if r:
            if r["status"] == "ignored":
                return "ignored", None
            if r["status"] in ("mapped", "auto") and r.get("canonical"):
                return "mapped", r["canonical"]
        if self.links.get(C.norm_text(raw)):
            return "mapped", sorted(self.links[C.norm_text(raw)])[0]
        k = C.item_key(raw)
        c = self.smc_key.get(k)
        if c:
            return "auto", c
        if k and (k in self.known or k in patient_canons):
            return "auto", k
        return "unresolved", None


# ───────────────────────────────────────────────────────────── pure computation (tested offline)
def compute_findings(orders: List[dict], done_orders: Dict[int, List[dict]], ledger_rows: Dict[str, List[dict]], resolver: Resolver,
                     ledger_asof: Optional[dt.datetime], now: dt.datetime, receipt_info: Optional[dict] = None,
                     tol: int = C.TOL_DAYS_DEFAULT) -> List[dict]:
    """orders: [{id, patient_id, decree_number, dispensing_date, created_at, created_by, patients:{name,national_id}, items:[..]}]
       done_orders: patient_id -> completed orders (same shape).  ledger_rows: national_id -> ledger rows (all pieces)."""
    receipt_info = receipt_info or {}
    # piece quantities need the whole line -> group per patient
    pieces_by_nid: Dict[str, List[C.Piece]] = {}
    for nid, rows in ledger_rows.items():
        by_line = collections.defaultdict(list)
        for r in rows:
            by_line[r["line_key"]].append(r)
        pcs = []
        for lk, lrows in by_line.items():
            qs = C.derive_piece_quantities(lrows)
            for r, q in zip(sorted(lrows, key=lambda x: int(x.get("piece_no") or 0)), qs):
                if r.get("_hint"):
                    continue
                sd = d(r["service_date"])
                if not sd:
                    continue
                pcs.append(C.Piece(lk, int(r.get("piece_no") or 0), str(r.get("receipt_id") or ""), str(r.get("decree_number") or ""),
                                   str(r.get("item_name") or ""), resolver.smc_canon(str(r.get("item_name") or "")), sd, d(r.get("main_date")),
                                   float(r.get("value") or 0), q, str(r.get("kind") or ""), str(r.get("source_site") or "")))
        pieces_by_nid[nid] = pcs

    def mk_items(o: dict, patient_canons: set, done: bool) -> List[C.Item]:
        out = []
        od = d(o.get("dispensing_date")) or (ts(o.get("created_at")) or now).date()
        for it in o.get("items") or []:
            raw = str(it.get("service_item_name") or "").strip()
            conf, canon = resolver.em_resolve(raw, patient_canons)
            q = float(it.get("quantity") or 0)
            v = float(it.get("total_value") or 0) or (q * float(it.get("unit_price") or 0))
            x = C.Item(int(o["id"]), int(it.get("id") or 0), raw, q, v, d(it.get("dispensing_date")) or od, canon, conf)
            x.done = done
            if conf == "mapped":
                x.canons = tuple(sorted(resolver.links.get(C.norm_text(raw), ())))
            out.append(x)
        return out

    results = []
    by_patient = collections.defaultdict(list)
    for o in orders:
        by_patient[o["patient_id"]].append(o)
    for pid, ords in by_patient.items():
        pat = (ords[0].get("patients") or {})
        nid = (pat.get("national_id") or "").strip()
        nid = nid if nid and nid != "0" else ""
        pcs = pieces_by_nid.get(nid, [])
        canons = {p.canon for p in pcs}
        pend_items: List[C.Item] = []
        per_order: Dict[int, List[C.Item]] = {}
        for o in ords:
            its = mk_items(o, canons, False)
            per_order[int(o["id"])] = its
            pend_items += its
        done_items: List[C.Item] = []
        for o in done_orders.get(pid, []):
            done_items += mk_items(o, canons, True)
        if nid:
            C.evaluate_patient(pend_items, done_items, pcs, tol=tol)
        for o in ords:
            oid = int(o["id"])
            its = per_order[oid]
            created = ts(o.get("created_at"))
            if not its:
                summ = {"status": "CANNOT_EVALUATE", "score": 0.0, "reasons": ["no_items"]}
            else:
                summ = C.summarize_order(its, has_nid=bool(nid), created_at=created, ledger_asof=ledger_asof, now=now, order_decree=str(o.get("decree_number") or ""))
            for it in its:
                for u in it.used:
                    ri = receipt_info.get(str(u["receipt_id"]))
                    if ri:
                        u["receipt_status"], u["claim_no"], u["card"] = ri.get("status"), ri.get("claim_no"), ri.get("card")
            types = sorted({str(i.get("service_type_name") or i.get("service_type_id") or "").strip() for i in (o.get("items") or []) if (i.get("service_type_name") or i.get("service_type_id"))})
            dates = [i.date for i in its if i.date]
            results.append({
                "order_id": oid, "patient_id": pid, "national_id": nid or None, "patient_name": pat.get("name"),
                "decree_number": o.get("decree_number"), "created_by": o.get("created_by"), "order_created_at": o.get("created_at"),
                "dispensing_date": (min(dates) if dates else d(o.get("dispensing_date"))), "dispensing_max": (max(dates) if dates else None),
                "total_value": round(sum(i.value or 0 for i in its), 2), "items_count": len(its), "service_type_names": types,
                "item_summary": " ، ".join(f"{i.name} ×{i.qty:g}" for i in its)[:600],
                "status": summ["status"], "score": summ["score"], "reasons": summ["reasons"],
                "unmapped_items": sum(1 for i in its if i.status == "UNMAPPED"), "other_decree": "other_decree" in summ["reasons"],
                "items": [C.item_json(i) for i in its], "evidence_sig": C.evidence_sig(summ["status"], its) if its else "empty",
            })
    return results


def finding_fingerprint(f: dict) -> str:
    num = lambda x: f"{float(x or 0):.2f}"
    return "|".join([str(f.get("evidence_sig")), str(f.get("status")), num(f.get("total_value")), str(int(f.get("items_count") or 0)),
                     str(f.get("dispensing_date") or "")[:10], str(f.get("created_by_name") or ""), str(int(f.get("unmapped_items") or 0)),
                     str(f.get("patient_name") or ""), str(f.get("item_summary") or ""), num(f.get("score"))])


# ───────────────────────────────────────────────────────────── IO
def usable_run(r: dict) -> bool:
    err = str(r.get("error") or "")
    return r.get("status") == "ok" or (r.get("status") == "partial" and "did not finish" not in err and "RUN STOPPED" not in err)


def ledger_freshness(rest: Rest) -> dict:
    # a "partial" run whose sessions all finished (only a few unreadable receipts) IS a fresh sync; one that lost sessions is not
    seen: Dict[str, str] = {}
    lagging = False
    for site in ("new", "old"):
        rows = rest.get_all("audit_sf_ingest_log", "site,status,error,run_at", {"site": f"eq.{site}"}, order="run_at.desc", cap=20)[:20]
        good = next((r for r in rows if usable_run(r)), None)
        if good:
            seen[site] = good["run_at"]
        elif rows:
            lagging = True                                             # this site is synced, but not successfully lately
    asof = None if lagging else min((ts(v) for v in seen.values()), default=None)
    return {"sites": seen, "asof": asof}


def load_orders(rest: Rest, scope: dict) -> List[dict]:
    sel = "id,patient_id,decree_number,dispensing_date,created_at,created_by,status,patients(name,national_id),items:pending_decree_items(*)"
    if scope.get("order_ids"):
        out = []
        for part in chunks(scope["order_ids"], 150):
            out += rest.get_all("pending_decree_orders", sel, {"id": in_list(part), "status": "neq.completed"}, order="id.asc")
        return out
    if scope.get("national_id"):
        ids = [p["id"] for p in rest.get_all("patients", "id", {"national_id": f"eq.{scope['national_id']}"})]
        return rest.get_all("pending_decree_orders", sel, {"patient_id": in_list(ids), "status": "neq.completed"}, order="id.asc") if ids else []
    return rest.get_all("pending_decree_orders", sel, {"status": "neq.completed"}, order="id.asc")


def load_done(rest: Rest, patient_ids: List[int], since: dt.date) -> Dict[int, List[dict]]:
    sel = "id,patient_id,decree_number,dispensing_date,created_at,completed_at,items:pending_decree_items(*)"
    out: Dict[int, List[dict]] = collections.defaultdict(list)
    for part in chunks(patient_ids, 60):
        for o in rest.get_all("pending_decree_orders", sel, {"patient_id": in_list(part), "status": "eq.completed",
                                                            "dispensing_date": f"gte.{since.isoformat()}"}, order="completed_at.asc"):
            out[o["patient_id"]].append(o)
    return out


LEDGER_COLS = "line_key,piece_no,receipt_id,decree_number,patient_id,item_name,cat,kind,service_date,main_date,value,line_value,quantity,source_site"


def load_ledger(rest: Rest, nid_from: Dict[str, dt.date]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = collections.defaultdict(list)
    total = 0
    # patients grouped by identical lower bound keep one filter per request
    by_from = collections.defaultdict(list)
    for nid, dd in nid_from.items():
        by_from[dd.replace(day=1)].append(nid)                         # coarse bound: month start (fewer distinct queries)
    for lower, nids in by_from.items():
        for part in chunks(nids, PATIENT_CHUNK):
            rows = rest.get_all("audit_sf_service_lines", LEDGER_COLS,
                                {"patient_id": in_list(part), "removed_at": "is.null", "service_date": f"gte.{lower.isoformat()}"},
                                order="patient_id.asc,service_date.asc,line_key.asc,piece_no.asc")
            total += len(rows)
            if total > MAX_LEDGER_ROWS:
                raise RuntimeError(f"safety stop: more than {MAX_LEDGER_ROWS} ledger rows requested")
            for r in rows:
                out[r["patient_id"]].append(r)
    # pieces whose line starts BEFORE the lower bound lost piece 0 (it carries the line quantity) -> fetch just those
    have0 = {(r["line_key"]) for rows in out.values() for r in rows if int(r.get("piece_no") or 0) == 0}
    missing = {r["line_key"]: nid for nid, rows in out.items() for r in rows if r["line_key"] not in have0}
    for part in chunks(list(missing), 100):
        for r in rest.get_all("audit_sf_service_lines", LEDGER_COLS, {"line_key": in_list(part), "piece_no": "eq.0"}):
            r["_hint"] = True
            out[missing[r["line_key"]]].append(r)
    return out


def load_receipts(rest: Rest, ids: List[str]) -> dict:
    info = {}
    for part in chunks(sorted(set(ids)), 100):
        for r in rest.get_all("audit_sf_receipts", "receipt_id,status,card,claim_no", {"receipt_id": in_list(part)}):
            info[str(r["receipt_id"])] = r
    return info


def user_names(rest: Rest, ids: List[str]) -> Dict[str, str]:
    out = {}
    for part in chunks(sorted({i for i in ids if i}), 100):
        for r in rest.get_all("profiles", "id,full_name", {"id": in_list(part)}):
            out[r["id"]] = r.get("full_name") or ""
    return out


def run(args) -> int:
    if not SUPABASE_URL or not KEY:
        print("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set", file=sys.stderr)
        return 2
    rest = Rest(dry=args.dry_run)
    scope = json.loads(os.environ.get("PBM_SCOPE") or "{}")
    claim = None
    if not args.dry_run:
        claim = rest.rpc("pbm_run_claim", {"p_run_id": args.run_id, "p_trigger": args.trigger, "p_force": bool(args.force)})
        if not claim:
            print("another run is active or a fresh one exists - skipped")
            return 0
        scope = scope or (claim.get("scope") or {})
    run_id = claim["id"] if claim else None
    t0 = time.time()
    try:
        now = dt.datetime.utcnow()
        fresh = ledger_freshness(rest)
        orders = load_orders(rest, scope)
        print(f"ledger as of {fresh['asof']} ; pending orders in scope: {len(orders)}")
        names = user_names(rest, [o.get("created_by") for o in orders])
        resolver = Resolver(rest.get_all("pbm_item_map", "side,raw_text,norm_key,canonical,label,status,id"),
                            rest.get_all("pbm_item_links", "em_name,canonical", order="em_name.asc,canonical.asc"))
        pids = sorted({o["patient_id"] for o in orders})
        nid_from: Dict[str, dt.date] = {}
        min_by_pid: Dict[int, dt.date] = {}
        for o in orders:
            nid = ((o.get("patients") or {}).get("national_id") or "").strip()
            od = d(o.get("dispensing_date")) or (ts(o.get("created_at")) or now).date()
            dates = [d(i.get("dispensing_date")) or od for i in (o.get("items") or [])] or [od]
            lo = min(dates) - dt.timedelta(days=C.TOL_DAYS_DEFAULT + 1)
            min_by_pid[o["patient_id"]] = min(min_by_pid.get(o["patient_id"], lo), lo)
            if nid and nid != "0":
                nid_from[nid] = min(nid_from.get(nid, lo), lo)
        done = load_done(rest, pids, (min(min_by_pid.values()) - dt.timedelta(days=10)) if min_by_pid else now.date()) if pids else {}
        ledger = load_ledger(rest, nid_from) if nid_from else {}
        receipts = load_receipts(rest, [r["receipt_id"] for rows in ledger.values() for r in rows if r.get("receipt_id")][:20000])
        findings = compute_findings(orders, done, ledger, resolver, fresh["asof"], now, receipts)
        for f in findings:
            f["created_by_name"] = names.get(f["created_by"], "")
            f["run_id"] = run_id

        # ── write only what changed
        existing = {}
        for part in chunks([f["order_id"] for f in findings], 150) if scope else [None]:
            flt = {"order_id": in_list(part)} if part else {}
            for r in rest.get_all("pbm_findings", "order_id,evidence_sig,status,total_value,items_count,dispensing_date,created_by_name,unmapped_items,patient_name,item_summary,score,is_open,user_state,user_state_sig", flt):
                existing[r["order_id"]] = r
        changed, resurfaced = [], []
        for f in findings:
            e = existing.get(f["order_id"])
            row = dict(f)
            row["dispensing_date"] = f["dispensing_date"].isoformat() if f["dispensing_date"] else None
            row["dispensing_max"] = f["dispensing_max"].isoformat() if f.get("dispensing_max") else None
            row["evaluated_at"] = now.isoformat() + "Z"
            row["is_open"] = True
            row["closed_reason"] = None
            if e and e["user_state"] in ("confirmed_billed", "sent_submitted"):
                continue                                                 # applied by the module: nothing to re-evaluate
            if e:
                same = finding_fingerprint({**f, "dispensing_date": row["dispensing_date"]}) == finding_fingerprint(e) and e["is_open"]
                if e["user_state"] == "rejected" and f["evidence_sig"] != e.get("user_state_sig") and f["status"] in ("ALL_SOLID", "ALL_MATCHED", "PARTLY_BILLED"):
                    resurfaced.append(f["order_id"])
                if same:
                    continue
            changed.append(row)
        rest.upsert("pbm_findings", changed, "order_id")
        for oid in resurfaced:
            rest.patch("pbm_findings", {"order_id": f"eq.{oid}"}, {"user_state": None, "user_state_sig": None, "resurfaced": True})

        closed = 0
        if not scope:                                                    # full run: findings of orders that are no longer pending
            live = {f["order_id"] for f in findings}
            for r in rest.get_all("pbm_findings", "order_id", {"is_open": "eq.true", "user_state": "is.null"}):
                if r["order_id"] not in live:
                    rest.patch("pbm_findings", {"order_id": f"eq.{r['order_id']}"}, {"is_open": False, "closed_reason": "completed_elsewhere"})
                    closed += 1

        # ── item mapping queue
        unresolved = collections.defaultdict(lambda: {"orders": set(), "item_id": None})
        for f in findings:
            for it in f["items"]:
                if it["status"] == "UNMAPPED":
                    u = unresolved[it["name"]]
                    u["orders"].add(f["order_id"])
                    u["item_id"] = it["item_id"]
        q_rows = []
        for raw, u in unresolved.items():
            k = C.item_key(raw)
            q_rows.append({"side": "em", "raw_text": raw, "norm_key": k, "status": "pending", "source": "engine:unresolved",
                           "affected_orders": len(u["orders"]), "suggestions": C.suggest(k, resolver.labels), "last_seen": now.isoformat() + "Z"})
        if q_rows:
            rest.upsert("pbm_item_map", q_rows, "side,raw_text", ignore_dups=True)
            for r in q_rows:                                             # refresh counters of rows that already existed and are still pending
                rest.patch("pbm_item_map", {"side": "eq.em", "raw_text": f"eq.{r['raw_text']}", "status": "eq.pending"},
                           {"affected_orders": r["affected_orders"], "suggestions": r["suggestions"], "last_seen": r["last_seen"]})
        if resolver.new_smc:
            rest.upsert("pbm_item_map", list(resolver.new_smc.values()), "side,raw_text", ignore_dups=True)

        by_status = collections.Counter(f["status"] for f in findings)
        stats = {"orders": len(orders), "patients": len(pids), "ledger_rows": sum(len(v) for v in ledger.values()),
                 "written": len(changed), "unchanged": len(findings) - len(changed), "closed": closed, "resurfaced": len(resurfaced),
                 "by_status": dict(by_status), "unmapped_names": len(unresolved), "new_smc_names": len(resolver.new_smc),
                 "http_requests": rest.reqs, "rows_read": rest.rows_read, "rows_written": rest.rows_written, "seconds": round(time.time() - t0, 1)}
        print(json.dumps(stats, ensure_ascii=False, indent=1))
        if args.report:
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump({"stats": stats, "findings": [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in f.items() if k != "items"} for f in findings]}, fh, ensure_ascii=False, default=str)
        if run_id:
            rest.patch("pbm_runs", {"id": f"eq.{run_id}"}, {"status": "done", "finished_at": dt.datetime.utcnow().isoformat() + "Z", "stats": stats,
                                                          "ledger_asof": {"sites": fresh["sites"], "asof": fresh["asof"].isoformat() if fresh["asof"] else None},
                                                          "github_run_url": os.environ.get("GITHUB_RUN_URL") or None})
        return 0
    except Exception as e:                                               # noqa: BLE001
        print("FAILED:", e, file=sys.stderr)
        if run_id:
            try:
                rest.patch("pbm_runs", {"id": f"eq.{run_id}"}, {"status": "error", "finished_at": dt.datetime.utcnow().isoformat() + "Z", "error": str(e)[:900]})
            except Exception:                                            # noqa: BLE001
                pass
        return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", type=int)
    ap.add_argument("--trigger", default="schedule")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="read + compute + print; write nothing (also skips the run claim)")
    ap.add_argument("--report")
    sys.exit(run(ap.parse_args()))
