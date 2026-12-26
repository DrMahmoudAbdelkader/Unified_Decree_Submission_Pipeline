"""
SMC_Dedupe_Labs.py
==================
Fixes REFUSED SMC bills that were refused because the same lab test was billed twice for the
same dispensing date.  It automates exactly what you do by hand (recorded in your HAR):

  A) SAME LINE, REPEATED DATES   (e.g. Creatinine, qty 9, notes "19/6 - 3/8 - 3/8 - 24/8 - 24/8 ...")
        -> opens the line's Edit dialog and re-posts it with ONLY three fields changed:
              NOTES              the unique dates only (same separator / date style as before)
              DRUGUNITS          = number of unique dates
              DECTREATPROCHOSCOST = unique dates x unit price
           name, hidden fields, dispensing date, SSN ... are re-posted exactly as the site gave them.

  B) SAME TEST ENTERED TWICE AS TWO LINES ON THE SAME DATE   (typically HIV)
        -> keeps the OLDEST line (lowest id) and cancels the other one through the site's
           cancel page with the reason  «خطأ أثناء التسجيل»  (option 1 = "miss entry").

It does NOT resubmit the bill (same as SMC_Reprice.py - submission is a separate step).

SAFE BY DESIGN - a line is only touched when every check passes, otherwise it is left alone and
written to the report as REVIEW_NEEDED with the reason:
  * the refused bill is found automatically from the decree (status R*, has an edit link);
    several refused bills -> chosen by Bill_Value / reviewer note, otherwise NOT touched
  * the patient national ID of the bill must equal the Excel National_ID
  * edit dialog must belong to the expected line / decree / patient / item
  * line quantity must equal the number of dates in NOTES, and cost must equal qty x unit price
  * notes must contain nothing but dates and separators; no mixed date styles
  * cross-line duplicates need the same name, the same unit cost and (for qty>1) dates that
    are fully covered by another line; partial overlaps are never auto-resolved
  * after every edit/cancel the line is re-read; at the end the whole bill is reloaded and every
    other line must be unchanged and the bill total must have moved by exactly the expected amount
  * re-running is always safe: a clean bill simply reports NOTHING_TO_FIX
    (your rows 202536971628 and 202536757818 that you already fixed in the HAR will show that)

HOW TO RUN  (SMC_Reprice.py must sit in the same folder - its login / http / parsers are reused)
----------------------------------------------------------------------------------------------
  python SMC_Dedupe_Labs.py --dry-run                # look only: prints and reports what WOULD be done
  python SMC_Dedupe_Labs.py --limit 3                # real run on the first 3 decrees (smoke test)
  python SMC_Dedupe_Labs.py                          # everything (one session)
  python SMC_Dedupe_Labs.py --decree 202537490230    # one decree only
  python SMC_Dedupe_Labs.py --redo                   # also re-process decrees already finished earlier
The login account is hard-coded in the CONFIG block below (ACCOUNT_USERNAME / ACCOUNT_PASSWORD) - edit it there.
Optional environment variables SMC_USER / SMC_PASS override it.

OUTPUT  (D:\\SMC\\Dedupe_<dd-mm-YYYY>\\)
   Dedupe_Report_<date>_<time>.xlsx    Summary / Decrees (one row per decree) / Actions / Review
   journal (crash-proof, resume):      D:\\SMC\\Dedupe_Shared\\journal.jsonl   (dry runs use their own journal)
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd
from bs4 import BeautifulSoup

try:
    import SMC_Reprice as R          # shared core: login, http(), parsers, workbook writer
except ImportError:
    sys.exit("SMC_Reprice.py must be in the same folder as SMC_Dedupe_Labs.py")

# ─────────────────────────────  CONFIG  ─────────────────────────────
EXCEL = r"D:\SMC\Duplicate_Labs_To_Fix.xlsx"     # --excel overrides
BASE_DIR = R.BASE_DIR

# ── Account (example credentials - EDIT THESE) ───────────────────────────────
ACCOUNT_USERNAME = os.environ.get("SMC_USER", "")
ACCOUNT_PASSWORD = os.environ.get("SMC_PASS", "")

CANCEL_REASON_TEXT = "خطأ أثناء التسجيل"      # option 1 on the cancel page ("miss entry")
CANCEL_REASON_VALUE = "1"                      # value seen in the HAR; the script also checks the option TEXT
STOP_AFTER_FAILED_DECREES = 3                  # this many FAILED decrees in a row -> stop (site changed / session problem)
# ─────────────────────────────────────────────────────────────────────

# decree results
D_FIXED, D_NOTHING = "FIXED", "NOTHING_TO_FIX"
D_PARTIAL = "PARTIALLY_FIXED_REVIEW_REST"
D_REVIEW = "REVIEW_NEEDED"
D_DRY = "DRY_RUN_WOULD_FIX"
D_NO_BILL, D_MULTI, D_WRONG = "NO_REFUSED_BILL", "MULTIPLE_REFUSED_BILLS", "WRONG_PATIENT"
D_FAILED, D_ERROR = "FAILED", "ERROR"
DONE_RESULTS = {D_FIXED, D_NOTHING}

R._STATUS_FILL.update({D_FIXED: "C6EFCE", D_NOTHING: "DDEBF7", D_DRY: "E2EFDA", D_PARTIAL: "FFEB9C",
                       D_REVIEW: "FFEB9C", D_NO_BILL: "FFC7CE", D_MULTI: "FFEB9C", D_WRONG: "FFC7CE",
                       D_FAILED: "FFC7CE", D_ERROR: "FFC7CE", "EDIT_OK": "C6EFCE", "CANCEL_OK": "C6EFCE",
                       "REVIEW_NEEDED": "FFEB9C", "FAILED": "FFC7CE", "DRY_RUN": "E2EFDA"})

DRY = False
JOURNAL = ""
REPORT_DIR = ""
_ACTION_ROWS: List[Dict] = []
_DECREE_ROWS: List[Dict] = []


def log(msg):
    R.log(msg)


def now_ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def login() -> bool:
    """Sign in to SMC with ACCOUNT_USERNAME / ACCOUNT_PASSWORD from this file.
    Uses the shared HTTP session (R.SESSION) so every R.http() call afterwards is authenticated."""
    log("Logging in to SMC…")
    login_url = R.BASE_URL + "/smc/Home/Index"
    try:
        r_get = R.SESSION.get(login_url, headers={"X-Requested-With": None}, timeout=30)
    except Exception as e:
        log(f"ERROR reaching login page: {e}")
        return False
    if r_get.status_code != 200:
        log(f"ERROR: login page HTTP {r_get.status_code}")
        return False

    token = R.extract_token(r_get.text)
    login_data = {"username": ACCOUNT_USERNAME, "password": ACCOUNT_PASSWORD}
    if token:
        login_data["__RequestVerificationToken"] = token
        log(f"Token found: {token[:30]}…")
    else:
        log("Warning: no __RequestVerificationToken — continuing without it.")

    try:
        r_post = R.SESSION.post(
            R.BASE_URL + "/smc",
            data=login_data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": R.BASE_URL + "/smc",
                "X-Requested-With": None,
            },
            allow_redirects=True,
            timeout=30,
        )
    except Exception as e:
        log(f"ERROR posting credentials: {e}")
        return False

    resp_lower = r_post.text.lower()
    if "logout" in resp_lower or "dashboard" in resp_lower or "مرحباً" in r_post.text:
        log("Login successful ✓")
        return True
    log("ERROR: login failed — check ACCOUNT_USERNAME / ACCOUNT_PASSWORD in this file.")
    return False


# ═════════════════════════════════════════════════════════════════════════════
# 1. NOTES / DATE PARSING   (pure functions - no network)
# ═════════════════════════════════════════════════════════════════════════════

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_TOKEN_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|\d{1,2}/\d{1,2}|\d{1,2}\.\d{1,2}")
_GAP_OK = re.compile(r"^[\s,;\-–—/\\|،و]*$")


class NotesError(Exception):
    pass


def parse_notes(notes: str) -> Dict:
    """-> {'tokens': [original strings], 'keys': [comparable keys], 'gap': most common separator}.
    Raises NotesError when the text is not purely dates + separators (then nothing is touched)."""
    text = (notes or "").translate(_DIGITS).replace("\r", " ").replace("\n", " ")
    if not text.strip():
        return {"tokens": [], "keys": [], "gap": ", "}
    toks = list(_TOKEN_RE.finditer(text))
    if not toks:
        raise NotesError("notes have no recognisable dates")
    gaps, prev_end, residue = [], None, ""
    for m in toks:
        residue += text[prev_end if prev_end is not None else 0:m.start()]
        if prev_end is not None:
            gaps.append(text[prev_end:m.start()])
        prev_end = m.end()
    residue += text[prev_end:]
    if not _GAP_OK.match(residue):
        raise NotesError(f"notes contain text other than dates: {residue.strip()[:40]!r}")
    keys, shapes = [], set()
    for m in toks:
        t = m.group(0)
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", t):
            y, mo, d = map(int, t.split("-"))
            keys.append(("ymd", y, mo, d)); shapes.add("ymd")
        elif re.fullmatch(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}", t):
            a, b, y = map(int, re.split(r"[/.\-]", t))
            keys.append(("dmy", a, b, y + 2000 if y < 100 else y)); shapes.add("dmy")
        else:
            a, b = map(int, re.split(r"[/.]", t))
            keys.append(("ab", a, b)); shapes.add("ab")
    if len(shapes) > 1:
        raise NotesError("notes mix different date styles")
    gap = Counter(gaps).most_common(1)[0][0] if gaps else ", "
    return {"tokens": [m.group(0) for m in toks], "keys": keys, "gap": gap if gap.strip() else ", "}


def unique_in_order(tokens: List[str], keys: List[tuple]) -> Tuple[List[str], List[tuple]]:
    seen, ut, uk = set(), [], []
    for t, k in zip(tokens, keys):
        if k not in seen:
            seen.add(k); ut.append(t); uk.append(k)
    return ut, uk


def keys_to_md(keys: List[tuple], exec_iso: str) -> Tuple[Optional[set], bool]:
    """Comparable {(month, day)} for a line's dates.  Short 'a/b' dates are read day/month unless the
    line's own dispensing date proves month/day.  -> (set, order_was_assumed)"""
    try:
        _, em, ed = map(int, exec_iso.split("-"))
    except Exception:
        return None, True
    out, assumed = set(), False
    shape = keys[0][0] if keys else None
    if shape == "ymd":
        return {(k[2], k[3]) for k in keys}, False
    if shape == "dmy":
        return {(k[2], k[1]) for k in keys}, False
    if shape == "ab":
        dm = any(k[1] == ed and k[2] == em for k in keys)
        md = any(k[1] == em and k[2] == ed for k in keys)
        if md and not dm:
            return {(k[1], k[2]) for k in keys}, False
        assumed = not (dm and not md)
        return {(k[2], k[1]) for k in keys}, assumed
    return out, assumed


