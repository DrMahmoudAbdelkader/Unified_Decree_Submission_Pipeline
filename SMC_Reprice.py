"""
SMC_Reprice.py
==============
Re-prices lab items inside already-existing SMC bills, driven by your Excel
(All_Labs_To_Be_Repriced.xlsx).  It does NOT submit anything - submission is the
job of SMC_Submit_Unified.py (excel mode).

WHAT IT DOES, PER BILL (one bill = one Decree_Number + one Bill_No/Receipt_ID row group)
-----------------------------------------------------------------------------------------
 1. Logs in (same sign-in method as SMC_Submit_Unified.py).
 2. Opens the decree's bill list and checks the bill exists (records its status / position).
 3. Opens   /smc/DecreeTreatmentProcedure/Create/<decree>?ReceiptId=<bill>
    and reads every line of the bill (name, qty, cost, date, edit id).
 4. Matches each Excel row to ONE line of the bill (see MATCHING below).
 5. For every matched line whose cost == Qty x Current_Value (Excel col I):
       opens its Edit dialog  (/DecreeTreatmentProcedure/Edit?id=...),
       re-posts the form EXACTLY as the site gave it, changing ONLY the
       "التكلفة" field (DECTREATPROCHOSCOST) to  Qty x New_Unit_Value (Excel col H).
       Quantity, dispensing date, notes, name, hidden fields: untouched.
 6. Re-opens the bill and VERIFIES: every edited line shows the new cost, and
    no other line of the bill changed.  The bill total delta is checked too.

NOTHING IS CHANGED when the site price differs from your listed current price
(status PRICE_MISMATCH_NOT_CHANGED - reported with the price actually found),
when the line can't be found, or when the match is ambiguous.  Lines already at
the new price are reported as ALREADY_AT_NEW_PRICE (so re-running is always safe).

MATCHING (the site's bill table shows names, not SMC codes)
-----------------------------------------------------------
 The site shows English/Arabic names; your Excel has an SMC code + Arabic name.
 A line is matched by DISPENSING DATE + QTY + PRICE, and by NAME when possible:
   NAME_EXACT            Excel name == site name
   LEARNED_MAP           code -> site name learned from earlier unambiguous bills
                         (needs LEARN_MIN_VOTES agreeing bills, shared by all sessions)
   BILL_LOCAL_LEARNED    learned from an unambiguous line of the same bill
   PRICE_UNIQUE          only one line has that date+qty+price
   PRICE_INTERCHANGEABLE several identical lines, all get the SAME new price
   PRICE_ONLY_ALREADY_NEW  detected as already at the new price
 If two different lab codes could be the same line (e.g. CBC / PT / PTT all 150 on
 one date with different new prices) and nothing can tell them apart, the lines are
 left untouched and reported AMBIGUOUS_NOT_CHANGED.  Learned names fill in as the
 run progresses, so re-run with  --only-unfinished  afterwards to finish those.
 The method used is written on every row of the report.

HOW TO RUN
----------
  python SMC_Reprice.py --dry-run --limit-bills 5     <- looks, matches, checks edit dialogs, changes NOTHING
  python SMC_Reprice.py --limit-bills 3               <- real smoke test on 3 bills
  python SMC_Reprice.py                               <- everything, one session
  python SMC_Reprice.py --shard 3 --of 20             <- session 3 of 20 (launcher does this for you)
  python SMC_Reprice.py --only-unfinished             <- only bills not fully OK in today's report
  python SMC_Reprice.py --skip-done                   <- resume: skip bills that already have a finished result (any day)
  python SMC_Reprice.py learn                         <- READ-ONLY pre-pass: learns which site name belongs to which SMC
                                                         code (makes matching exact; run it first, via the launcher)
  python SMC_Reprice.py merge                         <- rebuild today's report from the journals
 Many sessions at once:  python SMC_REPRICE_LAUNCHER.PY

OUTPUT  (D:\\SMC\\Repricing_<dd-mm-YYYY>\\)
------------------------------------------
  Repricing_Report_<date>.xlsx
      Summary       counts per status + Excel coverage check
      Final_Status  ONE row per Excel row: the final result  <- your main proof sheet
      Issues        every Excel row that is not REPRICED_OK / ALREADY_AT_NEW_PRICE
      Bills         one row per bill: counts, totals before/after, unexpected changes
      All_Attempts  every attempt ever made (reruns keep their history here)
      Learned_Code_Names   code -> site name pairs learned (audit)
  Session_Reports\\   per-session journal (.jsonl, crash-proof) + per-session workbook
"""

import argparse
import json
import os
import random
import re
import sys
import time
import unicodedata
import logging
from collections import defaultdict, OrderedDict
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import requests
import pandas as pd
from bs4 import BeautifulSoup

try:  # Windows consoles: never crash on Arabic text
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ─────────────────────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────────────────────

BASE_URL = os.environ.get("SMC_BASE_URL", "https://smc.smcegy.com")

# ── Account (same as SMC_Submit_Unified.py) ──────────────────────────────────
ACCOUNT_USERNAME = os.environ.get("SMC_USER", "")
ACCOUNT_PASSWORD = os.environ.get("SMC_PASS", "")

# ── Input ────────────────────────────────────────────────────────────────────
EXCEL_PATH = r"D:\SMC\All_Labs_To_Be_Repriced.xlsx"     # can be overridden with --excel

# ── Behaviour switches ───────────────────────────────────────────────────────
DRY_RUN = False                 # True = never POST anything (same as --dry-run)
REPRICE_ON_PRICE_MISMATCH = False   # False = report only. Leave False unless you really want
                                    # lines whose site price != listed current price to be changed too.
ALLOW_NEW_HIGHER_THAN_CURRENT = True  # a row with New > Current is processed but flagged in the report
LEARN_MIN_VOTES = 2             # distinct bills that must agree before a learned code->name is trusted
REQUEST_DELAY = 0.08            # seconds between requests (was 0.25; raise it again if the site starts answering 5xx / slowly)
FULL_VERIFY = False             # False = FAST verify: after posting, re-read each edited line's Edit form (~0.07 s) instead of
                                # reloading the whole bill page (~4 s). --full-verify turns the old behaviour back on.
FULL_VERIFY_FIRST_BILLS = 1     # the first N edited bills of every session are ALWAYS verified with the full bill reload
                                # (checks that no other line / the bill total changed); a failed fast check also falls back to it
MAX_HTTP_RETRIES = 3
HTTP_TIMEOUT = 40
NET_PATIENCE_SECONDS = 300      # a network / SSL / timeout problem is retried (5,10,20,30,30... s) for up to this long
                                # BEFORE the request is given up (was: 3 tries in ~6 s -> whole bills failed in one blink)
NET_GIVE_UP_STREAK = 3          # this many requests IN A ROW that exhausted the patience -> the session stops cleanly
                                # (nothing is lost: finished bills are journaled, the rest is picked up by the next run)
USE_SYSTEM_PROXY = os.environ.get("SMC_USE_SYSTEM_PROXY", "0") == "1"
                                # False = ignore the Windows/system proxy. A recording tool (Charles, Fiddler, mitmproxy...)
                                # switches the system proxy on and re-signs HTTPS with its own certificate, which Python
                                # does not trust -> "CERTIFICATE_VERIFY_FAILED: self-signed certificate in chain".
                                # Set the environment variable SMC_USE_SYSTEM_PROXY=1 only if your network REQUIRES a proxy.

# ── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = os.environ.get("SMC_BASE_DIR", r"D:\SMC")
RUN_DAY = datetime.now().strftime("%d-%m-%Y")

_RUN_DIR_NAME = "Repricing_" + RUN_DAY
RUN_DIR = os.path.join(BASE_DIR, _RUN_DIR_NAME)
SESSIONS_DIR = os.path.join(RUN_DIR, "Session_Reports")
SHARED_DIR = os.path.join(BASE_DIR, "Repricing_Shared")
LEARNED_FILE = os.path.join(SHARED_DIR, "Learned_Code_Names.jsonl")
# Optional: a CSV you can write by hand (columns: code,site_name) - trusted immediately, e.g.
#     code,site_name
#     570,HIV
MANUAL_NAMES_FILE = os.path.join(SHARED_DIR, "Manual_Code_Names.csv")
MASTER_XLSX = ""
MASTER_LOCK = ""

# Filled in by init_session()
WINDOW_LABEL = ""
SESSION_ID = ""
SESSION_XLSX = ""
SESSION_JOURNAL = ""

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


def log(msg):
    print(f"  {msg}", flush=True)


def die(msg):
    print(f"\n  FATAL: {msg}", flush=True)
    sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# STATUS VOCABULARY
# ─────────────────────────────────────────────────────────────────────────────

S_OK = "REPRICED_OK"
S_ALREADY = "ALREADY_AT_NEW_PRICE"
S_MISMATCH = "PRICE_MISMATCH_NOT_CHANGED"
S_NOT_FOUND = "ITEM_NOT_FOUND"
S_AMBIGUOUS = "AMBIGUOUS_NOT_CHANGED"
S_FAILED = "REPRICE_FAILED"
S_UNVERIFIED = "REPRICED_BUT_NOT_VERIFIED"
S_BILL_NOT_FOUND = "BILL_NOT_FOUND"
S_BILL_NOT_EDITABLE = "BILL_NOT_EDITABLE"
S_BILL_ERROR = "BILL_ERROR"
S_INVALID = "INVALID_EXCEL_ROW"
S_DRY = "DRY_RUN_WOULD_REPRICE"