# ═════════════════════════════════════════════════════════════════════════════
# 2. PLANNING   (pure: lines in -> actions out)
# ═════════════════════════════════════════════════════════════════════════════

class Line:
    def __init__(self, row):
        self.pid, self.name, self.key = row.pid, row.name, row.name_key
        self.qty, self.cost, self.date = row.qty, row.cost, row.date
        self.fd: Optional[Dict] = None           # edit-form fields
        self.fields: Optional[List[Tuple[str, str]]] = None
        self.parsed: Optional[Dict] = None       # parse_notes result
        self.parse_err = ""
        self.uniq_tokens: List[str] = []
        self.uniq_keys: List[tuple] = []
        self.unit = None

    @property
    def unit_cost(self):
        return self.cost / self.qty if self.qty else None


def plan_bill(lines: List[Line]) -> Tuple[List[Dict], List[Dict], List[Dict]]:
    """-> (edits, cancels, reviews/infos).  Each is a dict with 'pid' and details."""
    edits: Dict[str, Dict] = {}
    cancels: Dict[str, Dict] = {}
    notes: List[Dict] = []

    # A) repeated dates inside one line
    for L in lines:
        if not L.qty or L.qty < 2 or L.fd is None:
            continue
        if L.parse_err:
            notes.append(dict(pid=L.pid, level="REVIEW", msg=f"{L.name}: {L.parse_err}"))
            continue
        p = L.parsed
        if not p["tokens"]:
            notes.append(dict(pid=L.pid, level="INFO", msg=f"{L.name}: qty {L.qty} but NOTES empty - dates cannot be checked"))
            continue
        if len(L.uniq_tokens) == len(p["tokens"]):
            continue                                              # no repeated dates - nothing to do
        n_before, n_after = len(p["tokens"]), len(L.uniq_tokens)
        removed = n_before - n_after                              # how many repeated dates will be dropped
        # The quantity counts every date in NOTES.  The dispensing date is normally one of them, but when it is
        # NOT listed in NOTES it is counted on top (qty = dates + 1).  Either way: new qty = old qty - repeats.
        em = None
        try:
            _, em_m, em_d = map(int, L.date.split("-"))
            em = (em_m, em_d)
        except Exception:
            pass
        in_notes = None
        if em is not None:
            md, assumed = keys_to_md(L.parsed["keys"], L.date)
            in_notes = (em in md) if md is not None else None
        if L.qty == n_before + 1 and in_notes is True:
            notes.append(dict(pid=L.pid, level="REVIEW",
                              msg=f"{L.name}: qty {L.qty} = {n_before} dates in NOTES + 1 but the dispensing date {L.date} "
                                  f"is already listed in NOTES (counted twice?) - not auto-fixed"))
            continue
        if L.qty not in (n_before, n_before + 1):
            notes.append(dict(pid=L.pid, level="REVIEW",
                              msg=f"{L.name}: qty {L.qty} is neither {n_before} (dates in NOTES) nor {n_before + 1} "
                                  f"(+ dispensing date) - not auto-fixed"))
            continue
        if L.unit is None or abs(L.cost - L.qty * L.unit) > 0.005:
            notes.append(dict(pid=L.pid, level="REVIEW",
                              msg=f"{L.name}: cost {L.cost} != qty {L.qty} x unit price {L.unit} - not auto-fixed"))
            continue
        new_qty = int(round(L.qty - removed))
        if new_qty < 1:
            notes.append(dict(pid=L.pid, level="REVIEW", msg=f"{L.name}: resulting qty {new_qty} < 1 - not auto-fixed"))
            continue
        edits[L.pid] = dict(pid=L.pid, name=L.name, old_qty=L.qty, new_qty=new_qty, old_cost=L.cost,
                            new_cost=round(new_qty * L.unit, 2),
                            old_notes=" ".join((L.fd.get("NOTES") or "").split()),
                            new_notes=p["gap"].join(L.uniq_tokens))

    # B) same test on two lines with the same date(s)
    groups = defaultdict(list)
    for L in lines:
        if L.qty:
            groups[L.key].append(L)
    for key, grp in groups.items():
        if len(grp) < 2:
            continue
        grp = sorted(grp, key=lambda x: int(x.pid))
        kept: List[Tuple[Line, set]] = []
        for L in grp:
            if L.qty == 1:
                try:
                    c = {(int(L.date[5:7]), int(L.date[8:10]))}
                except Exception:
                    c = None
            else:
                c = None
                if L.fd is not None and L.parsed and L.parsed["tokens"] and not L.parse_err:
                    c, assumed = keys_to_md(L.uniq_keys, L.date)
                    if assumed:
                        c = None
            if c is None:
                notes.append(dict(pid=L.pid, level="REVIEW",
                                  msg=f"{L.name}: appears on {len(grp)} lines but this line's dates cannot be read reliably - "
                                      f"duplicates across lines not checked"))
                continue
            dup_of = next((K for K, kc in kept if c <= kc), None)
            overlap = next((K for K, kc in kept if (c & kc) and not c <= kc), None)
            if dup_of is not None:
                if abs((L.unit_cost or 0) - (dup_of.unit_cost or 0)) > 0.005:
                    notes.append(dict(pid=L.pid, level="REVIEW",
                                      msg=f"{L.name}: same dates as line {dup_of.pid} but different unit cost "
                                          f"({L.unit_cost} vs {dup_of.unit_cost}) - not auto-cancelled"))
                    kept.append((L, c))
                    continue
                cancels[L.pid] = dict(pid=L.pid, name=L.name, qty=L.qty, cost=L.cost, date=L.date, dup_of=dup_of.pid)
                edits.pop(L.pid, None)
            elif overlap is not None:
                notes.append(dict(pid=L.pid, level="REVIEW",
                                  msg=f"{L.name}: dates partly overlap line {overlap.pid} (not fully covered) - not auto-fixed"))
                kept.append((L, c))
            else:
                kept.append((L, c))
    return list(edits.values()), list(cancels.values()), notes


# ═════════════════════════════════════════════════════════════════════════════
# 3. SITE ACCESS
# ═════════════════════════════════════════════════════════════════════════════

class Expired(Exception):
    pass


def _check_login(r):
    """The site answers 200 with the login page when the session has expired -> relogin + retry the decree."""
    if "/Home/Index" in str(getattr(r, "url", "")) or 'name="password"' in r.text[:30000].lower():
        raise Expired()


def fetch_receipts(decree: str) -> List[Dict]:
    R.http("GET", f"{R.BASE_URL}/smc/HospDecreeReceipts/Create", params={"decreeId": decree},
           headers={"X-Requested-With": None, "Referer": R.BASE_URL + "/smc/Decrees"})
    r = R.http("POST", f"{R.BASE_URL}/smc//HospDecreeReceipts/GetHospitalDecreeReceipts", data={"decreeId": decree},
               headers={"Referer": f"{R.BASE_URL}/smc/HospDecreeReceipts/Create?decreeId={decree}"})
    if r.status_code != 200:
        raise RuntimeError(f"receipts list HTTP {r.status_code}")
    _check_login(r)
    return parse_receipts(r.text)


def parse_receipts(html: str) -> List[Dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for tr in soup.find_all("tr", class_="item"):
        rid = tr.find("input", {"class": "ID"})
        st = tr.find("input", {"class": "STATUSID"})
        tds = tr.find_all("td")
        if not rid or len(tds) < 7:
            continue
        out.append(dict(
            rid=rid.get("value", ""), code=(st.get("value", "") if st else ""),
            title=" ".join(tds[1].get_text().split()), status_text=" ".join(tds[3].get_text().split()),
            notes=" ".join(tds[4].get_text(" ").split()), value=R.parse_money(tds[6].get_text()),
            editable=bool(tr.find("a", href=re.compile(r"DecreeTreatmentProcedure/Create/")))))
    return out


def bill_page_ssn(decree: str, rid: str) -> str:
    """National ID printed on the bill page (hidden input CitizenSSN of the decree header)."""
    r = R.http("GET", R.bill_page_url(decree, rid), headers={"X-Requested-With": None,
               "Referer": f"{R.BASE_URL}/smc/HospDecreeReceipts/Create?decreeId={decree}"})
    _check_login(r)
    m = re.search(r'id="CitizenSSN"[^>]*value="(\d+)"', r.text) or re.search(r'value="(\d+)"[^>]*id="CitizenSSN"', r.text)
    return m.group(1) if m else ""


def get_edit_form(decree: str, rid: str, pid: str) -> Tuple[Optional[List[Tuple[str, str]]], str]:
    r = R.http("GET", f"{R.BASE_URL}/smc/DecreeTreatmentProcedure/Edit", params={"id": pid},
               headers={"Referer": R.bill_page_url(decree, rid), "Accept": "*/*"})
    if r.status_code != 200:
        return None, f"Edit dialog HTTP {r.status_code}"
    _check_login(r)
    fields = R.parse_edit_form(r.text)
    if not fields:
        return None, "Edit dialog had no form"
    return fields, ""


def fields_dict(fields):
    d = {}
    for k, v in fields:
        d.setdefault(k, v)
    return d


def check_form(fd: Dict, decree: str, pid: str, nid: str, name_key: str) -> str:
    """'' if the dialog is exactly the line we expect, else the reason it is not."""
    for k in ("__RequestVerificationToken", "DECTREATPROCID", "DECREEID", "DRUGUNITS", "DECTREATPROCHOSCOST", "UNITPRICE"):
        if k not in fd:
            return f"edit dialog missing field {k}"
    if fd["DECTREATPROCID"] != pid or fd["DECREEID"] != decree:
        return f"edit dialog is for another line/decree ({fd['DECTREATPROCID']}/{fd['DECREEID']})"
    if fd.get("CITIZENSSN") and fd["CITIZENSSN"].strip() != nid:
        return f"edit dialog patient {fd['CITIZENSSN']} != Excel {nid}"
    if fd.get("ENAME") and R.norm_name(fd["ENAME"]) != name_key:
        return f"edit dialog item {fd['ENAME'].strip()!r} differs from the bill list"
    return ""


def post_edit(decree, rid, fields, new_qty, new_cost, new_notes) -> Tuple[bool, str]:
    payload = []
    for k, v in fields:
        if k == "DRUGUNITS":
            v = str(new_qty)
        elif k == "DECTREATPROCHOSCOST":
            v = f"{new_cost:.2f}"
        elif k == "NOTES":
            v = new_notes
        payload.append((k, v))
    resp = R.http("POST", f"{R.BASE_URL}/smc/DecreeTreatmentProcedure/Edit", data=payload,
                  headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": R.bill_page_url(decree, rid),
                           "X-Requested-With": None}, allow_redirects=False)
    loc = resp.headers.get("Location", "")
    if resp.status_code in (301, 302, 303) and "DecreeTreatmentProcedure/Create" in loc:
        return True, "posted (302 back to bill page)"
    snippet = re.sub(r"\s+", " ", BeautifulSoup(resp.text, "html.parser").get_text(" "))[:160]
    return False, f"POST not accepted: HTTP {resp.status_code} {loc} {snippet}"