OK_STATUSES = {S_OK, S_ALREADY}

# The Excel NEW price is the correct one.  When a bill line is clearly the listed item (same name, same
# dispensing date, same quantity) but its price is NOT the "current" price of the Excel, it is repriced
# to the Excel new price anyway (even if that is HIGHER).  Such lines are marked NAME_FORCED in Match_Method
# and the old site price is written in Detail/Warnings.  Set to False to go back to "leave it and report".
FORCE_REPRICE_ON_NAME_MATCH = True


# ─────────────────────────────────────────────────────────────────────────────
# SMALL HELPERS
# ─────────────────────────────────────────────────────────────────────────────

_AR_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ـ": ""})


def norm_name(s) -> str:
    """Name key: case/space/punctuation/diacritics-insensitive ('A L T' == 'ALT')."""
    s = unicodedata.normalize("NFKC", str(s or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.translate(_AR_MAP).casefold()
    return re.sub(r"[\W_]+", "", s)


def money_eq(a: float, b: float) -> bool:
    return abs(float(a) - float(b)) < 0.005


def fmt_money(x: float) -> str:
    s = f"{x:.2f}".rstrip("0").rstrip(".")
    return s if s else "0"


def now_ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_MONEY_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_money(text: str) -> Optional[float]:
    m = _MONEY_RE.search((text or "").replace("\u00a0", " "))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# SESSION IDENTITY
# ─────────────────────────────────────────────────────────────────────────────

def init_session(shard: Optional[int], parts: Optional[int], dry: bool):
    global RUN_DIR, SESSIONS_DIR, MASTER_XLSX, MASTER_LOCK
    global WINDOW_LABEL, SESSION_ID, SESSION_XLSX, SESSION_JOURNAL

    name = "Repricing_" + ("DRYRUN_" if dry else "") + RUN_DAY
    RUN_DIR = os.path.join(BASE_DIR, name)
    SESSIONS_DIR = os.path.join(RUN_DIR, "Session_Reports")
    MASTER_XLSX = os.path.join(RUN_DIR, f"Repricing_Report_{RUN_DAY}.xlsx")
    MASTER_LOCK = MASTER_XLSX + ".lock"
    for d in (RUN_DIR, SESSIONS_DIR, SHARED_DIR):
        os.makedirs(d, exist_ok=True)

    WINDOW_LABEL = f"part{shard:02d}of{parts:02d}" if shard else "all"
    SESSION_ID = f"{WINDOW_LABEL}_{datetime.now():%H%M%S}_p{os.getpid()}"
    SESSION_XLSX = os.path.join(SESSIONS_DIR, f"Session_{SESSION_ID}.xlsx")
    SESSION_JOURNAL = os.path.join(SESSIONS_DIR, f"Session_{SESSION_ID}.jsonl")


# ─────────────────────────────────────────────────────────────────────────────
# HTTP SESSION + LOGIN  (identical sign-in method to SMC_Submit_Unified.py)
# ─────────────────────────────────────────────────────────────────────────────

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/149.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": BASE_URL,
})
SESSION.trust_env = USE_SYSTEM_PROXY        # see USE_SYSTEM_PROXY above


def extract_token(html: str) -> str:
    try:
        soup = BeautifulSoup(html, "html.parser")
        t = soup.find("input", {"name": "__RequestVerificationToken"})
        if t:
            return t.get("value", "")
    except Exception:
        pass
    m = re.search(
        r'<input[^>]+name=["\']__RequestVerificationToken["\'][^>]+value=["\']([^"\']+)["\']',
        html, re.IGNORECASE,
    )
    if m:
        return m.group(1)
    m = re.search(
        r'<input[^>]+value=["\']([^"\']+)["\'][^>]+name=["\']__RequestVerificationToken["\']',
        html, re.IGNORECASE,
    )
    return m.group(1) if m else ""


def login() -> bool:
    log("Logging in to SMC…")
    login_url = BASE_URL + "/smc/Home/Index"
    try:
        r_get = SESSION.get(login_url, headers={"X-Requested-With": None}, timeout=30)
    except requests.RequestException as e:
        log(f"ERROR reaching login page: {e}")
        return False
    if r_get.status_code != 200:
        log(f"ERROR: login page HTTP {r_get.status_code}")
        return False

    token = extract_token(r_get.text)
    login_data = {"username": ACCOUNT_USERNAME, "password": ACCOUNT_PASSWORD}
    if token:
        login_data["__RequestVerificationToken"] = token
        log(f"Token found: {token[:30]}…")
    else:
        log("Warning: no __RequestVerificationToken — continuing without it.")

    try:
        r_post = SESSION.post(
            BASE_URL + "/smc",
            data=login_data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": BASE_URL + "/smc",
                "X-Requested-With": None,
            },
            allow_redirects=True,
            timeout=30,
        )
    except requests.RequestException as e:
        log(f"ERROR posting credentials: {e}")
        return False

    resp_lower = r_post.text.lower()
    if "logout" in resp_lower or "dashboard" in resp_lower or "مرحباً" in r_post.text:
        log("Login successful ✓")
        return True
    log("ERROR: login failed — check credentials/response.")
    return False


class SessionLost(Exception):
    pass


_NET_FAIL_STREAK = [0]


def http(method: str, url: str, **kw) -> requests.Response:
    """requests wrapper: small delay; 5xx -> MAX_HTTP_RETRIES tries; network/SSL/timeout errors -> patient retries
    (safe also for the edit POST: it always sends the same absolute cost, never an increment)."""
    kw.setdefault("timeout", HTTP_TIMEOUT)
    server_tries, net_wait, net_started, last = 0, 5, None, None
    while True:
        try:
            time.sleep(REQUEST_DELAY)
            r = SESSION.request(method, url, **kw)
            _NET_FAIL_STREAK[0] = 0
            server_tries += 1
            if r.status_code >= 500 and server_tries < MAX_HTTP_RETRIES:
                last = RuntimeError(f"HTTP {r.status_code}")
                time.sleep(2 * server_tries)
                continue
            return r
        except requests.RequestException as e:
            last = e
            if net_started is None:
                net_started = time.time()
                hint = ""
                if "CERTIFICATE_VERIFY_FAILED" in str(e) or isinstance(e, requests.exceptions.SSLError):
                    hint = ("  (HTTPS certificate problem - usually a proxy/recording tool such as Charles/Fiddler is "
                            "switched on. Switch it OFF; the session keeps retrying by itself.)")
                logging.warning(f"[Net] {method} {url.split('?')[0]} failed: {type(e).__name__}. "
                                f"Will keep retrying for up to {NET_PATIENCE_SECONDS}s.{hint}")
            if time.time() - net_started + net_wait > NET_PATIENCE_SECONDS:
                _NET_FAIL_STREAK[0] += 1
                if _NET_FAIL_STREAK[0] >= NET_GIVE_UP_STREAK:
                    die(f"Network problem persists ({NET_GIVE_UP_STREAK} requests in a row gave up). Session stopped cleanly - "
                        f"fix the connection (proxy / Charles / VPN) and start the launcher again: finished bills are skipped.")
                raise RuntimeError(f"{method} {url} failed - network problem lasted {int(time.time() - net_started)}s: {last}")
            time.sleep(net_wait)
            net_wait = min(net_wait * 2, 30)


# ─────────────────────────────────────────────────────────────────────────────
# EXCEL INPUT
# ─────────────────────────────────────────────────────────────────────────────

class Item:
    __slots__ = ("row_no", "decree", "bill", "nid", "date", "name", "code",
                 "qty", "cur", "new", "warn")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    @property
    def cur_total(self) -> float:
        return round(self.qty * self.cur, 2)

    @property
    def new_total(self) -> float:
        return round(self.qty * self.new, 2)


_HEADER_ALIASES = {
    "decree": ["decree_number", "decree", "decreenumber", "decree_no"],
    "bill": ["bill_no (receipt_id)", "bill_no", "bill_number", "receipt_id", "bill no", "billno"],
    "nid": ["national_id", "nationalid", "national id"],
    "date": ["dispensing_date", "dispensing date", "date"],
    "name": ["item_name_on_bill", "item_name", "name"],
    "code": ["item_code", "code"],
    "qty": ["qty", "quantity"],
    "new": ["new_unit_value", "new_price", "new_unit_price"],
    "cur": ["current_value", "current_price", "current_unit_value"],
}


def _to_int_str(v) -> Optional[str]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()
    if s == "" or s.lower() == "nan":
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return str(int(f)) if f.is_integer() else None


def _to_float(v) -> Optional[float]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    try:
        f = float(str(v).replace(",", "").strip())
    except ValueError:
        return None
    return f