def parse_cancel_form(html: str):
    """-> (action_url, [(name, value)...], reason_value or None)"""
    soup = BeautifulSoup(html, "html.parser")
    form = next((f for f in soup.find_all("form") if "CancelDecreeTreatmentProcedure" in (f.get("action") or "")), None)
    if form is None:
        return None, [], None
    data, reason = [], None
    for el in form.find_all(["input", "select"]):
        name = el.get("name")
        if not name:
            continue
        if el.name == "select":
            if name == "DecTreatProcCancelReason":
                for opt in el.find_all("option"):
                    if CANCEL_REASON_TEXT in " ".join(opt.get_text().split()):
                        reason = opt.get("value")
            continue
        if (el.get("type") or "").lower() in ("submit", "button"):
            continue
        data.append((name, el.get("value", "")))
    return form.get("action"), data, reason


def post_cancel(decree, rid, pid) -> Tuple[bool, str]:
    page = R.bill_page_url(decree, rid)
    url = f"{R.BASE_URL}/smc/DecreeTreatmentProcedure/CancelDecreeTreatmentProcedure"
    r = R.http("GET", url, params={"decTreatProcId": pid, "receiptId": rid},
               headers={"X-Requested-With": None, "Referer": page})
    if r.status_code != 200:
        return False, f"cancel page HTTP {r.status_code}"
    _check_login(r)
    action, data, reason = parse_cancel_form(r.text)
    if not action:
        return False, "cancel page has no cancel form"
    d = dict(data)
    if d.get("DecTreatProcId") != pid or d.get("ReceiptId") != rid:
        return False, f"cancel page is for another line/bill ({d.get('DecTreatProcId')}/{d.get('ReceiptId')})"
    if reason != CANCEL_REASON_VALUE:
        return False, f"cancel reason «{CANCEL_REASON_TEXT}» not found with value {CANCEL_REASON_VALUE} (found {reason!r}) - not cancelled"
    data.append(("DecTreatProcCancelReason", reason))
    post_url = action if action.startswith("http") else R.BASE_URL + action
    resp = R.http("POST", post_url, data=data, allow_redirects=False,
                  headers={"Content-Type": "application/x-www-form-urlencoded", "X-Requested-With": None,
                           "Referer": r.url})
    loc = resp.headers.get("Location", "")
    if resp.status_code in (301, 302, 303) and "DecreeTreatmentProcedure/Create" in loc:
        return True, "cancelled (302 back to bill page)"
    return False, f"cancel POST not accepted: HTTP {resp.status_code} {loc}"


# ═════════════════════════════════════════════════════════════════════════════
# 4. ONE DECREE
# ═════════════════════════════════════════════════════════════════════════════

OTHER_ISSUE_WORDS = ["العلاج", "العلاح", "العقار", "تاريخ الاجراء", "تاريخ الإجراء", "الوفاة", "امضاء", "الامضاء",
                     "توقيع", "الإمضاء", "الالتزام", "الإلتزام", "منطوق", "ابحاث", "الشهر", "مدة القرار"]


def other_issues(reason: str) -> str:
    hits = [w for w in OTHER_ISSUE_WORDS if w in (reason or "")]
    return ("Reviewer also mentions: " + ", ".join(sorted(set(hits)))) if hits else ""


def journal(kind: str, row: Dict):
    row = {"kind": kind, **row}
    try:
        with open(JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"(journal write failed: {e})")


def act(decree, rid, kind, status, pid="", item="", before="", after="", detail="", **extra):
    row = {"Decree_Number": decree, "Bill_No": rid, "Line_Id": pid, "Item": item, "Action": kind, "Status": status,
           "Before": before, "After": after, "Detail": detail, "Timestamp": now_ts()}
    _ACTION_ROWS.append(row)
    journal("action", row)
    log(f"   [{status}] {kind} {item} {detail}".rstrip())