def load_excel(path: str) -> Tuple[List[Item], List[Dict]]:
    """Returns (valid items, invalid-row dicts).  Excel row number = sheet row (header = row 1)."""
    if not os.path.isfile(path):
        die(f"Excel not found: {path}")
    df = pd.read_excel(path, dtype=object)
    lowered = {str(c).strip().lower(): c for c in df.columns}
    col = {}
    for key, aliases in _HEADER_ALIASES.items():
        for a in aliases:
            if a in lowered:
                col[key] = lowered[a]
                break
    missing = [k for k in ("decree", "bill", "code", "qty", "new", "cur") if k not in col]
    if missing:
        die(f"Excel is missing required column(s): {missing}.  Headers found: {list(df.columns)}")

    items, invalid = [], []
    for idx, r in df.iterrows():
        row_no = int(idx) + 2
        decree = _to_int_str(r[col["decree"]])
        bill = _to_int_str(r[col["bill"]])
        code = _to_int_str(r[col["code"]])
        qty = _to_float(r[col["qty"]])
        new = _to_float(r[col["new"]])
        cur = _to_float(r[col["cur"]])
        problems = []
        if not decree:
            problems.append("Decree_Number")
        if not bill:
            problems.append("Bill_No")
        if not code:
            problems.append("Item_Code")
        if qty is None or qty <= 0 or not float(qty).is_integer():
            problems.append("Qty")
        if new is None or new <= 0:
            problems.append("New_Unit_Value")
        if cur is None or cur <= 0:
            problems.append("Current_Value")

        date = ""
        if "date" in col:
            dv = r[col["date"]]
            if dv is not None and not (isinstance(dv, float) and pd.isna(dv)) and str(dv).strip() not in ("", "NaT"):
                try:
                    date = pd.to_datetime(dv).strftime("%Y-%m-%d")
                except Exception:
                    problems.append("Dispensing_Date")

        nid = _to_int_str(r[col["nid"]]) if "nid" in col else None
        name = str(r[col["name"]]).strip() if "name" in col and not pd.isna(r[col["name"]]) else ""

        if problems:
            invalid.append({
                "Excel_Row": row_no, "Decree_Number": decree or "", "Bill_No": bill or "",
                "Item_Code": code or "", "Item_Name_Excel": name,
                "Detail": "Unusable value in: " + ", ".join(problems),
            })
            continue

        warn = []
        if new > cur:
            warn.append("New price is HIGHER than current price")
        items.append(Item(row_no=row_no, decree=decree, bill=bill, nid=nid or "", date=date,
                          name=name, code=code, qty=int(qty), cur=cur, new=new,
                          warn="; ".join(warn)))
    return items, invalid


def group_bills(items: List[Item]) -> "OrderedDict[Tuple[str, str], List[Item]]":
    bills: "OrderedDict[Tuple[str, str], List[Item]]" = OrderedDict()
    for it in items:
        bills.setdefault((it.decree, it.bill), []).append(it)
    return bills


def assign_shards(bills, parts: int) -> Dict[Tuple[str, str], int]:
    """Deterministic, load-balanced (by number of items). A bill is never split."""
    order = sorted(bills.keys(), key=lambda k: (-len(bills[k]), k))
    load = [0] * parts
    out = {}
    for k in order:
        i = min(range(parts), key=lambda j: (load[j], j))
        out[k] = i + 1
        load[i] += len(bills[k])
    return out


# ─────────────────────────────────────────────────────────────────────────────
# LEARNED  CODE -> SITE NAME   (shared by all sessions)
# ─────────────────────────────────────────────────────────────────────────────

_learned_cache = {"t": 0.0, "data": {}}