def process_decree(rec: Dict) -> Dict:
    decree, nid = rec["decree"], rec["nid"]
    out = {"Decree_Number": decree, "Patient": rec["patient"], "National_ID": nid, "Excel_Bill_Value": rec["bill_value"],
           "Reviewer_Reason": rec["reason"], "Other_Issues": other_issues(rec["reason"]), "Bill_No": "",
           "Bill_Value_Before": "", "Bill_Value_After": "", "Edits": 0, "Cancels": 0, "Reviews": 0,
           "Result": "", "Detail": "", "Timestamp": ""}

    # ── find the refused bill ────────────────────────────────────────────────
    receipts = fetch_receipts(decree)
    cands = [x for x in receipts if x["code"].upper().startswith("R") and x["editable"]]
    if not cands:
        out.update(Result=D_NO_BILL, Detail="no refused+editable bill; bills: " +
                   " | ".join(f"{x['rid']}:{x['code']}:{x['status_text']}" for x in receipts)[:300])
        return out
    if len(cands) > 1:
        by_val = [x for x in cands if x["value"] is not None and rec["bill_value"] is not None
                  and abs(x["value"] - rec["bill_value"]) < 0.01]
        want = R.norm_name(rec["reason"])
        by_note = [x for x in cands if want and want in R.norm_name(x["notes"])]
        pick = by_val if len(by_val) == 1 else (by_note if len(by_note) == 1 else [])
        if not pick:
            out.update(Result=D_MULTI, Detail="several refused bills " + ", ".join(x["rid"] for x in cands) +
                       " - could not tell which one the Excel row means")
            return out
        cands = pick
    bill = cands[0]
    rid = bill["rid"]
    out["Bill_No"] = rid
    if nid not in re.sub(r"\D", "", bill["title"]):
        # the list title does not always carry the national ID -> read it from the bill page itself
        site_nid = bill_page_ssn(decree, rid)
        if site_nid != nid:
            out.update(Result=D_WRONG, Detail=f"bill title '{bill['title']}' has no National_ID and the bill page shows "
                                              f"{site_nid or 'none'} (Excel {nid})")
            return out

    # ── read the bill + the edit dialogs of every multi-quantity line ────────
    rows = R.fetch_bill_page(decree, rid)
    total_before = round(sum(x.cost for x in rows if x.cost == x.cost), 2)
    out["Bill_Value_Before"] = total_before
    lines = [Line(x) for x in rows if x.qty]
    row_by_pid = {x.pid: x for x in rows}
    for L in lines:
        if L.qty > 1:
            fields, err = get_edit_form(decree, rid, L.pid)
            if not fields:
                L.parse_err = err
                continue
            L.fields, L.fd = fields, fields_dict(fields)
            bad = check_form(L.fd, decree, L.pid, nid, L.key)
            if bad:
                L.parse_err, L.fd = bad, None
                continue
            L.unit = R._to_float(L.fd.get("UNITPRICE"))
            try:
                L.parsed = parse_notes(L.fd.get("NOTES", ""))
                L.uniq_tokens, L.uniq_keys = unique_in_order(L.parsed["tokens"], L.parsed["keys"])
            except NotesError as e:
                L.parse_err = str(e)

    edits, cancels, notes = plan_bill(lines)
    for n in notes:
        act(decree, rid, n["level"], "REVIEW_NEEDED" if n["level"] == "REVIEW" else "INFO", n["pid"],
            row_by_pid[n["pid"]].name if n["pid"] in row_by_pid else "", detail=n["msg"])
    out["Reviews"] = sum(1 for n in notes if n["level"] == "REVIEW")

    if not edits and not cancels:
        out["Result"] = D_REVIEW if out["Reviews"] else D_NOTHING
        diag = "; ".join(f"{L.name.strip()} qty {L.qty}" + (f" / {len(L.parsed['tokens'])} dates in notes, {len(L.uniq_tokens)} unique"
                         if L.parsed else " / notes not read") for L in lines if L.qty > 1)
        out["Detail"] = ("nothing auto-fixable; see Review sheet" if out["Reviews"]
                         else "no repeated dates and no duplicated lines found (already corrected, or a different kind of duplicate)"
                              + (f" | multi-qty lines: {diag}" if diag else " | no multi-qty lines on the bill"))
        return out

    # ── execute ──────────────────────────────────────────────────────────────
    failed = False
    expected_delta = 0.0
    done_edits, done_cancels = [], []
    for e in edits:
        L = next(x for x in lines if x.pid == e["pid"])
        desc_b = f"qty {e['old_qty']} cost {e['old_cost']:.2f} notes: {e['old_notes']}"
        desc_a = f"qty {e['new_qty']} cost {e['new_cost']:.2f} notes: {e['new_notes']}"
        if DRY:
            act(decree, rid, "EDIT_LINE", "DRY_RUN", e["pid"], e["name"], desc_b, desc_a, "dry-run: nothing posted")
            expected_delta += e["new_cost"] - e["old_cost"]
            continue
        fields, err = get_edit_form(decree, rid, e["pid"])             # fresh copy right before posting
        fd = fields_dict(fields) if fields else {}
        bad = err or check_form(fd, decree, e["pid"], nid, L.key)
        if not bad and (fd.get("NOTES") != L.fd.get("NOTES") or R._to_float(fd.get("DRUGUNITS")) != e["old_qty"]):
            bad = "line changed on the site since it was analysed"
        if bad:
            act(decree, rid, "EDIT_LINE", "FAILED", e["pid"], e["name"], desc_b, "", bad); failed = True; continue
        ok, msg = post_edit(decree, rid, fields, e["new_qty"], e["new_cost"], e["new_notes"])
        if not ok:
            act(decree, rid, "EDIT_LINE", "FAILED", e["pid"], e["name"], desc_b, "", msg); failed = True; continue
        f2, err2 = get_edit_form(decree, rid, e["pid"])                # re-read and compare
        d2 = fields_dict(f2) if f2 else {}
        if (f2 and R._to_float(d2.get("DRUGUNITS")) == e["new_qty"]
                and abs((R._to_float(d2.get("DECTREATPROCHOSCOST")) or -1) - e["new_cost"]) < 0.005
                and " ".join(d2.get("NOTES", "").split()) == " ".join(e["new_notes"].split())):
            act(decree, rid, "EDIT_LINE", "EDIT_OK", e["pid"], e["name"], desc_b, desc_a, "re-read and confirmed")
            expected_delta += e["new_cost"] - e["old_cost"]; done_edits.append(e)
        else:
            act(decree, rid, "EDIT_LINE", "FAILED", e["pid"], e["name"], desc_b, desc_a,
                "posted but re-read does not match - CHECK THIS LINE BY HAND"); failed = True

    for c in cancels:
        L = next(x for x in lines if x.pid == c["pid"])
        desc_b = f"qty {c['qty']} cost {c['cost']:.2f} date {c['date']}"
        why = f"duplicate of line {c['dup_of']} (same test, same date); reason «{CANCEL_REASON_TEXT}»"
        if DRY:
            act(decree, rid, "CANCEL_LINE", "DRY_RUN", c["pid"], c["name"], desc_b, "cancelled", "dry-run: " + why)
            expected_delta -= c["cost"]
            continue
        fields, err = get_edit_form(decree, rid, c["pid"])             # same safety look you do by hand
        fd = fields_dict(fields) if fields else {}
        bad = err or check_form(fd, decree, c["pid"], nid, L.key)
        if not bad and abs((R._to_float(fd.get("DECTREATPROCHOSCOST")) or -1) - c["cost"]) > 0.005:
            bad = "edit dialog cost differs from the bill list"
        if bad:
            act(decree, rid, "CANCEL_LINE", "FAILED", c["pid"], c["name"], desc_b, "", bad); failed = True; continue
        ok, msg = post_cancel(decree, rid, c["pid"])
        if ok:
            act(decree, rid, "CANCEL_LINE", "CANCEL_OK", c["pid"], c["name"], desc_b, "cancelled", why)
            expected_delta -= c["cost"]; done_cancels.append(c)
        else:
            act(decree, rid, "CANCEL_LINE", "FAILED", c["pid"], c["name"], desc_b, "", msg); failed = True

    out["Edits"], out["Cancels"] = len(done_edits) if not DRY else len(edits), len(done_cancels) if not DRY else len(cancels)

    # ── verify the whole bill ────────────────────────────────────────────────
    if DRY:
        out["Bill_Value_After"] = round(total_before + expected_delta, 2)
        out["Result"] = D_DRY
        out["Detail"] = f"would edit {len(edits)} line(s), cancel {len(cancels)} line(s)" + \
                        (f"; {out['Reviews']} item(s) need review" if out["Reviews"] else "")
        return out
    after = R.fetch_bill_page(decree, rid)
    total_after = round(sum(x.cost for x in after if x.cost == x.cost), 2)
    out["Bill_Value_After"] = total_after
    problems = []
    after_by = {x.pid: x for x in after}
    gone = {c["pid"] for c in done_cancels}
    edited = {e["pid"]: e for e in done_edits}
    for pid, x in row_by_pid.items():
        if pid in gone:
            if pid in after_by:
                problems.append(f"line {pid} still on the bill after cancel")
            continue
        y = after_by.get(pid)
        if y is None:
            problems.append(f"line {pid} ({x.name}) disappeared unexpectedly"); continue
        if pid in edited:
            e = edited[pid]
            if y.qty != e["new_qty"] or abs(y.cost - e["new_cost"]) > 0.005 or y.date != x.date:
                problems.append(f"line {pid} not as expected after edit")
        elif (y.qty, round(y.cost, 2), y.date, y.name_key) != (x.qty, round(x.cost, 2), x.date, x.name_key):
            problems.append(f"UNEXPECTED CHANGE on line {pid} ({x.name})")
    if len(after) != len(rows) - len(gone):
        problems.append(f"line count {len(after)} != expected {len(rows) - len(gone)}")
    if abs(total_after - (total_before + expected_delta)) > 0.01:
        problems.append(f"bill total {total_after} != expected {round(total_before + expected_delta, 2)}")
    if problems:
        out["Result"], out["Detail"] = D_FAILED, "VERIFY FAILED: " + "; ".join(problems)
    elif failed:
        out["Result"], out["Detail"] = D_FAILED, "some actions failed (see Actions sheet); the rest verified OK"
    elif out["Reviews"]:
        out["Result"], out["Detail"] = D_PARTIAL, "fixed and verified; other items still need manual review"
    else:
        out["Result"] = D_FIXED
        out["Detail"] = f"{len(done_edits)} edit(s), {len(done_cancels)} cancel(s); bill {total_before:.2f} -> {total_after:.2f}; verified"
    return out


# ═════════════════════════════════════════════════════════════════════════════
# 5. EXCEL, REPORT, MAIN
# ═════════════════════════════════════════════════════════════════════════════

def load_decrees(path: str) -> List[Dict]:
    if not os.path.isfile(path):
        R.die(f"Excel not found: {path}")
    df = pd.read_excel(path, dtype=str)
    df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
    need = ("decree_number", "national_id")
    miss = [c for c in need if c not in df.columns]
    if miss:
        R.die(f"Excel is missing column(s): {miss}")
    seen, out = set(), []
    for _, r in df.iterrows():
        dec = re.sub(r"\D", "", str(r.get("decree_number") or ""))
        if not dec or dec in seen:
            continue
        seen.add(dec)
        out.append(dict(decree=dec, nid=re.sub(r"\D", "", str(r.get("national_id") or "")),
                        patient=" ".join(str(r.get("patient_name") or "").split()),
                        bill_value=R._to_float(r.get("bill_value")),
                        reason=str(r.get("last_reason") or "")))
    return out


def finished_decrees() -> set:
    done = set()
    if os.path.isfile(JOURNAL):
        with open(JOURNAL, encoding="utf-8") as f:
            for line in f:
                try:
                    j = json.loads(line)
                except Exception:
                    continue
                if j.get("kind") == "decree" and j.get("Result") in DONE_RESULTS:
                    done.add(str(j.get("Decree_Number")))
    return done