def load_learned(force=False) -> Dict[str, set]:
    """code -> {name_key,...}: names that at least LEARN_MIN_VOTES different bills agree on,
    plus anything you wrote by hand in Manual_Code_Names.csv."""
    now = time.time()
    if not force and now - _learned_cache["t"] < 20:
        return _learned_cache["data"]
    _learned_cache["t"] = now
    votes: Dict[str, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
    try:
        with open(LEARNED_FILE, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    votes[str(rec["code"])][rec["name_key"]].add(rec["bill"])
                except Exception:
                    continue
    except OSError:
        pass                                 # nothing learned yet - that's fine
    data = {c: {n for n, b in names.items() if len(b) >= LEARN_MIN_VOTES} for c, names in votes.items()}
    data = {c: s for c, s in data.items() if s}
    try:                                    # optional hand-made mapping, trusted immediately
        if os.path.isfile(MANUAL_NAMES_FILE):
            man = pd.read_csv(MANUAL_NAMES_FILE, dtype=str, keep_default_na=False, encoding="utf-8-sig")
            for _, r in man.iterrows():
                c, n = str(r.get("code", "")).strip(), norm_name(r.get("site_name", ""))
                if c and n:
                    data.setdefault(c, set()).add(n)
    except Exception as e:
        logging.warning(f"[Learn] could not read {MANUAL_NAMES_FILE}: {e}")
    _learned_cache["data"] = data
    return data


def save_learned(pairs: List[Dict]):
    if not pairs:
        return
    try:
        os.makedirs(SHARED_DIR, exist_ok=True)
        with open(LEARNED_FILE, "a", encoding="utf-8") as f:
            for p in pairs:
                f.write(json.dumps(p, ensure_ascii=False) + "\n")
    except OSError as e:
        logging.warning(f"[Learn] could not write learned names: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# SITE PAGES: PARSING
# ─────────────────────────────────────────────────────────────────────────────

class SiteRow:
    __slots__ = ("pid", "name", "name_key", "qty_text", "qty", "cost", "date")

    def __init__(self, pid, name, qty_text, cost, date):
        self.pid = pid
        self.name = name
        self.name_key = norm_name(name)
        self.qty_text = qty_text
        m = re.fullmatch(r"(\d+)(?:\.0+)?", qty_text.strip())
        self.qty = int(m.group(1)) if m else None      # drugs ("2 Bottle…") -> None
        self.cost = cost
        self.date = date


def parse_bill_page(html: str) -> Tuple[Optional[str], List[SiteRow]]:
    """-> (ReceiptId shown on the page, lines).  Raises ValueError if the table is missing."""
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id="decreeTreatmentProcTable")
    if table is None:
        raise ValueError("bill table (decreeTreatmentProcTable) not found")
    rid_inp = soup.find("input", id="ReceiptId")
    shown_rid = rid_inp.get("value") if rid_inp else None
    rows: List[SiteRow] = []
    for tr in table.find_all("tr"):
        m = re.search(r"openEditModal\((\d+)\)", str(tr))
        tds = tr.find_all("td")
        if not m or len(tds) < 4:
            continue
        name = " ".join(tds[0].get_text().split())
        qty_text = " ".join(tds[1].get_text().split())
        cost = parse_money(tds[2].get_text())
        dm = _DATE_RE.search(tds[3].get_text())
        rows.append(SiteRow(m.group(1), name, qty_text, cost if cost is not None else float("nan"),
                            dm.group(0) if dm else ""))
    return shown_rid, rows


def parse_bill_list(html: str, rid: str) -> Dict:
    """Facts about the bill from GetHospitalDecreeReceipts."""
    soup = BeautifulSoup(html, "html.parser")
    ids, hit = [], None
    for tr in soup.find_all("tr", class_="item"):
        inp = tr.find("input", {"class": "ID"})
        if not inp or not inp.get("value"):
            continue
        ids.append(inp.get("value"))
        if inp.get("value") == rid:
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            hit = cells
    if hit is None:
        return {"found": False, "n": len(ids), "pos": "", "status_text": ""}
    return {
        "found": True, "n": len(ids), "pos": f"{ids.index(rid) + 1} of {len(ids)}",
        "status_text": hit[3] if len(hit) > 3 else "",
    }


def parse_edit_form(html: str) -> Optional[List[Tuple[str, str]]]:
    """All submit-able fields of the Edit dialog, in order, exactly as the site gave them."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="editForm") or soup.find("form")
    if form is None:
        return None
    fields: List[Tuple[str, str]] = []
    for el in form.find_all(["input", "textarea", "select"]):
        name = el.get("name")
        if not name:
            continue
        typ = (el.get("type") or "").lower()
        if typ in ("submit", "button", "image", "reset", "file"):
            continue
        if typ in ("checkbox", "radio") and not el.has_attr("checked"):
            continue
        if el.name == "textarea":
            val = el.get_text()
            if val.startswith("\r\n"):          # HTML drops the first newline after <textarea>
                val = val[2:]
            elif val.startswith("\n"):
                val = val[1:]
        elif el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            val = opt.get("value", "") if opt else ""
        else:
            val = el.get("value", "")
        fields.append((name, val))
    return fields


# ─────────────────────────────────────────────────────────────────────────────
# MATCHING   (Excel rows  ->  lines of the bill)
# ─────────────────────────────────────────────────────────────────────────────

class Match:
    __slots__ = ("item", "site", "outcome", "method", "note")

    def __init__(self, item, site=None, outcome="", method="", note=""):
        self.item, self.site, self.outcome, self.method, self.note = item, site, outcome, method, note


O_EDIT, O_ALREADY, O_MISMATCH, O_NOTFOUND, O_AMBIG = "EDIT", "ALREADY", "MISMATCH", "NOTFOUND", "AMBIG"


def match_items(items: List[Item], site: List[SiteRow], learned: Dict[str, set]
                ) -> Tuple[List[Match], List[Dict]]:
    """Returns (one Match per item, learnable code->name pairs from fully unambiguous lines)."""
    claimed: set = set()
    done: Dict[int, Match] = {}                    # id(item) -> Match
    local: Dict[str, set] = defaultdict(set)       # names learned inside this bill
    learn_out: List[Dict] = []
    mismatch_hint: Dict[int, str] = {}

    def date_ok(it, s):
        return (not it.date) or it.date == s.date

    def free(s):
        return s.pid not in claimed

    def take(it, s, outcome, method, note=""):
        claimed.add(s.pid)
        done[id(it)] = Match(it, s, outcome, method, note)

    def pass_names():
        progress = False
        for it in items:
            if id(it) in done:
                continue
            exact = norm_name(it.name)
            glob = learned.get(it.code, set())
            loc = local.get(it.code, set())
            names = ({exact} if exact else set()) | glob | loc
            cands = [s for s in site if free(s) and date_ok(it, s) and s.qty == it.qty and s.name_key in names]
            if not cands:
                continue
            pick = next((s for s in cands if money_eq(s.cost, it.cur_total)), None)
            outcome = O_EDIT
            if pick is None:
                pick = next((s for s in cands if money_eq(s.cost, it.new_total)), None)
                outcome = O_ALREADY
            if pick is None:
                mismatch_hint[id(it)] = "; ".join(f"{s.name}={fmt_money(s.cost)}" for s in cands[:5])
                continue
            if pick.name_key == exact:
                method = "NAME_EXACT"
            elif pick.name_key in glob:
                method = "LEARNED_MAP"
            else:
                method = "BILL_LOCAL_LEARNED"
            take(it, pick, outcome, method)
            progress = True
        return progress

    def pass_price():
        progress = False
        pending = [it for it in items if id(it) not in done]
        groups: Dict[Tuple, List[Item]] = OrderedDict()
        for it in pending:
            groups.setdefault((it.date, it.qty, it.cur_total), []).append(it)
        for key in sorted(groups, key=lambda k: (k[0] == "", k[0])):   # dated groups first
            its = [i for i in groups[key] if id(i) not in done]
            if not its:
                continue
            date, qty, cur_total = key
            cands = [s for s in site if free(s) and (not date or s.date == date)
                     and s.qty == qty and money_eq(s.cost, cur_total)]
            if not cands:
                continue
            news = {i.new for i in its}
            if len(cands) == len(its) and len(news) == 1:
                method = "PRICE_UNIQUE" if len(its) == 1 else "PRICE_INTERCHANGEABLE"
                grp_note = ("" if len(its) == 1 else
                            f"{len(its)} identical-price lines {{{', '.join(c.name for c in cands)}}} all get the same new "
                            f"price; which Excel row maps to which line is arbitrary")
                for it, s in zip(its, cands):
                    take(it, s, O_EDIT, method, grp_note)
                    if method == "PRICE_UNIQUE":
                        local[it.code].add(s.name_key)
                        learn_out.append({"code": it.code, "name_key": s.name_key, "site_name": s.name,
                                          "excel_name": it.name, "bill": f"{it.decree}/{it.bill}",
                                          "ts": now_ts()})
                progress = True
            elif len(cands) < len(its) and len(news) == 1:
                for it, s in zip(its, cands):
                    take(it, s, O_EDIT, "PRICE_INTERCHANGEABLE",
                         f"only {len(cands)} of {len(its)} identical Excel rows exist on the site")
                progress = True
            else:
                why = (f"{len(its)} Excel row(s) with date={date or 'any'} qty={qty} price={fmt_money(cur_total)} "
                       f"but {len(cands)} site line(s) with that price and different new prices/unknown names: "
                       + "; ".join(f"{s.name}" for s in cands[:8]))
                for it in its:                       # stays unresolved; a learned name may still settle it
                    mismatch_hint[id(it)] = "AMBIG:" + why
        return progress

    for _ in range(4):
        p1 = pass_names()
        p2 = pass_price()
        if not (p1 or p2):
            break

    # pass 2b (forced): same name + same date + same qty, but the site price is neither the listed current
    # price nor the new price  ->  reprice to the Excel new price anyway.
    if FORCE_REPRICE_ON_NAME_MATCH:
        groups_f: Dict[Tuple, List[Item]] = OrderedDict()
        for it in items:
            if id(it) not in done and it.date:               # a date is mandatory for a forced match
                groups_f.setdefault((it.code, it.date, it.qty), []).append(it)
        for (code, date, qty), its in groups_f.items():
            names = {norm_name(i.name) for i in its} | learned.get(code, set()) | local.get(code, set())
            names.discard("")
            cands = [s for s in site if free(s) and s.date == date and s.qty == qty and s.name_key in names]
            if not cands:
                continue
            news = {i.new for i in its}
            if len(cands) > len(its) or len(news) != 1:
                for i in its:                                # several possible lines -> never guess
                    mismatch_hint[id(i)] = ("AMBIG:" + f"{len(its)} Excel row(s) vs {len(cands)} same-name site line(s) on "
                                            f"{date} with different prices: " + "; ".join(f"{c.name}={fmt_money(c.cost)}" for c in cands[:6]))
                continue
            for it, s in zip(its, cands):                    # len(cands) <= len(its), one new price for all
                take(it, s, O_EDIT, "NAME_FORCED",
                     f"site price {fmt_money(s.cost)} was not the Excel current price {fmt_money(it.cur_total)}; "
                     f"repriced to the Excel new price {fmt_money(it.new_total)}")

    # pass 3: lines that already show the NEW price (price-only evidence)
    pending = [it for it in items if id(it) not in done]
    groups: Dict[Tuple, List[Item]] = OrderedDict()
    for it in pending:
        groups.setdefault((it.date, it.qty, it.new_total), []).append(it)
    for (date, qty, new_total), its in groups.items():
        cands = [s for s in site if free(s) and (not date or s.date == date)
                 and s.qty == qty and money_eq(s.cost, new_total)]
        if cands and len(cands) == len(its):
            for it, s in zip(its, cands):
                take(it, s, O_ALREADY, "PRICE_ONLY_ALREADY_NEW", "matched by date+qty+price only")

    # leftovers
    for it in items:
        if id(it) in done:
            continue
        hint = mismatch_hint.get(id(it), "")
        if hint.startswith("AMBIG:"):
            done[id(it)] = Match(it, None, O_AMBIG, "", hint[6:])
        elif hint:
            done[id(it)] = Match(it, None, O_MISMATCH, "NAME", "site line(s) with that name: " + hint)
        else:
            same_day = [s for s in site if date_ok(it, s) and s.qty == it.qty][:6]
            note = "no line with that date/qty/price"
            if same_day:
                note += ". Same-date/qty lines on site: " + "; ".join(f"{s.name}={fmt_money(s.cost)}" for s in same_day)
            done[id(it)] = Match(it, None, O_NOTFOUND, "", note)

    return [done[id(it)] for it in items], learn_out


# ─────────────────────────────────────────────────────────────────────────────
# REPORT ROWS + JOURNAL
# ─────────────────────────────────────────────────────────────────────────────

ITEM_COLS = ["Excel_Row", "Decree_Number", "Bill_No", "National_ID_Excel", "Dispensing_Date", "Item_Code",
             "Item_Name_Excel", "Qty", "Current_Unit_Excel", "New_Unit_Excel",
             "Expected_Line_Before", "Expected_Line_After", "Status", "Detail", "Match_Method",
             "Site_Line_ID", "Site_Item_Name", "Site_Qty", "Site_Cost_Before", "Site_Cost_After",
             "Site_National_ID", "Warnings", "Timestamp", "Run_Window", "Session_ID"]

BILL_COLS = ["Decree_Number", "Bill_No", "Bill_Result", "Excel_Items", "Repriced_OK", "Already_At_New",
             "Price_Mismatch", "Not_Found", "Ambiguous", "Failed_Or_Unverified", "Bill_List_Status",
             "Bill_Position_In_List", "Site_Lines_Total_Before", "Site_Lines_Total_After",
             "Expected_Delta", "Actual_Delta", "Unexpected_Changes", "Seconds", "Timestamp",
             "Run_Window", "Session_ID"]

_RUN_ITEMS: List[Dict] = []
_RUN_BILLS: List[Dict] = []


def journal(kind: str, row: Dict):
    try:
        with open(SESSION_JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, **row}, ensure_ascii=False, default=str) + "\n")
    except OSError as e:
        logging.warning(f"[Report] could not write journal: {e}")


def item_row(it: Item, status: str, detail: str = "", m: Optional[Match] = None,
             cost_before=None, cost_after=None, site_nid: str = "") -> Dict:
    s = m.site if m else None
    warn = it.warn or ""
    if site_nid and it.nid and site_nid != it.nid:
        warn = (warn + "; " if warn else "") + f"National ID on site ({site_nid}) differs from Excel ({it.nid})"
    return {
        "Excel_Row": it.row_no, "Decree_Number": it.decree, "Bill_No": it.bill,
        "National_ID_Excel": it.nid, "Dispensing_Date": it.date, "Item_Code": it.code,
        "Item_Name_Excel": it.name, "Qty": it.qty, "Current_Unit_Excel": it.cur, "New_Unit_Excel": it.new,
        "Expected_Line_Before": it.cur_total, "Expected_Line_After": it.new_total,
        "Status": status, "Detail": detail, "Match_Method": (m.method if m else ""),
        "Site_Line_ID": s.pid if s else "", "Site_Item_Name": s.name if s else "",
        "Site_Qty": s.qty_text if s else "",
        "Site_Cost_Before": cost_before if cost_before is not None else (s.cost if s else ""),
        "Site_Cost_After": cost_after if cost_after is not None else "",
        "Site_National_ID": site_nid, "Warnings": warn,
        "Timestamp": now_ts(), "Run_Window": WINDOW_LABEL, "Session_ID": SESSION_ID,
    }


def emit_item(row: Dict):
    _RUN_ITEMS.append(row)
    journal("item", row)


def emit_bill(row: Dict):
    _RUN_BILLS.append(row)
    journal("bill", row)


# ─────────────────────────────────────────────────────────────────────────────
# ONE BILL
# ─────────────────────────────────────────────────────────────────────────────

def bill_page_url(decree: str, rid: str) -> str:
    return f"{BASE_URL}/smc/DecreeTreatmentProcedure/Create/{decree}?ReceiptId={rid}"


def fetch_bill_page(decree: str, rid: str, allow_relogin=True) -> List[SiteRow]:
    r = http("GET", f"{BASE_URL}/smc/DecreeTreatmentProcedure/Create/{decree}",
             params={"ReceiptId": rid},
             headers={"X-Requested-With": None,
                      "Referer": f"{BASE_URL}/smc/HospDecreeReceipts/Create?decreeId={decree}"})
    if r.status_code != 200:
        raise RuntimeError(f"bill page HTTP {r.status_code}")
    try:
        shown, rows = parse_bill_page(r.text)
    except ValueError:
        if allow_relogin and ("password" in r.text.lower() or "/Home/Index" in r.url):
            log("Session looks expired — logging in again…")
            if not login():
                raise RuntimeError("re-login failed")
            return fetch_bill_page(decree, rid, allow_relogin=False)
        raise RuntimeError("bill page has no items table (decree closed / no access / wrong bill?)")
    if shown and shown != rid:
        raise RuntimeError(f"site showed bill {shown} instead of {rid}")
    return rows


def fetch_bill_list_info(decree: str, rid: str) -> Optional[Dict]:
    try:
        http("GET", f"{BASE_URL}/smc/HospDecreeReceipts/Create", params={"decreeId": decree},
             headers={"X-Requested-With": None, "Referer": BASE_URL + "/smc/Decrees"})
        r = http("POST", f"{BASE_URL}/smc//HospDecreeReceipts/GetHospitalDecreeReceipts",
                 data={"decreeId": decree},
                 headers={"Referer": f"{BASE_URL}/smc/HospDecreeReceipts/Create?decreeId={decree}"})
        if r.status_code != 200:
            return None
        return parse_bill_list(r.text, rid)
    except Exception as e:
        logging.warning(f"[Bill] could not read bill list for {decree}: {e}")
        return None


def reprice_line(decree: str, rid: str, m: Match) -> Tuple[bool, str, str]:
    """Open the Edit dialog, verify it, post it with ONLY the cost changed.
    -> (ok, detail, site_national_id)"""
    it, s = m.item, m.site
    page_url = bill_page_url(decree, rid)
    r = http("GET", f"{BASE_URL}/smc/DecreeTreatmentProcedure/Edit", params={"id": s.pid},
             headers={"Referer": page_url, "Accept": "*/*"})
    if r.status_code != 200:
        return False, f"Edit dialog HTTP {r.status_code}", ""
    fields = parse_edit_form(r.text)
    if not fields:
        return False, "Edit dialog had no form (bill not editable?)", ""
    fd = {}
    for k, v in fields:
        fd.setdefault(k, v)
    need = ("__RequestVerificationToken", "DECTREATPROCID", "DECREEID", "DRUGUNITS", "DECTREATPROCHOSCOST")
    miss = [k for k in need if k not in fd]
    if miss:
        return False, f"Edit dialog is missing field(s) {miss}", fd.get("CITIZENSSN", "")
    nid = fd.get("CITIZENSSN", "")

    # safety checks on the real dialog before touching anything
    if fd["DECTREATPROCID"] != s.pid or fd["DECREEID"] != decree:
        return False, f"Edit dialog is for another line/decree ({fd['DECTREATPROCID']}/{fd['DECREEID']})", nid
    qty_f, cost_f = _to_float(fd["DRUGUNITS"]), _to_float(fd["DECTREATPROCHOSCOST"])
    if qty_f is None or int(qty_f) != it.qty:
        return False, f"Edit dialog quantity {fd['DRUGUNITS']} != Excel Qty {it.qty}", nid
    if cost_f is None:
        return False, f"Edit dialog cost unreadable ({fd['DECTREATPROCHOSCOST']!r})", nid
    if not money_eq(cost_f, s.cost):
        return False, f"Edit dialog cost {cost_f} differs from the bill list ({s.cost})", nid
    ename = fd.get("ENAME", "")
    if ename and norm_name(ename) != s.name_key:
        return False, f"Edit dialog item '{ename.strip()}' differs from list '{s.name}'", nid

    if DRY_RUN:
        return True, f"dry-run: would change cost {fmt_money(cost_f)} -> {fmt_money(it.new_total)}", nid

    payload = [(k, (fmt_money(it.new_total) if k == "DECTREATPROCHOSCOST" else v)) for k, v in fields]
    resp = http("POST", f"{BASE_URL}/smc/DecreeTreatmentProcedure/Edit", data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": page_url,
                         "X-Requested-With": None}, allow_redirects=False)
    loc = resp.headers.get("Location", "")
    if resp.status_code in (301, 302, 303) and "DecreeTreatmentProcedure/Create" in loc:
        return True, "posted (302 back to bill page)", nid
    snippet = re.sub(r"\s+", " ", BeautifulSoup(resp.text, "html.parser").get_text(" "))[:160]
    return False, f"POST not accepted: HTTP {resp.status_code} {loc} {snippet}", nid


_FULL_VERIFIED = [0]          # how many bills this session already got the full-page verification


def read_edit_form_values(decree: str, rid: str, pid: str):
    """Re-open the Edit dialog of one line (cheap) -> (cost, qty) as saved on the site, or None."""
    r = http("GET", f"{BASE_URL}/smc/DecreeTreatmentProcedure/Edit", params={"id": pid},
             headers={"Referer": bill_page_url(decree, rid), "Accept": "*/*"})
    if r.status_code != 200:
        return None
    fields = parse_edit_form(r.text)
    if not fields:
        return None
    fd = {}
    for k, v in fields:
        fd.setdefault(k, v)
    if fd.get("DECTREATPROCID") != pid or fd.get("DECREEID") != decree:
        return None
    return _to_float(fd.get("DECTREATPROCHOSCOST")), _to_float(fd.get("DRUGUNITS"))


def process_bill(decree: str, rid: str, items: List[Item]) -> None:
    t0 = time.time()
    counts = defaultdict(int)
    bill = {c: "" for c in BILL_COLS}
    bill.update({"Decree_Number": decree, "Bill_No": rid, "Excel_Items": len(items),
                 "Run_Window": WINDOW_LABEL, "Session_ID": SESSION_ID})

    def finish(result: str):
        bill["Bill_Result"] = result
        bill["Repriced_OK"] = counts[S_OK] + counts[S_DRY]
        bill["Already_At_New"] = counts[S_ALREADY]
        bill["Price_Mismatch"] = counts[S_MISMATCH]
        bill["Not_Found"] = counts[S_NOT_FOUND]
        bill["Ambiguous"] = counts[S_AMBIGUOUS]
        bill["Failed_Or_Unverified"] = counts[S_FAILED] + counts[S_UNVERIFIED]
        bill["Seconds"] = round(time.time() - t0, 1)
        bill["Timestamp"] = now_ts()
        emit_bill(bill)
        log(f"Bill {rid} (decree {decree}) → {result}  "
            f"[ok {bill['Repriced_OK']}, already {bill['Already_At_New']}, mismatch {bill['Price_Mismatch']}, "
            f"not found {bill['Not_Found']}, ambiguous {bill['Ambiguous']}, failed {bill['Failed_Or_Unverified']}]")

    def fail_all(status: str, detail: str, result: Optional[str] = None):
        for it in items:
            emit_item(item_row(it, status, detail))
            counts[status] += 1
        finish(result or status)

    # 1) bill list (info + existence)
    info = fetch_bill_list_info(decree, rid)
    if info:
        bill["Bill_List_Status"] = info["status_text"]
        bill["Bill_Position_In_List"] = info["pos"]
        if not info["found"]:
            fail_all(S_BILL_NOT_FOUND, f"Bill {rid} is not in decree {decree}'s bill list ({info['n']} bill(s) listed)")
            return

    # 2) bill page
    try:
        before = fetch_bill_page(decree, rid)
    except Exception as e:
        fail_all(S_BILL_ERROR, f"Could not open the bill page: {e}")
        return
    if not before:
        fail_all(S_BILL_NOT_EDITABLE, "Bill page shows no editable lines")
        return
    bill["Site_Lines_Total_Before"] = round(sum(s.cost for s in before if s.cost == s.cost), 2)

    # 3) match
    matches, learn_pairs = match_items(items, before, load_learned())
    to_edit = [m for m in matches if m.outcome == O_EDIT]

    # 4) edits
    results: Dict[int, Tuple[str, str, str]] = {}     # id(item) -> (status, detail, site_nid)
    edited: List[Match] = []
    for m in matches:
        it = m.item
        if m.outcome == O_ALREADY:
            results[id(it)] = (S_ALREADY, f"Site cost already {fmt_money(m.site.cost)} = Qty x New. {m.note}".strip(), "")
        elif m.outcome == O_MISMATCH:
            results[id(it)] = (S_MISMATCH, f"Expected line cost {fmt_money(it.cur_total)} but site differs. {m.note}", "")
        elif m.outcome == O_AMBIG:
            results[id(it)] = (S_AMBIGUOUS, m.note, "")
        elif m.outcome == O_NOTFOUND:
            results[id(it)] = (S_NOT_FOUND, m.note, "")

    for m in to_edit:
        it = m.item
        try:
            ok, detail, nid = reprice_line(decree, rid, m)
        except Exception as e:
            ok, detail, nid = False, f"{type(e).__name__}: {e}", ""
        if not ok:
            results[id(it)] = (S_FAILED, detail, nid)
        elif DRY_RUN:
            results[id(it)] = (S_DRY, detail, nid)
        else:
            results[id(it)] = ("POSTED", detail, nid)
            edited.append(m)

    # 5) verify
    after_map: Dict[str, SiteRow] = {}
    after_total = None
    unexpected: List[str] = []
    fast_ok = False
    use_full = FULL_VERIFY or _FULL_VERIFIED[0] < FULL_VERIFY_FIRST_BILLS
    if edited and not use_full:
        try:
            fast_after = {}
            for m in edited:
                got = read_edit_form_values(decree, rid, m.site.pid)
                if got is None or got[0] is None or got[1] is None:
                    raise RuntimeError(f"edit form of line {m.site.pid} unreadable")
                if not money_eq(got[0], m.item.new_total) or int(got[1]) != m.item.qty:
                    raise RuntimeError(f"line {m.site.pid} shows cost {got[0]} qty {got[1]}, expected {m.item.new_total} x{m.item.qty}")
                fast_after[m.site.pid] = got[0]
            fast_ok = True
        except Exception as e:
            log(f"Fast verify did not pass ({e}) - falling back to the full bill reload")
    if edited and fast_ok:
        edited_ok_ids = set()
        for m in edited:
            it, s = m.item, m.site
            nid = results[id(it)][2]
            results[id(it)] = (S_OK, f"Cost {fmt_money(s.cost)} -> {fmt_money(fast_after[s.pid])} verified on the line's Edit form (fast verify). "
                               f"{results[id(it)][1]}" + (f" [{m.note}]" if m.method == "NAME_FORCED" else ""), nid)
            edited_ok_ids.add(id(it))
            after_map[s.pid] = SiteRow(s.pid, s.name, s.qty_text, fast_after[s.pid], s.date)
        exp_delta = round(sum(m.item.new_total - m.site.cost for m in edited), 2)
        after_total = round(bill["Site_Lines_Total_Before"] + exp_delta, 2)
        bill["Expected_Delta"], bill["Actual_Delta"] = exp_delta, "fast verify (bill not reloaded)"
    elif edited:
        _FULL_VERIFIED[0] += 1
        try:
            after = fetch_bill_page(decree, rid)
            after_map = {s.pid: s for s in after}
            after_total = round(sum(s.cost for s in after if s.cost == s.cost), 2)
        except Exception as e:
            for m in edited:
                results[id(m.item)] = (S_UNVERIFIED, f"Posted but the bill could not be re-read: {e}",
                                       results[id(m.item)][2])
            edited_ok_ids = set()
        else:
            edited_ok_ids = set()
            edited_pids = {m.site.pid for m in edited}
            for m in edited:
                it, s = m.item, m.site
                a = after_map.get(s.pid)
                nid = results[id(it)][2]
                if a is not None and money_eq(a.cost, it.new_total) and a.qty == s.qty and a.date == s.date:
                    results[id(it)] = (S_OK, f"Cost {fmt_money(s.cost)} -> {fmt_money(a.cost)} verified on the bill. "
                                       f"{results[id(it)][1]}" + (f" [{m.note}]" if m.method == "NAME_FORCED" else ""), nid)
                    edited_ok_ids.add(id(it))
                else:
                    got = "line missing" if a is None else f"cost={fmt_money(a.cost)} qty={a.qty_text} date={a.date}"
                    results[id(it)] = (S_UNVERIFIED, f"Posted but the bill shows: {got} "
                                       f"(expected cost {fmt_money(it.new_total)})", nid)
            # nothing else may have changed
            for s in before:
                if s.pid in edited_pids:
                    continue
                a = after_map.get(s.pid)
                if a is None:
                    unexpected.append(f"{s.pid} {s.name}: line disappeared")
                elif not (money_eq(a.cost, s.cost) and a.qty_text == s.qty_text and a.date == s.date):
                    unexpected.append(f"{s.pid} {s.name}: {fmt_money(s.cost)}/{s.qty_text}/{s.date} -> "
                                      f"{fmt_money(a.cost)}/{a.qty_text}/{a.date}")
            for pid in after_map.keys() - {s.pid for s in before}:
                unexpected.append(f"{pid} {after_map[pid].name}: new line appeared")
            exp_delta = round(sum(m.item.new_total - m.site.cost for m in edited if id(m.item) in edited_ok_ids), 2)
            act_delta = round(after_total - bill["Site_Lines_Total_Before"], 2)
            bill["Expected_Delta"], bill["Actual_Delta"] = exp_delta, act_delta
            if abs(exp_delta - act_delta) > 0.01 and not unexpected:
                unexpected.append(f"bill total changed by {act_delta} but edits explain {exp_delta}")
    bill["Site_Lines_Total_After"] = after_total if after_total is not None else bill["Site_Lines_Total_Before"]
    bill["Unexpected_Changes"] = " | ".join(unexpected[:10])

    # 6) emit item rows (original Excel order)
    for m in matches:
        it = m.item
        status, detail, nid = results[id(it)]
        cost_after = ""
        if m.site is not None:
            if status == S_OK:
                cost_after = after_map[m.site.pid].cost
            elif status in (S_ALREADY, S_MISMATCH, S_FAILED, S_DRY):
                cost_after = m.site.cost
            elif status == S_UNVERIFIED and m.site.pid in after_map:
                cost_after = after_map[m.site.pid].cost
        emit_item(item_row(it, status, detail, m, cost_after=cost_after, site_nid=nid))
        counts[status] += 1

    learn_ok = [p for p in learn_pairs]
    if learn_ok and not unexpected:
        save_learned(learn_ok)

    problems = sum(counts[x] for x in (S_MISMATCH, S_NOT_FOUND, S_AMBIGUOUS, S_FAILED, S_UNVERIFIED))
    if unexpected:
        finish("CHECK_UNEXPECTED_CHANGES")
    elif problems:
        finish("HAS_ISSUES")
    else:
        finish("ALL_OK" if not DRY_RUN else "DRY_RUN_ALL_OK")


def run_learn(my_keys, bills):
    """READ-ONLY pass: opens each bill, matches only by date+qty+price, and remembers which
    site line name belongs to which SMC code whenever that is 100% unambiguous.
    Nothing is edited. Run it (all sessions) BEFORE the real run."""
    n_pairs = 0
    for n, key in enumerate(my_keys, 1):
        decree, rid = key
        try:
            site = fetch_bill_page(decree, rid)
            _, pairs = match_items(bills[key], site, {})
            save_learned(pairs)
            n_pairs += len(pairs)
            log(f"[learn {n}/{len(my_keys)}] bill {rid}: {len(pairs)} unambiguous code->name pair(s)")
        except Exception as e:
            log(f"[learn {n}/{len(my_keys)}] bill {rid}: skipped ({e})")
    log(f"Learn pass finished: {n_pairs} pair(s) recorded. Nothing was changed on the site.")


# ─────────────────────────────────────────────────────────────────────────────
# WORKBOOKS
# ─────────────────────────────────────────────────────────────────────────────

class FileLock:
    """Cross-process lock using an exclusively-created lock file."""

    def __init__(self, path: str, timeout: float = 1800.0, stale_after: float = 900.0):
        self.path, self.timeout, self.stale_after = path, timeout, stale_after

    def __enter__(self):
        start = time.time()
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > self.stale_after:
                        os.remove(self.path)
                        continue
                except OSError:
                    pass
                if time.time() - start > self.timeout:
                    raise TimeoutError(f"Could not get lock {self.path} within {self.timeout}s")
                time.sleep(0.5 + random.random())

    def __exit__(self, *exc):
        try:
            os.remove(self.path)
        except OSError:
            pass
        return False


_STATUS_FILL = {S_OK: "C6EFCE", S_ALREADY: "DDEBF7", S_DRY: "E2EFDA", S_MISMATCH: "FFEB9C",
                S_AMBIGUOUS: "FFEB9C", S_NOT_FOUND: "FFC7CE", S_FAILED: "FFC7CE", S_UNVERIFIED: "FFC7CE",
                S_BILL_NOT_FOUND: "FFC7CE", S_BILL_NOT_EDITABLE: "FFC7CE", S_BILL_ERROR: "FFC7CE",
                S_INVALID: "FFC7CE", "ALL_OK": "C6EFCE", "HAS_ISSUES": "FFEB9C",
                "CHECK_UNEXPECTED_CHANGES": "FFC7CE", "DRY_RUN_ALL_OK": "E2EFDA"}


def write_workbook(path: str, sheets: "OrderedDict[str, Tuple[pd.DataFrame, str]]"):
    from openpyxl.styles import Font, PatternFill, Alignment
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, (df, color) in sheets.items():
            df.to_excel(writer, sheet_name=name[:31], index=False)
            ws = writer.sheets[name[:31]]
            for cell in ws[1]:
                cell.font = Font(bold=True)
                cell.fill = PatternFill("solid", start_color=color, end_color=color)
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.freeze_panes = "A2"
            if ws.max_row > 1:
                ws.auto_filter.ref = ws.dimensions
            for col in ws.columns:
                head = str(col[0].value or "")
                sample = col[1:400]
                longest = max([len(str(c.value)) for c in sample if c.value is not None] + [len(head)])
                ws.column_dimensions[col[0].column_letter].width = min(longest + 2, 70)
            for ci, cell in enumerate(ws[1], 1):
                if str(cell.value) in ("Status", "Final_Status", "Bill_Result"):
                    for row in ws.iter_rows(min_row=2, min_col=ci, max_col=ci):
                        c = row[0]
                        fill = _STATUS_FILL.get(str(c.value))
                        if fill:
                            c.fill = PatternFill("solid", start_color=fill, end_color=fill)


def _frame(rows: List[Dict], cols: List[str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)


def write_session_workbook():
    if not (_RUN_ITEMS or _RUN_BILLS):
        return
    issues = [r for r in _RUN_ITEMS if r["Status"] not in OK_STATUSES and r["Status"] != S_DRY]
    try:
        write_workbook(SESSION_XLSX, OrderedDict([
            ("Items", (_frame(_RUN_ITEMS, ITEM_COLS), "BDD7EE")),
            ("Issues", (_frame(issues, ITEM_COLS), "FFC7CE")),
            ("Bills", (_frame(_RUN_BILLS, BILL_COLS), "C6EFCE")),
        ]))
        log(f"Session report → {SESSION_XLSX}")
    except Exception as e:
        log(f"Could not write session workbook ({e}); the journal still has everything: {SESSION_JOURNAL}")


def read_all_journals() -> Tuple[List[Dict], List[Dict]]:
    items, bills = [], []
    seen_i, seen_b = set(), set()
    for name in sorted(os.listdir(SESSIONS_DIR)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(SESSIONS_DIR, name), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = rec.pop("kind", "")
                if kind == "item":
                    k = (rec.get("Session_ID"), rec.get("Excel_Row"), rec.get("Timestamp"))
                    if k not in seen_i:
                        seen_i.add(k)
                        items.append(rec)
                elif kind == "bill":
                    k = (rec.get("Session_ID"), rec.get("Decree_Number"), rec.get("Bill_No"), rec.get("Timestamp"))
                    if k not in seen_b:
                        seen_b.add(k)
                        bills.append(rec)
    return items, bills


def _final_status(attempts: List[Dict]) -> Dict:
    attempts = sorted(attempts, key=lambda r: str(r.get("Timestamp", "")))
    last = dict(attempts[-1])
    last["Attempts"] = len(attempts)
    if last["Status"] == S_ALREADY and any(a["Status"] == S_OK for a in attempts):
        last["Status"] = S_OK
        last["Detail"] = "Repriced in an earlier attempt; later attempt confirmed it is at the new price. " + str(last["Detail"])
    last["Final_Status"] = last.pop("Status")
    return last


def merge_reports(excel_path: Optional[str] = None):
    """(Re)build today's master workbook from all journals. Safe to run any time, any number of times."""
    items, bills = read_all_journals()
    log(f"Journals contain {len(items)} item attempt(s) and {len(bills)} bill attempt(s).")
    if not items and not bills:
        log("Nothing to merge.")
        return

    by_row: Dict[int, List[Dict]] = defaultdict(list)
    for r in items:
        by_row[int(r["Excel_Row"])].append(r)
    final_cols = ["Excel_Row", "Final_Status"] + [c for c in ITEM_COLS if c not in ("Excel_Row", "Status")] + ["Attempts"]
    finals = [_final_status(v) for _, v in sorted(by_row.items())]

    # Excel coverage
    summary: List[Dict] = []
    path = excel_path or (EXCEL_PATH if os.path.isfile(EXCEL_PATH) else "")
    unprocessed_rows: List[Dict] = []
    if path:
        try:
            all_items, invalid = load_excel(path)
            known = set(by_row.keys())
            for inv in invalid:
                if inv["Excel_Row"] not in known:
                    finals.append({"Excel_Row": inv["Excel_Row"], "Final_Status": S_INVALID,
                                   "Decree_Number": inv["Decree_Number"], "Bill_No": inv["Bill_No"],
                                   "Item_Code": inv["Item_Code"], "Item_Name_Excel": inv["Item_Name_Excel"],
                                   "Detail": inv["Detail"], "Attempts": 0, "Timestamp": now_ts()})
                    known.add(inv["Excel_Row"])
            for it in all_items:
                if it.row_no not in known:
                    unprocessed_rows.append({"Excel_Row": it.row_no, "Decree_Number": it.decree, "Bill_No": it.bill,
                                             "Item_Code": it.code, "Item_Name_Excel": it.name})
            summary.append({"Metric": "Rows in Excel (valid + invalid)", "Value": len(all_items) + len(invalid)})
            summary.append({"Metric": "Excel rows with NO result yet (not processed)", "Value": len(unprocessed_rows)})
        except SystemExit:
            pass
        except Exception as e:
            summary.append({"Metric": f"Excel coverage check skipped ({e})", "Value": ""})

    finals.sort(key=lambda r: int(r["Excel_Row"]))
    final_df = _frame(finals, final_cols)
    counts = final_df["Final_Status"].value_counts().to_dict() if len(final_df) else {}
    for st, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        summary.append({"Metric": f"Final status: {st}", "Value": n})
    ok_n = sum(n for st, n in counts.items() if st in OK_STATUSES)
    summary.append({"Metric": "Rows fully OK (repriced or already at new price)", "Value": ok_n})
    summary.append({"Metric": "Rows needing attention", "Value": int(sum(counts.values()) - ok_n)})
    summary.append({"Metric": "Report built", "Value": now_ts()})

    issues_df = final_df[~final_df["Final_Status"].isin(OK_STATUSES | {S_DRY})] if len(final_df) else final_df
    if unprocessed_rows:
        issues_df = pd.concat([issues_df, pd.DataFrame(unprocessed_rows).assign(Final_Status="NOT_PROCESSED_YET")],
                              ignore_index=True)

    # latest attempt per bill
    latest_bill: Dict[Tuple, Dict] = {}
    for b in sorted(bills, key=lambda r: str(r.get("Timestamp", ""))):
        latest_bill[(b["Decree_Number"], b["Bill_No"])] = b
    bills_df = _frame(list(latest_bill.values()), BILL_COLS)

    learned_rows = []
    try:
        votes: Dict[Tuple, Dict] = {}
        with open(LEARNED_FILE, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                k = (str(rec["code"]), rec["name_key"])
                v = votes.setdefault(k, {"Item_Code": str(rec["code"]), "Site_Name": rec.get("site_name", ""),
                                         "Excel_Name": rec.get("excel_name", ""), "bills": set()})
                v["bills"].add(rec["bill"])
        for v in votes.values():
            learned_rows.append({"Item_Code": v["Item_Code"], "Site_Name": v["Site_Name"],
                                 "Excel_Name": v["Excel_Name"], "Agreeing_Bills": len(v["bills"]),
                                 "Trusted": "yes" if len(v["bills"]) >= LEARN_MIN_VOTES else "no (needs more bills)"})
        learned_rows.sort(key=lambda r: (r["Item_Code"], -r["Agreeing_Bills"]))
    except OSError:
        pass

    sheets = OrderedDict([
        ("Summary", (pd.DataFrame(summary), "BDD7EE")),
        ("Final_Status", (final_df, "C6EFCE")),
        ("Issues", (issues_df, "FFC7CE")),
        ("Bills", (bills_df, "FFEB9C")),
        ("All_Attempts", (_frame(sorted(items, key=lambda r: (int(r["Excel_Row"]), str(r.get("Timestamp", "")))), ITEM_COLS), "D9D9D9")),
        ("Learned_Code_Names", (pd.DataFrame(learned_rows, columns=["Item_Code", "Site_Name", "Excel_Name", "Agreeing_Bills", "Trusted"]), "E4DFEC")),
    ])
    with FileLock(MASTER_LOCK):
        tmp = os.path.join(RUN_DIR, f"~tmp_{os.getpid()}_{os.path.basename(MASTER_XLSX)}")
        write_workbook(tmp, sheets)
        try:
            os.replace(tmp, MASTER_XLSX)
        except PermissionError as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise PermissionError(f"{MASTER_XLSX} is open in Excel — close it and run:  python SMC_Reprice.py merge  ({e})")
    log(f"Report → {MASTER_XLSX}")
    for row in summary:
        log(f"   {row['Metric']}: {row['Value']}")


# ─────────────────────────────────────────────────────────────────────────────
# RETRY FILTER
# ─────────────────────────────────────────────────────────────────────────────

def unfinished_bill_keys(report_path: str) -> set:
    """Bills that have at least one Excel row whose Final_Status is not OK, in an existing report."""
    if not os.path.isfile(report_path):
        die(f"Report to retry from was not found: {report_path}  (run 'merge' first)")
    df = pd.read_excel(report_path, sheet_name="Final_Status", dtype=str, keep_default_na=False)
    bad = df[~df["Final_Status"].isin(OK_STATUSES)]
    return {(r["Decree_Number"], r["Bill_No"]) for _, r in bad.iterrows() if r["Decree_Number"] and r["Bill_No"]}


def done_bill_keys(retry_issues: bool = False) -> set:
    """Bills that already have a finished result in the journals (so a restart - e.g. with more
    sessions - never touches them again).  Finished = ALL_OK, HAS_ISSUES or CHECK_UNEXPECTED_CHANGES;
    with retry_issues only ALL_OK counts as finished (everything else is processed again).
    Real runs look in EVERY  Repricing_<dd-mm-YYYY>  folder; dry runs only in their own folder."""
    finished = {"ALL_OK"} if retry_issues else {"ALL_OK", "HAS_ISSUES", "CHECK_UNEXPECTED_CHANGES"}
    if DRY_RUN:
        finished = {"DRY_RUN_ALL_OK"} if retry_issues else {"DRY_RUN_ALL_OK", "HAS_ISSUES"}
        dirs = [SESSIONS_DIR]
    else:
        dirs = []
        try:
            for d in sorted(os.listdir(BASE_DIR)):
                if re.fullmatch(r"Repricing_\d{2}-\d{2}-\d{4}", d):          # dry-run folders are not matched
                    dirs.append(os.path.join(BASE_DIR, d, "Session_Reports"))
        except OSError:
            pass
    done = set()
    for sdir in dirs:
        if not os.path.isdir(sdir):
            continue
        for name in os.listdir(sdir):
            if not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(sdir, name), "r", encoding="utf-8") as f:
                    for line in f:
                        if '"kind": "bill"' not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if rec.get("Bill_Result") in finished:
                            done.add((str(rec.get("Decree_Number")), str(rec.get("Bill_No"))))
            except OSError:
                pass
    return done


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    global DRY_RUN, EXCEL_PATH, MASTER_XLSX, MASTER_LOCK
    ap = argparse.ArgumentParser(description="SMC lab re-pricing from Excel")
    ap.add_argument("mode", nargs="?", default="run", choices=["run", "learn", "merge"])
    ap.add_argument("--excel", help="input Excel (default: EXCEL_PATH in the CONFIG block)")
    ap.add_argument("--shard", type=int, help="this session's number, 1..--of")
    ap.add_argument("--of", dest="parts", type=int, help="total number of parallel sessions")
    ap.add_argument("--dry-run", action="store_true", help="match + check edit dialogs, change NOTHING")
    ap.add_argument("--limit-bills", type=int, default=0, help="only the first N bills of this session (smoke test)")
    ap.add_argument("--only-unfinished", action="store_true",
                    help="only bills that are not fully OK in today's report (or --retry-from)")
    ap.add_argument("--retry-from", help="report workbook to take the unfinished bills from")
    ap.add_argument("--retry-issues", action="store_true",
                    help="with --skip-done: bills that ended HAS_ISSUES (or failed to open) are processed again; only ALL_OK bills are skipped")
    ap.add_argument("--skip-done", action="store_true",
                    help="skip bills that already have a finished result in the journals (resume after a restart)")
    ap.add_argument("--full-verify", action="store_true",
                    help="verify every edited bill by reloading the whole bill page (slow, original behaviour)")
    ap.add_argument("--no-merge", action="store_true", help="don't rebuild the daily report at the end (launcher does it)")
    args = ap.parse_args()

    if bool(args.shard) != bool(args.parts):
        die("--shard and --of must be given together")
    if args.shard and not (1 <= args.shard <= args.parts):
        die("--shard must be between 1 and --of")
    if args.excel:
        EXCEL_PATH = args.excel
    DRY_RUN = DRY_RUN or args.dry_run
    global FULL_VERIFY
    FULL_VERIFY = FULL_VERIFY or args.full_verify

    init_session(args.shard, args.parts, DRY_RUN)

    if args.mode == "merge":
        merge_reports(EXCEL_PATH if os.path.isfile(EXCEL_PATH) else None)
        return

    log(f"Session {SESSION_ID}   |   mode: {args.mode}   |   dry-run: {DRY_RUN}")
    log(f"Excel: {EXCEL_PATH}")
    all_items, invalid = load_excel(EXCEL_PATH)
    bills = group_bills(all_items)
    log(f"Excel: {len(all_items)} valid row(s) in {len(bills)} bill(s); {len(invalid)} unusable row(s).")

    if args.only_unfinished or args.retry_from:
        rep = args.retry_from or MASTER_XLSX
        keep = unfinished_bill_keys(rep)
        bills = OrderedDict((k, v) for k, v in bills.items() if k in keep)
        log(f"Retry filter ({rep}): {len(bills)} bill(s) not fully OK.")

    if args.skip_done and args.mode in ("run", "learn"):
        done = done_bill_keys(args.retry_issues)
        before = len(bills)
        bills = OrderedDict((k, v) for k, v in bills.items() if k not in done)
        log(f"Skip-done: {before - len(bills)} bill(s) already finished earlier are skipped; {len(bills)} left to do.")

    shard_of = assign_shards(bills, args.parts) if args.parts else {}
    my_keys = [k for k in bills if (not args.parts or shard_of[k] == args.shard)]
    if args.limit_bills > 0:
        my_keys = my_keys[:args.limit_bills]
    n_items = sum(len(bills[k]) for k in my_keys)
    log(f"This session: {len(my_keys)} bill(s), {n_items} item row(s).")

    if args.mode == "learn":
        if my_keys:
            if not login():
                die("Login failed — aborting.")
            run_learn(my_keys, bills)
        return

    # unusable Excel rows are recorded once, by session 1 (or the single session)
    if not args.shard or args.shard == 1:
        for inv in invalid:
            emit_item({**{c: "" for c in ITEM_COLS}, "Excel_Row": inv["Excel_Row"],
                       "Decree_Number": inv["Decree_Number"], "Bill_No": inv["Bill_No"],
                       "Item_Code": inv["Item_Code"], "Item_Name_Excel": inv["Item_Name_Excel"],
                       "Status": S_INVALID, "Detail": inv["Detail"], "Timestamp": now_ts(),
                       "Run_Window": WINDOW_LABEL, "Session_ID": SESSION_ID})

    if not my_keys:
        log("Nothing to do for this session.")
    else:
        if not login():
            die("Login failed — aborting.")

    try:
        for n, key in enumerate(my_keys, 1):
            decree, rid = key
            print(f"\n{'=' * 60}\nBill {n}/{len(my_keys)}   [{WINDOW_LABEL}]   decree={decree}  bill={rid}\n{'=' * 60}", flush=True)
            try:
                process_bill(decree, rid, bills[key])
            except Exception as ex:               # one bad bill never stops the session
                log(f"Unhandled error for {decree}/{rid}: {type(ex).__name__}: {ex}")
                done_rows = {r["Excel_Row"] for r in _RUN_ITEMS if r["Decree_Number"] == decree and r["Bill_No"] == rid}
                for it in bills[key]:
                    if it.row_no not in done_rows:
                        emit_item(item_row(it, S_BILL_ERROR, f"Unhandled error: {type(ex).__name__}: {ex}"))
    finally:
        by_status = defaultdict(int)
        for r in _RUN_ITEMS:
            by_status[r["Status"]] += 1
        print(f"\n{'=' * 60}\nSUMMARY [{WINDOW_LABEL}]: {len(_RUN_BILLS)} bill(s), {len(_RUN_ITEMS)} item row(s)", flush=True)
        for st, c in sorted(by_status.items(), key=lambda kv: -kv[1]):
            print(f"   {st}: {c}")
        write_session_workbook()
        if not args.no_merge:
            try:
                merge_reports(EXCEL_PATH if os.path.isfile(EXCEL_PATH) else None)
            except Exception as e:
                log(f"⚠ Daily report NOT updated: {e}")
                log("  Nothing is lost — fix the cause, then run:  python SMC_Reprice.py merge")
        print("=" * 60, flush=True)


if __name__ == "__main__":
    main()