def write_report(all_decrees: List[Dict]):
    if not _DECREE_ROWS and not _ACTION_ROWS:
        return
    dcols = ["Decree_Number", "Patient", "National_ID", "Result", "Detail", "Edits", "Cancels", "Reviews", "Bill_No",
             "Excel_Bill_Value", "Bill_Value_Before", "Bill_Value_After", "Other_Issues", "Reviewer_Reason", "Timestamp"]
    acols = ["Decree_Number", "Bill_No", "Line_Id", "Item", "Action", "Status", "Before", "After", "Detail", "Timestamp"]
    ddf = pd.DataFrame(_DECREE_ROWS, columns=dcols)
    adf = pd.DataFrame(_ACTION_ROWS, columns=acols)
    review = adf[adf["Status"].isin(["REVIEW_NEEDED", "FAILED"])]
    review_dec = ddf[~ddf["Result"].isin([D_FIXED, D_NOTHING, D_DRY])]
    processed = {r["Decree_Number"] for r in _DECREE_ROWS}
    summ = [("Decrees in Excel", len(all_decrees)), ("Processed in this run", len(processed)),
            ("Not processed in this run (skipped as already done / limit / stopped)", len(all_decrees) - len(processed))]
    summ += [(k, v) for k, v in Counter(r["Result"] for r in _DECREE_ROWS).most_common()]
    summ += [("Lines edited (EDIT_OK)", int((adf["Status"] == "EDIT_OK").sum())),
             ("Lines cancelled (CANCEL_OK)", int((adf["Status"] == "CANCEL_OK").sum())),
             ("Mode", "DRY RUN" if DRY else "REAL")]
    path = os.path.join(REPORT_DIR, f"Dedupe_Report_{datetime.now():%d-%m-%Y_%H%M%S}{'_DRYRUN' if DRY else ''}.xlsx")
    R.write_workbook(path, OrderedDict([
        ("Summary", (pd.DataFrame(summ, columns=["Item", "Count"]), "BDD7EE")),
        ("Decrees", (ddf, "C6EFCE")),
        ("Actions", (adf, "BDD7EE")),
        ("Review", (pd.concat([review_dec[["Decree_Number", "Patient", "Result", "Detail"]].assign(Line_Id="", Item=""),
                               review[["Decree_Number", "Line_Id", "Item", "Status", "Detail"]].rename(columns={"Status": "Result"})],
                              ignore_index=True), "FFEB9C")),
    ]))
    log(f"Report → {path}")


def main():
    global DRY, JOURNAL, REPORT_DIR
    ap = argparse.ArgumentParser(description="Fix duplicated same-date lab lines in refused SMC bills")
    ap.add_argument("--excel", default=EXCEL)
    ap.add_argument("--dry-run", action="store_true", help="look only - change NOTHING on the site")
    ap.add_argument("--limit", type=int, default=0, help="only the first N decrees (smoke test)")
    ap.add_argument("--decree", help="only this decree number")
    ap.add_argument("--redo", action="store_true", help="also process decrees already finished in an earlier run")
    ap.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    a = ap.parse_args()
    DRY = a.dry_run

    global ACCOUNT_USERNAME, ACCOUNT_PASSWORD
    if os.environ.get("SMC_USER"):
        ACCOUNT_USERNAME = os.environ["SMC_USER"]
    if os.environ.get("SMC_PASS"):
        ACCOUNT_PASSWORD = os.environ["SMC_PASS"]

    day = datetime.now().strftime("%d-%m-%Y")
    REPORT_DIR = os.path.join(BASE_DIR, f"Dedupe_{'DRYRUN_' if DRY else ''}{day}")
    shared = os.path.join(BASE_DIR, "Dedupe_Shared")
    os.makedirs(REPORT_DIR, exist_ok=True)
    os.makedirs(shared, exist_ok=True)
    JOURNAL = os.path.join(shared, "journal_dryrun.jsonl" if DRY else "journal.jsonl")

    decrees = load_decrees(a.excel)
    everything = list(decrees)
    if a.decree:
        decrees = [d for d in decrees if d["decree"] == a.decree]
    if not a.redo:
        done = finished_decrees()
        before = len(decrees)
        decrees = [d for d in decrees if d["decree"] not in done]
        if before != len(decrees):
            log(f"Skipping {before - len(decrees)} decree(s) already finished in earlier runs (use --redo to repeat them).")
    if a.limit > 0:
        decrees = decrees[:a.limit]
    log(f"Excel: {a.excel}  |  {len(everything)} decree(s), {len(decrees)} to process  |  mode: {'DRY RUN' if DRY else 'REAL'}")
    if not decrees:
        log("Nothing to do.")
        return
    if not DRY and not a.yes:
        if input("\nREAL run - lines will be edited / cancelled on the site.  Press Enter to START (n to cancel): ").strip().lower() in ("n", "no"):
            print("Cancelled."); return
    if not login():
        R.die("Login failed - aborting.")

    fail_streak = 0
    try:
        for n, rec in enumerate(decrees, 1):
            print(f"\n{'=' * 64}\nDecree {n}/{len(decrees)}   {rec['decree']}   {rec['patient']}\n{'=' * 64}", flush=True)
            out = None
            for attempt in (1, 2):
                try:
                    out = process_decree(rec)
                    break
                except Expired:
                    log("Session expired - logging in again and retrying this decree…")
                    if not login():
                        R.die("Re-login failed.")
                except Exception as ex:
                    out = {"Decree_Number": rec["decree"], "Patient": rec["patient"], "National_ID": rec["nid"],
                           "Result": D_ERROR, "Detail": f"{type(ex).__name__}: {ex}", "Excel_Bill_Value": rec["bill_value"],
                           "Reviewer_Reason": rec["reason"]}
                    break
            if out is None:
                out = {"Decree_Number": rec["decree"], "Patient": rec["patient"], "National_ID": rec["nid"],
                       "Result": D_ERROR, "Detail": "session kept expiring"}
            out["Timestamp"] = now_ts()
            _DECREE_ROWS.append(out)
            journal("decree", out)
            log(f"→ {out['Result']}: {out['Detail']}")
            fail_streak = fail_streak + 1 if out["Result"] in (D_FAILED, D_ERROR) else 0
            if fail_streak >= STOP_AFTER_FAILED_DECREES:
                log(f"{fail_streak} decrees in a row failed - stopping so nothing else is touched. Check the report.")
                break
    finally:
        by = Counter(r["Result"] for r in _DECREE_ROWS)
        print(f"\n{'=' * 64}\nSUMMARY: " + ", ".join(f"{k}={v}" for k, v in by.most_common()), flush=True)
        write_report(everything)


if __name__ == "__main__":
    main()