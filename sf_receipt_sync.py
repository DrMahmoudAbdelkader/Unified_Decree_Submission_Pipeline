# -*- coding: utf-8 -*-
"""
sf_receipt_sync.py — DASHBOARD-driven daily feed of the line-level State-fund ledger.

Why: the ledger (audit_sf_service_lines) used to be fed only from dispensed-items exports that somebody had to produce.
This script reads the new receipts straight from the SMC dashboard, the same way it is done by hand:

    dashboard card  P (pending, not yet sent)  [+ R01 returned to the hospital]
        -> decree number + national id of every row                     (DashbaordDetailedDrillDown, 50 rows / page)
        -> the decree's receipt list: receipt id, status, TOTAL VALUE   (POST HospDecreeReceipts/GetHospitalDecreeReceipts)
        -> only when needed: the receipt page with its item rows        (HospDecreeReceipts/Details/<receipt id>)
    item rows -> same columns as the export (ID_Number, Decree_Number, Receipt_ID, Item_Name, Quantity, Unit, Price,
                 Dispensing_Date, Notes) -> the SAME allocation / key / hash code as sf_ledger_incremental.py -> audit_sf_service_lines

The rule for every receipt (registry table audit_sf_receipts)
    never seen, and the ledger has no lines for it ........ NEW        -> read its items, store the lines
    never seen, ledger already has it, same total ......... SEEDED     -> nothing to read (it came with the old exports)
    seen before, same total ................................ SAME       -> ignored (status change only is logged)
    seen before, DIFFERENT total ........................... EDITED     -> read the items again; lines are reconciled:
                                                                          new items added, changed items updated, items that are
                                                                          gone from the receipt are marked removed (kept for audit)
    seen before, gone from its decree's receipt list ....... REMOVED    -> its lines are marked removed
    marked removed before, back in the list ................ REAPPEARED -> read again
Because the state is kept in the database, a run that stops half way simply continues on the next run (nothing to resume by hand).

Parallel sessions (--phase): plan (ONE session: reads the cards + receipt lists, compares with the database, finds the decrees that really need a look)
  -> work x N (parallel sessions, each logs in with the same account and investigates ITS batch only)  -> finalize (verify dashboard == ledger, ONE log row).
  A receipt whose number, decree AND value already match the database is never opened again; a decree whose card row did not change is not even listed again.
  --phase all (default) does all three in one process.

Two SMC sites (v5):  --site new (default) reads the current dashboard, --site old reads the older dashboard with its OWN account.
  new : SMC_RECEIPTS_USERNAME / SMC_RECEIPTS_PASSWORD (or SMC_DASHBOARD_*, or SMC_USERNAME_3 / SMC_PASSWORD_3),  SMC_BASE_URL
  old : SMC_OLD_USERNAME / SMC_OLD_PASSWORD  (never falls back to the new account),  SMC_OLD_BASE_URL (if the old site has another address),
        SMC_OLD_HOSPITAL_ID / SMC_OLD_HOSPITAL_TYPES (optional, default = the new site's values)
Every line stored by a run is tagged source_site = new | old (the delivered data stays 'baseline').
Every non-dry run writes ONE audit_sf_ingest_log row (also when nothing changed), one audit_sf_ingest_actions row per receipt that was added / changed /
removed / back-filled, and verifies the dashboard totals against the ledger (verified / verify_diff / cards)  -> «مراقبة المزامنة اليومية» tab.
--reconcile: follows EVERY dashboard tab (A01 A02 A0 PAID P R01), re-checks every decree and adds receipts the loaded data never had (action 'backfill').

Needs: sf_ledger_incremental.py + sf_sync_audit.py + sf_service_ledger.py in the same folder, requests, beautifulsoup4, pandas.
       claims-audit-migration-v4.sql, -v5-sync-monitor.sql and -v5b-two-sites.sql applied once.
Env:   SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY         (not needed with --store local)
       SMC_BASE_URL (default https://smc.smcegy.com), SMC_HOSPITAL_ID (default 102233), SMC_HOSPITAL_TYPES (default 1)

Examples
  python sf_receipt_sync.py --plan-only                     # which decrees / receipts WOULD be read, nothing fetched beyond the lists
  python sf_receipt_sync.py --dry-run --report actions.csv  # reads everything, shows the line diff, writes nothing
  python sf_receipt_sync.py                                  # the daily run
  python sf_receipt_sync.py --deep                           # ignore the decree-level shortcut (weekly safety net; also automatic every 7 days)
  python sf_receipt_sync.py --cards P,R01,A02                # also follow other cards
  python sf_receipt_sync.py --site old                       # the older dashboard (own credentials)
  python sf_receipt_sync.py --site new --reconcile           # every tab vs the ledger; adds receipts missing from the loaded data
"""
import argparse, datetime as dt, glob, hashlib, json, math, os, random, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import pandas as pd
import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sf_sync_audit as audit              # audit trail + verification
import sf_ledger_incremental as L          # load_lines / build_pieces / MemoryStore / SupabaseStore (same allocation rules as the ledger)

BASE_URL_DEFAULT = 'https://smc.smcegy.com'
FINAL_STATUSES = {'M1'}            # receipts in these statuses are no longer followed by the "departed" sweep (override: --final-statuses)
ALL_CARDS = ['A01', 'A02', 'A0', 'PAID', 'P', 'R01']      # every tab of the dashboard (used by --reconcile)
DATE_FROM_DEFAULT = {'new': '2026-01-09', 'old': '0001-11-09'}      # exactly what the dashboard itself sends (HAR): new = start of the new hospital, old = "since ever"
SITE_DEFAULTS = {'new': ('102233', '1'), 'old': ('101813', '42')}   # (HospitalID, HospitalTypes) of the two dashboards - same host, different hospital entry
CARD_RE = re.compile(r'^(P|R\d+|A\d+)$')                            # cards that hold receipts which can still be edited: unclaimed, returned, any review stage
DEFAULT_CARDS = 'P,R01,A01,A02'
EXPORT_COLS = ['ID_Number', 'Decree_Number', 'Receipt_ID', 'Item_Name', 'Quantity', 'Unit', 'Price', 'Dispensing_Date', 'Notes']
ROW_COLS = EXPORT_COLS + ['Date_Raw']       # Date_Raw: the unreadable date text of a line whose date was replaced by the receipt's registration date (see investigate)
EXTRA_SESSION_FACTORY = None                # tests: callable returning a fake SMC for the extra planning sessions

_AR = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789')


# ═════════════════════════════ small helpers ═════════════════════════════
def nd(s):
    """Arabic-Indic / Persian digits -> latin; non-breaking spaces -> space."""
    return (s or '').translate(_AR).replace('\xa0', ' ')

def num(s):
    m = re.search(r'-?\d+(?:\.\d+)?', nd(str(s)).replace(',', ''))
    return float(m.group()) if m else None

def digits(s):
    return re.sub(r'\D', '', nd(s or ''))

def txt(el):
    return re.sub(r'\s+', ' ', nd(el.get_text(' ', strip=True))).strip() if el is not None else ''

def ar(s):
    """for matching Arabic labels: digits normalised and the decorative kashida (ـ) removed (the receipt page writes 'بيــــان')."""
    return nd(s).replace('ـ', '')

def us_datetime(s):
    s = nd(s).strip()
    for f in ('%m/%d/%Y %I:%M:%S %p', '%m/%d/%Y %H:%M:%S', '%m/%d/%Y'):
        try: return dt.datetime.strptime(s, f).isoformat()
        except ValueError: pass
    return None

def cairo_today():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo('Africa/Cairo')).date()
    except Exception:
        return dt.date.today()

def chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n): yield seq[i:i + n]


# ═════════════════════════════ HTML parsers (tested on the real pages of the HAR) ═════════════════════════════
def parse_card_page(html):
    """DashbaordDetailedDrillDown page -> {'rows': [...], 'page': n, 'pages': n, 'total': n}
    row = decree, patient_name, patient_id (national id), decree_date, decree_value, invoice_value."""
    soup = BeautifulSoup(html, 'html.parser')
    text = nd(soup.get_text(' '))
    m = re.search(r'Page\s+(\d+)\s+of\s+(\d+)', text); t = re.search(r'Total:\s*(\d+)', text)
    rows = []
    for tr in soup.find_all('tr'):
        tds = tr.find_all('td')
        if len(tds) < 6 or tr.find('th'): continue
        v = [txt(td) for td in tds]
        dec = digits(v[0])
        if not dec: continue
        rows.append({'decree': dec, 'patient_name': v[1], 'patient_id': digits(v[2]), 'decree_date': v[3],
                     'decree_value': num(v[4]), 'invoice_value': num(v[5]),
                     'refs': sorted(set(re.findall(r'(?<![\d.])\d{6,10}(?![\d.])', str(tr))))})   # a bill number, wherever the row carries it
    return {'rows': rows, 'page': int(m.group(1)) if m else 1, 'pages': int(m.group(2)) if m else 1,
            'total': int(t.group(1)) if t else len(rows)}

def parse_card_summary(html):
    """DashboardDrillDown (summary) page -> (invoice count, cost) from the 'الإجمالي' row, or None."""
    soup = BeautifulSoup(html, 'html.parser')
    for tr in soup.find_all('tr'):
        ths = [txt(x) for x in tr.find_all('th')]
        if len(ths) >= 3 and 'الإجمالي' in ar(ths[0]):
            return int(num(ths[1]) or 0), num(ths[2])
    return None

def parse_dashboard_cards(html):
    """Dashboard page -> {flag: count} for every card that is a link (the dashboard only renders a link when the count is above zero)."""
    soup = BeautifulSoup(html, 'html.parser'); out = {}
    for a in soup.find_all('a', href=True):
        m = re.search(r'DashboardDrillDown\?.*?[?&]flag=([A-Za-z0-9]+)', a['href'].replace('&amp;', '&'))
        n = num(txt(a))
        if m and n is not None: out[m.group(1)] = int(n)
    return out

def parse_dashboard_figures(html):
    """Dashboard page -> the headline figures printed on it (same labels the module's bookmarklet reads):
    {'total_invoices', 'paid_count', 'paid_value', 'unpaid_count', 'unpaid_value'}; a figure that is not on the page is None."""
    text = re.sub(r'\s+', ' ', nd(BeautifulSoup(html, 'html.parser').get_text(' '))).replace('٬', ',').replace('٫', '.')
    def g(label):
        m = re.search(label + r'\s*([\d,]+(?:\.\d+)?)', text)
        return float(m.group(1).replace(',', '')) if m else None
    cnt = lambda v: None if v is None else int(v)
    return {'total_invoices': cnt(g('إجمالي عدد فواتير الجهة')), 'paid_count': cnt(g('عدد الفواتير المسددة')), 'paid_value': g('إجمالي قيمة الفواتير المسددة'),
            'unpaid_count': cnt(g('عدد الفواتير الغير مسددة')), 'unpaid_value': g('إجمالي قيمة الفواتير الغير مسددة')}

def parse_receipts_list(html):
    """POST GetHospitalDecreeReceipts -> list of receipts of the decree, or None when the table is missing
    (login page / error page: NEVER treat that as 'no receipts')."""
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.find('table', id='hospDecreeReceiptTblId')
    if table is None: return None
    out = []
    for tr in table.find_all('tr', class_='item'):
        def hid(cls):
            i = tr.find('input', class_=cls); return (i.get('value') or '').strip() if i else ''
        tds = tr.find_all('td')
        if len(tds) < 8: continue
        rid = digits(hid('ID')) or digits(txt(tds[0]))
        val = num(txt(tds[6]))
        if not rid or val is None: continue
        out.append({'receipt_id': rid, 'decree': digits(hid('DECREEID')), 'claim_id': hid('CLAIMID'), 'status': hid('STATUSID'),
                    'status_text': txt(tds[3]), 'registered_at': us_datetime(txt(tds[2])), 'value': val,
                    'claim_no': digits(txt(tds[7])), 'notes': txt(tds[4]), 'editable': bool(txt(tds[5]))})
    return out

def parse_receipt_details(html):
    """HospDecreeReceipts/Details/<id> -> header + item rows, or None when this is not a receipt page."""
    soup = BeautifulSoup(html, 'html.parser')
    text = re.sub(r'\s+', ' ', nd(soup.get_text(' ')))
    text = ar(text)
    m = re.search(r'فاتورة علاج رقم\s*(\d+)', text)
    if not m: return None
    h = {'receipt_no': m.group(1)}
    x = re.search(r'الرقم القومي\s*(\d{10,})', text); h['patient_id'] = x.group(1) if x else ''
    x = re.search(r'قرار وزاري رقم\s*(\d+)\s*بتاريخ\s*([\d\-/]+)\s*بمبلغ\s*([\d.]+)', text)
    h['decree'], h['decree_date'], h['decree_value'] = (x.group(1), x.group(2), float(x.group(3))) if x else ('', '', None)
    x = re.search(r'تاريخ الفاتورة\s*([\d\-/]+)', text); h['invoice_date'] = x.group(1) if x else ''
    x = re.search(r'الخصم \(%\)\s*([\d.]+)', text); h['discount'] = float(x.group(1)) if x else None
    items, total = [], None
    table = None
    for t in soup.find_all('table'):
        if any('بيان' in ar(txt(th)) for th in t.find_all('th')): table = t; break
    if table is None: table = next((t for t in soup.find_all('table') if t.find('td')), None)
    if table is not None:
        for tr in table.find_all('tr'):
            tds = tr.find_all('td')
            if tr.find('th'): continue
            if 'totalCls' in (tr.get('class') or []) or (tds and 'الاجمالي' in ar(txt(tr))):
                total = num(txt(tds[0])) if tds else None; continue
            if len(tds) < 5: continue
            price = num(txt(tds[0])); name = txt(tds[1])
            if price is None or not name: continue
            q = txt(tds[2]); qty = re.sub(r'[^\d.]', '', q) if re.search(r'\d', q) else '1'
            items.append({'Item_Name': name, 'Quantity': qty or '1', 'Unit': txt(tds[3]) or 'N/A', 'Price': price,
                          'Dispensing_Date': txt(tds[4]), 'Notes': txt(tds[5]) if len(tds) > 5 else ''})
    h['items'] = items; h['total'] = total
    return h


# ═════════════════════════════ SMC session (login, expired-session repair, retries) ═════════════════════════════
class FetchFailed(Exception):
    """A request could not be completed. Never interpreted as 'no data'; stops the run so the next run continues."""

_LOGIN_PATH = '/smc/home/index'
_UF = re.compile(r'name\s*=\s*["\']username["\']', re.I); _PF = re.compile(r'name\s*=\s*["\']password["\']', re.I)

def looks_logged_out(resp):
    from urllib.parse import urlparse
    try:
        p = urlparse(resp.url)
        if p.path.lower().rstrip('/') == _LOGIN_PATH or 'returnurl=' in (p.query or '').lower(): return True
        ct = (resp.headers.get('Content-Type') or '').lower()
        if 'html' in ct or not ct:
            head = resp.text[:300000]
            if _UF.search(head) and _PF.search(head): return True
    except Exception:
        pass
    return False

class SMC:
    def __init__(self, base, user, pwd, hospital_id, hospital_types, sleep=0.3, max_wait=900, http=None):
        self.base, self.user, self.pwd = base.rstrip('/'), user, pwd
        self.hid, self.htype, self.sleep, self.max_wait = str(hospital_id), str(hospital_types), sleep, max_wait
        self.http = http or requests.Session()
        self.http.headers.update({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                                  'X-Requested-With': 'XMLHttpRequest', 'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
                                  'Referer': f'{self.base}/smc/Home/Index', 'Origin': self.base})
        self.relogins = 0; self.requests_made = 0; self.dash_figures = {}

    def login(self):
        r = self.http.get(f'{self.base}/smc/Home/Index', timeout=30)
        if r.status_code != 200: return False
        tok = BeautifulSoup(r.text, 'html.parser').find('input', {'name': '__RequestVerificationToken'})
        data = {'username': self.user, 'password': self.pwd}
        if tok and tok.get('value'): data['__RequestVerificationToken'] = tok['value']
        r = self.http.post(f'{self.base}/smc/Home/Index', data=data, timeout=30, allow_redirects=True)
        return 'logout' in r.text.lower() or 'dashboard' in r.text.lower()

    def login_retry(self, attempts=5):
        for i in range(1, attempts + 1):
            try:
                if self.login(): return True
            except requests.RequestException as e:
                print(f'  login attempt {i} failed: {e}', flush=True)
            if i < attempts: time.sleep(random.uniform(10, 20))       # a refused login is retried after 10-20 s
        return False

    def request(self, method, path, **kw):
        url = path if path.startswith('http') else self.base + path
        kw.setdefault('timeout', 30)
        t0 = None; delay = 2; restores = 0; srv = 0
        while True:
            problem = ''
            try:
                self.requests_made += 1
                r = self.http.request(method, url, **kw)
            except requests.RequestException as e:
                r = None; problem = f'{type(e).__name__}: {str(e)[:100]}'
            if r is not None:
                out = looks_logged_out(r)
                if out or r.status_code in (401, 403):
                    if r.status_code in (401, 403) and not out and restores >= 1: return r
                    restores += 1
                    if restores > 3: raise FetchFailed(f'still sent to the login page after logging in again ({url}) — check the account / single-session limit')
                    problem = 'session expired'
                    self.http.cookies.clear()
                    if self.login_retry(3): self.relogin_done(); continue
                elif r.status_code >= 500 or r.status_code == 429:
                    srv += 1; problem = f'HTTP {r.status_code}'
                    if srv > 4: return r
                else:
                    time.sleep(self.sleep); return r
            t0 = t0 or time.time()
            if time.time() - t0 > self.max_wait: raise FetchFailed(f'{method} {url} kept failing ({problem})')
            print(f'  request problem ({problem}) — retrying in {delay}s', flush=True)
            time.sleep(delay); delay = min(30, delay * 2)

    def relogin_done(self): self.relogins += 1

    # —— the four calls of the manual flow ——
    def _qs(self, flag, d_from, d_to, page=None):
        f = lambda d: quote(f'{d.month:02d}/{d.day:02d}/{d.year:04d} 00:00:00', safe='')
        q = f'dateFrom={f(d_from)}&dateTo={f(d_to)}&flag={flag}&HospitalID={self.hid}&HospitalTypes={self.htype}'
        return q + (f'&page={page}' if page else '')

    def discover_cards(self, d_from, d_to):
        """The dashboard's own card counts {flag: n}. Any card that gets more than zero receipts at some point is therefore found without a code change.
        Best effort: {} when the page can not be read (the caller then keeps the configured cards)."""
        try:
            r = self.request('GET', '/smc/Decrees/Dashboard')
            tok = BeautifulSoup(r.text, 'html.parser').find('input', {'name': '__RequestVerificationToken'})
            data = {'dateFrom': d_from.isoformat(), 'dateTo': d_to.isoformat(), 'HospitalTypes': self.htype, 'HospitalName': '', 'HospitalID': self.hid}
            if tok and tok.get('value'): data['__RequestVerificationToken'] = tok['value']
            r = self.request('POST', '/smc/Decrees/Dashboard', data=data, headers={'Referer': f'{self.base}/smc/Decrees/Dashboard'})
            if r.status_code != 200: return {}
            self.dash_figures = parse_dashboard_figures(r.text)
            return parse_dashboard_cards(r.text)
        except FetchFailed: raise
        except Exception: return {}

    def card_summary(self, flag, d_from, d_to):
        r = self.request('GET', '/smc/Decrees/DashboardDrillDown?' + self._qs(flag, d_from, d_to))
        return parse_card_summary(r.text) if r.status_code == 200 else None

    def card_rows(self, flag, d_from, d_to):
        rows, total, page, pages = [], 0, 1, 1
        while page <= pages:
            r = self.request('GET', '/smc/Decrees/DashbaordDetailedDrillDown?' + self._qs(flag, d_from, d_to, page if page > 1 else None))
            if r.status_code != 200: raise FetchFailed(f'card {flag} page {page}: HTTP {r.status_code}')
            p = parse_card_page(r.text)
            if page == 1: pages, total = p['pages'], p['total']
            rows += p['rows']; page += 1
        return rows, total

    def receipts_list(self, decree):
        r = self.request('POST', '/smc//HospDecreeReceipts/GetHospitalDecreeReceipts', data={'decreeId': decree},
                         headers={'Referer': f'{self.base}/smc/HospDecreeReceipts/Create?decreeId={decree}'})
        return parse_receipts_list(r.text) if r.status_code == 200 else None

    def receipt_details(self, rid):
        r = self.request('GET', f'/smc/HospDecreeReceipts/Details/{rid}')
        return parse_receipt_details(r.text) if r.status_code == 200 else None


# ═════════════════════════════ registry (receipt memory) ═════════════════════════════
class LocalRegistry:
    """JSON file in --state-dir (offline rehearsal and tests). Same behaviour as the Supabase tables."""
    name = 'local'
    def __init__(self, state_dir, site='new'):
        self.site = site
        os.makedirs(state_dir, exist_ok=True); self.f = os.path.join(state_dir, 'registry.json')
        s = json.load(open(self.f, encoding='utf-8')) if os.path.exists(self.f) else {}
        self.receipts, self.decrees, self.events = s.get('receipts', {}), s.get('decrees', {}), s.get('events', [])
    def commit(self): json.dump({'receipts': self.receipts, 'decrees': self.decrees, 'events': self.events}, open(self.f, 'w', encoding='utf-8'), ensure_ascii=False)
    def receipts_of_decrees(self, decrees):
        ds = set(decrees); return [dict(r) for r in self.receipts.values() if r['decree_number'] in ds and (r.get('source_site') or 'new') == self.site]
    def decree_states(self, decrees): return {d: dict(self.decrees[f'{self.site}|{d}']) for d in decrees if f'{self.site}|{d}' in self.decrees}
    def receipts_by_ids(self, rids): return {str(r): dict(self.receipts[f'{self.site}|{r}']) for r in rids if f'{self.site}|{r}' in self.receipts}
    def upsert_receipts(self, rows):
        for r in rows: self.receipts.setdefault(f"{self.site}|{r['receipt_id']}", {}).update({**r, 'source_site': self.site})
    def upsert_decrees(self, rows):
        for r in rows: self.decrees.setdefault(f"{self.site}|{r['decree_number']}", {}).update({**r, 'source_site': self.site})
    def reset_receipts(self, rids):
        for r in rids:
            x = self.receipts.get(f'{self.site}|{r}')
            if x:
                x['receipt_value'] = None; x['items_count'] = None
                d = self.decrees.get(f"{self.site}|{x.get('decree_number')}")
                if d: d['sig'] = None
    def receipts_for_rules(self, ids):
        ids = {str(x) for x in ids}
        return [r for r in self.receipts.values() if str(r.get('receipt_id')) in ids and (r.get('source_site') or 'new') == self.site and not r.get('removed_at')]
    def stale_receipts(self, final_statuses, before, limit, prone=None):
        """prone: None = every editable receipt | True = only returned ones (status R*) | False = only the others"""
        c = [r for r in self.receipts.values() if (r.get('source_site') or 'new') == self.site and not r.get('removed_at') and (r.get('status') or '') not in final_statuses
             and str(r.get('last_investigated') or '') < before and (prone is None or str(r.get('status') or '').startswith('R') == prone)]
        return sorted(c, key=lambda r: str(r.get('last_investigated') or ''))[:limit]
    def add_events(self, rows): self.events += rows
    def open_receipts(self, exclude_decrees, final_statuses, limit):
        ex = set(exclude_decrees)
        c = [r for r in self.receipts.values() if not r.get('removed_at') and r['decree_number'] not in ex and (r.get('status') or '') not in final_statuses
             and (r.get('source_site') or 'new') == self.site]
        return sorted(c, key=lambda r: r.get('last_seen') or '')[:limit]

class SupabaseRegistry:
    name = 'supabase'
    def __init__(self, store, site='new'):
        self.s = store; self.site = site                  # reuse the ledger store's retrying HTTP helper
    def preflight(self):
        need = {'audit_sf_receipts?select=source_site&limit=1': 'claims-audit-migration-v5b-two-sites.sql (audit_sf_receipts.source_site)',
                'audit_sf_decree_state?select=source_site&limit=1': 'claims-audit-migration-v5b-two-sites.sql (audit_sf_decree_state.source_site)',
                'audit_sf_receipt_events?select=source_site&limit=1': 'claims-audit-migration-v6-site-keys.sql (audit_sf_receipt_events.source_site)',
                'audit_sf_ingest_actions?select=id&limit=1': 'claims-audit-migration-v5-sync-monitor.sql (audit_sf_ingest_actions)',
                'audit_sf_ingest_log?select=site,status,verified,cards&limit=1': 'claims-audit-migration-v5-sync-monitor.sql (audit_sf_ingest_log columns)'}
        bad = []
        for path, what in need.items():
            try: self.s._req('GET', path)
            except Exception: bad.append(what)
        if bad: sys.exit('Database not ready - run once in the Supabase SQL editor: ' + ' ; '.join(sorted(set(bad))))
    def _get_all(self, path):
        out, off = [], 0
        while True:
            rows = self.s._req('GET', f'{path}&limit=1000&offset={off}').json(); out += rows
            if len(rows) < 1000: return out
            off += 1000
    def commit(self): pass
    def receipts_of_decrees(self, decrees):
        out = []
        for c in chunks(decrees, 60): out += self._get_all(f'audit_sf_receipts?select=*&order=receipt_id.asc&source_site=eq.{self.site}&decree_number=in.(' + ','.join(c) + ')')
        return out
    def receipts_by_ids(self, rids):
        out = {}
        for c in chunks([str(r) for r in rids], 80):
            for r in self.s._req('GET', f'audit_sf_receipts?select=receipt_id,receipt_value,items_count,items_value,note,status&source_site=eq.{self.site}&receipt_id=in.(' + ','.join(c) + ')').json(): out[str(r['receipt_id'])] = r
        return out
    def decree_states(self, decrees):
        out = {}
        for c in chunks(decrees, 80):
            for r in self.s._req('GET', f'audit_sf_decree_state?select=*&source_site=eq.{self.site}&decree_number=in.(' + ','.join(c) + ')').json(): out[r['decree_number']] = r
        return out
    def _upsert(self, table, key, rows):
        for c in chunks(rows, 500):
            # PostgREST needs identical keys in every object of a batch: group by key set
            groups = {}
            for r in c: groups.setdefault(tuple(sorted(r)), []).append(r)
            for g in groups.values():
                self.s._req('POST', f'{table}?on_conflict={key}', data=json.dumps(g), headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})
    def upsert_receipts(self, rows): self._upsert('audit_sf_receipts', 'source_site,receipt_id', [{**r, 'source_site': self.site} for r in rows])
    def upsert_decrees(self, rows): self._upsert('audit_sf_decree_state', 'source_site,decree_number', [{**r, 'source_site': self.site} for r in rows])
    def reset_receipts(self, rids):
        """self-heal: forget the stored total of receipts the ledger does not match, so the next run reads them again (PATCH only touches existing rows)"""
        decrees = set()
        for c in chunks([str(r) for r in rids], 80):
            decrees |= {x['decree_number'] for x in self.s._req('GET', f'audit_sf_receipts?select=decree_number&source_site=eq.{self.site}&receipt_id=in.(' + ','.join(c) + ')').json()}
            self.s._req('PATCH', f'audit_sf_receipts?source_site=eq.{self.site}&receipt_id=in.(' + ','.join(c) + ')', data=json.dumps({'receipt_value': None, 'items_count': None}),
                        headers={'Prefer': 'return=minimal'})
        # without this the decree is skipped as 'unchanged' and the queued receipts are not read again for days
        for c in chunks(sorted(d for d in decrees if d), 80):
            self.s._req('PATCH', f'audit_sf_decree_state?source_site=eq.{self.site}&decree_number=in.(' + ','.join(c) + ')', data=json.dumps({'sig': None}),
                        headers={'Prefer': 'return=minimal'})
    def receipts_for_rules(self, ids):
        out, ids = [], list(ids)
        for i in range(0, len(ids), 60):
            out += self.s._req('GET', 'audit_sf_receipts?select=receipt_id,decree_number,patient_id,status,last_investigated&removed_at=is.null&source_site=eq.' + self.site
                                      + '&receipt_id=in.(' + ','.join(str(x) for x in ids[i:i + 60]) + ')').json()
        return out
    def stale_receipts(self, final_statuses, before, limit, prone=None):
        """prone: None = every editable receipt | True = only returned ones (status R*) | False = only the others"""
        fin = ','.join(f'"{x}"' for x in sorted(final_statuses)) or '""'
        flt = '' if prone is None else ('&status=like.R*' if prone else '&status=not.like.R*')
        return self.s._req('GET', f'audit_sf_receipts?select=receipt_id,decree_number,patient_id,status&removed_at=is.null&source_site=eq.{self.site}&status=not.in.({fin}){flt}'
                                  f'&or=(last_investigated.is.null,last_investigated.lt.{before})&order=last_investigated.asc.nullsfirst&limit={limit}').json()
    def add_events(self, rows):
        for c in chunks(rows, 500):
            g = {}
            for r in c: g.setdefault(tuple(sorted(r)), []).append(r)
            for x in g.values(): self.s._req('POST', 'audit_sf_receipt_events', data=json.dumps(x), headers={'Prefer': 'return=minimal'})
    def open_receipts(self, exclude_decrees, final_statuses, limit):
        fin = ','.join(f'"{x}"' for x in sorted(final_statuses)) or '""'
        rows = self.s._req('GET', f'audit_sf_receipts?select=*&removed_at=is.null&source_site=eq.{self.site}&status=not.in.({fin})&order=last_seen.asc&limit={limit + len(exclude_decrees)}').json()
        ex = set(exclude_decrees); return [r for r in rows if r['decree_number'] not in ex][:limit]


# ═════════════════════════════ ledger access scoped to receipts ═════════════════════════════
def _nz(x):
    try:
        x = float(x); return 0.0 if x != x else x
    except (TypeError, ValueError): return 0.0

def stored_lines(store, rids):
    """rid -> {line_key: (content_hash, first_seen, removed(bool), line_value, source_site, quantity)} for the given receipts (piece 0 of every stored line)."""
    rids = list(rids); out = {r: {} for r in rids}
    if not rids: return out
    if store.name == 'local':
        z = store.lines[(store.lines.piece_no == 0) & store.lines.receipt_id.isin(set(rids))]
        ss = z['source_site'] if 'source_site' in z.columns else [None] * len(z)
        qq = z['quantity'] if 'quantity' in z.columns else [None] * len(z)
        for k, h, fs, ra, v, rid, s_, q in zip(z.line_key, z.content_hash, z.first_seen, z.removed_at, z.line_value, z.receipt_id, ss, qq):
            out[rid][k] = (h, fs, ra is not None and not pd.isna(ra), float(v), None if s_ is None or pd.isna(s_) else s_, _nz(q))
        return out
    for c in chunks(rids, 50):
        off = 0
        while True:
            rows = store._req('GET', 'audit_sf_service_lines?select=line_key,receipt_id,content_hash,first_seen,removed_at,line_value,source_site,quantity&piece_no=eq.0'
                                     f'&order=line_key.asc&limit=1000&offset={off}&receipt_id=in.(' + ','.join(c) + ')').json()
            for x in rows: out[x['receipt_id']][x['line_key']] = (x['content_hash'], x['first_seen'], x['removed_at'] is not None, float(x['line_value']), x.get('source_site'), _nz(x.get('quantity')))
            if len(rows) < 1000: break
            off += 1000
    return out

def ledger_view(store, rids):
    """{rid: {lines, units, value}} of the ACTIVE lines the ledger holds now (same shape as audit.ledger_receipts)."""
    rids = [str(r) for r in rids]
    if store.name == 'local':
        z = store.lines[(store.lines.piece_no == 0) & store.lines.removed_at.isna() & store.lines.receipt_id.isin(set(rids))]
        return {str(rid): {'lines': int(len(g)), 'units': float(pd.to_numeric(g.quantity, errors='coerce').fillna(0).sum()), 'value': float(g.line_value.astype(float).sum())}
                for rid, g in z.groupby('receipt_id')}
    return audit.ledger_receipts(audit.Client(), rids)

def update_meta(store, patch):
    """Merge into audit_settings['sf_ledger'] (the module's banner) without wiping what the export-based run wrote."""
    if store.name == 'local':
        store.meta = {**(store.meta or {}), **patch}; return
    cur = store._req('GET', 'audit_settings?select=value&key=eq.sf_ledger').json()
    val = {**((cur[0]['value'] if cur else None) or {}), **patch}
    store._req('POST', 'audit_settings?on_conflict=key', data=json.dumps([{'key': 'sf_ledger', 'value': val}]),
               headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})


def ledger_totals(store):
    """(value, active lines) of the line ledger as it is NOW - what the module's banner prints. value = sum of audit_sf_service_daily, lines = active lines (piece 0).
    Either may be None when it can not be read (the banner then keeps its old figure)."""
    try:
        if store.name == 'local':
            z = store.lines[(store.lines.piece_no == 0) & store.lines.removed_at.isna()]
            return round(float(z.line_value.astype(float).sum()), 2), int(len(z))
        total, off = 0.0, 0
        while True:
            rows = store._req('GET', f'audit_sf_service_daily?select=value&order=service_date.asc,cat.asc&limit=1000&offset={off}').json()
            total += sum(_nz(r.get('value')) for r in rows)
            if len(rows) < 1000: break
            off += 1000
        r = store._req('GET', 'audit_sf_service_lines?select=line_key&piece_no=eq.0&removed_at=is.null&limit=1', headers={'Prefer': 'count=exact'})
        m = re.search(r'/(\d+)\s*$', r.headers.get('Content-Range') or '')
        return round(total, 2), (int(m.group(1)) if m else None)
    except Exception:
        return None, None

SNAP_FLAG_RE = re.compile(r'^(P|PAID|R\d+|A\d+)$')

def collect_snapshot(smc, a, ctx):
    """The dashboard's own figures of this site, in the shape of audit_smc_snapshots (what the module's bookmarklet / HAR upload used to store by hand):
    one value per card (the DashboardDrillDown summary page) + the paid / unpaid / total figures printed on the dashboard.
    A snapshot with a missing figure would make the module's cumulative total too low, so then NOTHING is written (the previous snapshot stays)."""
    found = {k: v for k, v in (ctx.found or {}).items() if v > 0 and SNAP_FLAG_RE.match(k)}
    if not found: ctx.log('SNAPSHOT: the dashboard cards could not be read - no snapshot today'); return None
    stages, missing = {}, []
    for flag, n in sorted(found.items()):
        inf = ctx.card_info.get(flag) or {}
        if inf.get('invoices') is not None and inf.get('cost') is not None: cnt, cost = inf['invoices'], inf['cost']
        else:
            summ = smc.card_summary(flag, a.date_from, a.date_to)
            cnt, cost = (summ[0], summ[1]) if summ else (n, None)
        if cost is None: missing.append(flag)
        stages[flag] = {'count': int(cnt), 'value': round(float(cost), 2) if cost is not None else None}
    fig = ctx.dash_figures or {}
    if missing: ctx.log(f'SNAPSHOT: no value for card(s) {",".join(missing)} - no snapshot today (the module would under-count)'); return None
    if fig.get('paid_value') is None: ctx.log('SNAPSHOT: the paid total could not be read from the dashboard page - no snapshot today'); return None
    snap = {'snapshot_date': ctx.today.isoformat(), 'date_from': a.date_from.isoformat(), 'date_to': a.date_to.isoformat(), 'hospital_id': str(smc.hid), 'stages': stages,
            'paid_count': fig.get('paid_count'), 'paid_value': fig.get('paid_value'), 'unpaid_count': fig.get('unpaid_count'), 'unpaid_value': fig.get('unpaid_value'),
            'total_invoices': fig.get('total_invoices'), 'source': f'repo-{ctx.site}', 'note': f'daily sync {ctx.site} site, run {ctx.run_id}'}
    ctx.log(f"SNAPSHOT [{ctx.site}] hospital {smc.hid}: " + ' | '.join(f"{k} {v['count']:,} = {v['value']:,.0f}" for k, v in stages.items()) +
            f" | paid {fig.get('paid_value'):,.0f} | total invoices {fig.get('total_invoices')}")
    return snap

def snapshot_step(a, ctx, smc):
    if not a.snapshot or a.plan_only: return
    try: ctx.snapshot = collect_snapshot(smc, a, ctx)
    except FetchFailed as e: ctx.log(f'SNAPSHOT: skipped ({e})')
    except Exception as e: ctx.log(f'SNAPSHOT: skipped ({type(e).__name__}: {str(e)[:150]})')

def write_snapshot(store, snap, ctx, state_dir='sf_state'):
    """one row per (day, hospital): a second run on the same day replaces the first; the other site's row is never touched"""
    if not snap: return
    try:
        total = float(snap.get('paid_value') or 0) + float(snap.get('unpaid_value') or 0)
        read = sum(float(v['value'] or 0) for k, v in snap['stages'].items() if k in (ctx.cards_used or []))
        if total: ctx.log(f"COVERAGE [{ctx.site}]: dashboard total {total:,.0f} | in cards this run follows {read:,.0f} | NOT checked against the ledger {total - read:,.0f}")
    except Exception as e: ctx.log(f'COVERAGE: not computed ({str(e)[:100]})')
    if not ctx.write: ctx.log('SNAPSHOT: dry run - not written'); return
    try:
        if store.name == 'local':
            f = os.path.join(state_dir, 'snapshots.json'); os.makedirs(state_dir, exist_ok=True)
            cur = json.load(open(f, encoding='utf-8')) if os.path.exists(f) else {}
            cur[f"{snap['snapshot_date']}|{snap['hospital_id']}"] = snap; json.dump(cur, open(f, 'w', encoding='utf-8'), ensure_ascii=False)
        else:
            store._req('POST', 'audit_smc_snapshots?on_conflict=snapshot_date,hospital_id', data=json.dumps([snap]), headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})
        ctx.log(f"SNAPSHOT [{ctx.site}] saved for {snap['snapshot_date']} (hospital {snap['hospital_id']})")
    except Exception as e:
        ctx.log(f'WARNING: snapshot could not be saved ({str(e)[:200]})')


def rules_receipts(store, reg, final, limit, log=print):
    """Receipts that a notes rule applies to and that were last read BEFORE the rule was saved -> re-read so the rule takes effect.
    Editable receipts only (a final/M1 receipt is never read again); `limit` per run, oldest first. Stateless: once a receipt is re-read its
    last_investigated is newer than the rule, so it drops out by itself."""
    try:
        rules = {x['shape']: x for x in store.rules_detail() if x.get('shape')}
        if not rules: return []
        by_rec = {}                                           # receipt_id -> newest updated_at of a rule that applies to one of its lines
        for n in store.notes_with_text():
            r = rules.get(L.note_shape(n.get('notes')))
            if r and n.get('receipt_id') is not None:
                by_rec[str(n['receipt_id'])] = max(by_rec.get(str(n['receipt_id']), ''), str(r['updated_at']))
        if not by_rec: return []
        rows = reg.receipts_for_rules(by_rec)
        todo = [r for r in rows if str(r.get('status') or '') not in final and str(r.get('last_investigated') or '') < by_rec[str(r['receipt_id'])]]
        fixed = [r for r in rows if str(r.get('status') or '') in final and str(r.get('last_investigated') or '') < by_rec[str(r['receipt_id'])]]
        todo.sort(key=lambda r: str(r.get('last_investigated') or ''))
        if todo or fixed: log(f'NOTES RULES: {len(todo)} editable receipt(s) to re-read (cap {limit})' + (f', {len(fixed)} final receipt(s) cannot be re-read (apply a line correction if needed)' if fixed else ''))
        return todo[:limit]
    except Exception as e:
        log(f'WARNING: notes rules re-read skipped ({type(e).__name__}: {str(e)[:150]})'); return []


# ═════════════════════════════ decisions (pure) ═════════════════════════════
def decide(rec, reg, ledger, tol, final=FINAL_STATUSES, recheck=False):
    """rec = row of the decree's receipt list, reg = registry row or None, ledger = {line_key: (...)} of that receipt (only used when reg is None).
    -> (action, old_value)
    FINAL   = approved by the treatment-affairs department (M1). It can never be edited again and its data comes from the claim files: never read, never written.
              (A receipt we followed while it was still editable gets ONE last look when it turns M1, so its final value is the one stored.)
    RECHECK = still editable (unclaimed / returned / under review), total unchanged since the last read, but not read for `--reread-days` days: an edit of its
              dispensing dates or notes does not change the total, so the total alone can not reveal it."""
    st = rec.get('status') or ''
    if st in final and (reg is None or (reg.get('status') or '') in final): return 'FINAL', (reg or {}).get('receipt_value')
    if reg is None:
        active = [v[3] for v in (ledger or {}).values() if not v[2]]
        if active:
            return ('SEEDED', sum(active)) if abs(sum(active) - rec['value']) <= tol else ('EDITED', sum(active))
        return 'NEW', None
    if reg.get('removed_at'): return 'REAPPEARED', reg.get('receipt_value')
    if reg.get('receipt_value') is None or reg.get('items_count') is None: return 'NEW', reg.get('receipt_value')   # earlier read never finished
    if abs(float(reg['receipt_value']) - rec['value']) > tol: return 'EDITED', float(reg['receipt_value'])
    if recheck and st not in final: return 'RECHECK', float(reg['receipt_value'])
    if (reg.get('status') or '') != (rec['status'] or ''): return 'STATUS', float(reg['receipt_value'])
    return 'SAME', float(reg['receipt_value'])

NEEDS_READ = {'NEW', 'EDITED', 'REAPPEARED', 'BACKFILL', 'RECHECK'}   # BACKFILL = --reconcile: known receipt whose lines are missing from the ledger


# ═════════════════════════════ the run ═════════════════════════════
class Ctx:
    pass

def investigate(smc, items_todo, ctx):
    """items_todo: [(decree, meta, rec, action)] -> (DataFrame in export layout, {rid: info}); failures go to ctx.errors."""
    rows, info = [], {}
    for decree, meta, rec, action in items_todo:
        rid = rec['receipt_id']
        try:
            d = smc.receipt_details(rid)
        except FetchFailed: raise
        except Exception as e:
            d = None; ctx.log(f'   receipt {rid}: {e}')
        if d is None:
            ctx.errors.append({'receipt_id': rid, 'decree_number': decree, 'why': 'page not readable'}); continue
        pid = d['patient_id'] or meta.get('patient_id') or ''
        if not d['items'] and (rec.get('value') or 0) > 0.5:      # has a total but no parsed rows: keep the stored lines, read again later
            ctx.log(f"   WARNING receipt {rid} (decree {decree}): total {rec['value']:,.2f} but no item rows were read - stored lines kept")
            ctx.empty_pages[rid] = {'patient_id': pid, 'items': 0, 'sum': 0.0, 'note': 'SMC page has no item rows although the list shows a total'}; continue
        if not d['items']:        # a readable receipt that simply has no item rows yet: remembered (items 0), not an error, retried when its total changes
            info[rid] = {'patient_id': pid, 'items': 0, 'sum': 0.0, 'note': 'receipt page has no item rows'}; continue
        s = round(sum(i['Price'] for i in d['items']), 2); note = ''
        if d['decree'] and d['decree'] != decree: note = f"page says decree {d['decree']}"
        elif abs(s - rec['value']) > 0.05: note = f"items sum {s:,.2f} != list value {rec['value']:,.2f}"
        info[rid] = {'patient_id': pid, 'items': len(d['items']), 'sum': s, 'note': note}
        fb = str(rec.get('registered_at') or '')[:10]            # fallback service date for a line whose own date cannot be read
        n_fb = 0
        for i in d['items']:
            row = {'ID_Number': pid, 'Decree_Number': decree, 'Receipt_ID': rid, **i}
            if fb and L.serial_to_date(i.get('Dispensing_Date')) is None:
                row['Date_Raw'] = (i.get('Dispensing_Date') or '(empty)'); row['Dispensing_Date'] = fb; n_fb += 1
            rows.append(row)
        if n_fb: info[rid]['note'] = ((info[rid]['note'] + ' | ') if info[rid]['note'] else '') + f'{n_fb} line(s) with an unreadable date stored on the receipt registration date'
    return pd.DataFrame(rows, columns=ROW_COLS), info

def apply_lines(store, df, read_rids, removed_rids, ctx, cardmap):
    """Reconcile the lines of the receipts that were read (and mark the lines of vanished receipts as removed).
    -> per-receipt counters {rid: [new, changed, removed]};  ctx.rstat[rid] = {'lines','units'} = what the receipt holds AFTER this step."""
    per = {}; ctx.rstat = {}
    info, P, key_rid, A = {}, [], {}, None
    if len(df):
        A, st = L.load_lines([df]); P, info, st2 = L.build_pieces(A)
        key_rid = dict(zip(A.line_key, A.rid_n)); ctx.no_date += st['no_date']; ctx.no_date_value += st['no_date_value']
    stored = stored_lines(store, list(read_rids) + list(removed_rids))
    state = {k: v for rid in read_rids for k, v in stored.get(rid, {}).items()}
    new = [k for k in info if k not in state]
    changed = [k for k, v in info.items() if k in state and (v['hash'] != state[k][0] or state[k][2] or (not _nz(state[k][5]) and _nz(v['qty']) > 0))]
    gone = [k for k, s in state.items() if k not in info and not s[2]]
    gone_rid = {k: rid for rid in read_rids for k in stored.get(rid, {})}
    gone_whole = [(k, rid) for rid in removed_rids for k, s in stored.get(rid, {}).items() if not s[2]]
    for k in new: per.setdefault(key_rid[k], [0, 0, 0])[0] += 1
    for k in changed: per.setdefault(key_rid[k], [0, 0, 0])[1] += 1
    for k in gone: per.setdefault(gone_rid[k], [0, 0, 0])[2] += 1
    for k, rid in gone_whole: per.setdefault(rid, [0, 0, 0])[2] += 1
    for v in info.values():
        o = ctx.rstat.setdefault(v['rid'], {'lines': 0, 'units': 0.0}); o['lines'] += 1; o['units'] = round(o['units'] + _nz(v['qty']), 4)
    for rid in removed_rids:
        act = [v for v in stored.get(rid, {}).values() if not v[2]]
        ctx.rstat[rid] = {'lines': len(act), 'units': round(sum(_nz(v[5]) for v in act), 4)}
    ctx.v_new += sum(info[k]['value'] for k in new); ctx.v_changed += sum(info[k]['value'] for k in changed)
    ctx.v_removed += sum(state[k][3] for k in gone) + sum(stored[rid][k][3] for k, rid in gone_whole)
    ctx.n_new += len(new); ctx.n_changed += len(changed); ctx.n_removed += len(gone) + len(gone_whole)
    ctx.n_source += len(info)
    cutoff = (ctx.today - dt.timedelta(days=ctx.late_days)).isoformat()
    for k in new:
        m = info[k]['main'].isoformat()[:7]; o = ctx.by_month.setdefault(m, {'lines': 0, 'value': 0.0})
        o['lines'] += 1; o['value'] = round(o['value'] + info[k]['value'], 2); ctx.new_dates.append(info[k]['main'].isoformat())
        if info[k]['main'].isoformat() < cutoff: ctx.late += 1; ctx.late_value += info[k]['value']
    if ctx.write:
        first = {k: state[k][1] for k in changed}
        origin = {k: state[k][4] or 'baseline' for k in changed}      # an edited line keeps the origin it was first stored with
        touch = set(new) | set(changed)
        rows = [{**p, 'first_seen': first.get(p['line_key'], ctx.today.isoformat()), 'run_id': ctx.run_id, 'removed_at': None,
                 'source_site': origin.get(p['line_key'], ctx.site), 'card_flag': cardmap.get(p['receipt_id'])} for p in P if p['line_key'] in touch]
        if changed: store.delete_keys(changed)
        store.insert(rows)
        mark = gone + [k for k, _ in gone_whole]
        if mark: store.mark_removed(mark, ctx.today.isoformat())
        save_review_rows(ctx, store, info, touch, mark)
    return per

def note_row(k, v, ctx):
    return {'line_key': k, 'receipt_id': v['rid'], 'decree_number': v['dec'] or None, 'patient_id': v['pid'] or None, 'item_name': v['item'], 'main_date': v['main'].isoformat(),
            'quantity': v['qty'], 'line_value': v['value'], 'notes': v['notes'], 'kind': v['kind'], 'flags': v['flags'], 'dates': v['dates'], 'date_raw': v['date_raw'],
            'parser_version': L.PARSER_VERSION, 'source_site': ctx.site, 'removed_at': None, 'updated_at': dt.datetime.now(dt.timezone.utc).isoformat()}

def save_review_rows(ctx, store, info, touch, removed_keys):
    """What the parser concluded for every line that has notes / flags -> audit_sf_line_notes, so a person can check it. A failure here is a WARNING only."""
    if not getattr(ctx, 'review_ok', True): return
    try:
        keep = [note_row(k, info[k], ctx) for k in touch if info[k]['notes'] or info[k]['flags']]
        drop = [k for k in touch if not (info[k]['notes'] or info[k]['flags'])] + list(removed_keys)
        if keep: store.write_notes(keep)
        if drop: store.mark_notes_removed(drop, ctx.today.isoformat())
    except Exception as e:
        ctx.review_ok = False; ctx.log(f'WARNING: the notes-review table could not be written ({str(e)[:140]}) - the ledger itself is unaffected; run sfi_migration.sql')

def decide_chunk(ctx, smc, store, reg, chunk, prefetched=None):
    """Read the receipt lists of the chunk's decrees and decide, per receipt, what has to happen (NEW / EDITED / SAME ...).
    Reads NO receipt page and writes NOTHING. -> (lists, regrows, ledger, plan, todo)"""
    lists = {}
    for decree, meta in chunk:
        try: lst = prefetched[decree] if (prefetched is not None and decree in prefetched) else smc.receipts_list(decree)
        except FetchFailed: raise
        if lst is None: ctx.errors.append({'receipt_id': '', 'decree_number': decree, 'why': 'receipt list not readable'}); continue
        lists[decree] = lst
    if not lists: return {}, {}, {}, [], []
    metas = dict(chunk)
    regrows = {r['receipt_id']: r for r in reg.receipts_of_decrees(list(lists))}
    rids_seen = {r['receipt_id'] for lst in lists.values() for r in lst if (r['status'] or '') not in ctx.final or r['receipt_id'] in regrows}   # approved receipts: never looked up
    unknown = [rid for rid in rids_seen if rid not in regrows]
    ledger = stored_lines(store, rids_seen if ctx.reconcile else unknown)       # --reconcile checks the ledger for EVERY listed receipt
    todo, plan = [], []
    for decree, lst in lists.items():
        meta = dict(metas[decree])
        for rec in lst:
            rid = rec['receipt_id']
            action, old = decide(rec, regrows.get(rid), ledger.get(rid), ctx.tol, ctx.final, ctx.read_all or rid in ctx.recheck)
            if action == 'FINAL': ctx.count['FINAL'] = ctx.count.get('FINAL', 0) + 1; continue          # approved: out of scope, nothing to compare or read
            if ctx.reconcile and action in ('SAME', 'STATUS'):                  # known receipt: does the ledger really hold it?
                act = [v[3] for v in (ledger.get(rid) or {}).values() if not v[2]]
                if not act: action = 'BACKFILL'
                elif abs(sum(act) - rec['value']) > max(ctx.tol, audit.TOL_RECEIPT): action, old = 'EDITED', sum(act)
            plan.append((decree, meta, rec, action, old))
            ctx.count[action] = ctx.count.get(action, 0) + 1
            if action in NEEDS_READ: todo.append((decree, meta, rec, action))
            if meta.get('card'): ctx.dash[rid] = {'card': meta['card'], 'decree': decree, 'total': rec['value']}
        listed = {x['receipt_id'] for x in lst}
        for rid, r in regrows.items():                                    # receipts we know that are gone from this decree
            if r['decree_number'] == decree and rid not in listed and not r.get('removed_at'):
                plan.append((decree, meta, {'receipt_id': rid, 'value': r.get('receipt_value'), 'status': r.get('status')}, 'REMOVED', r.get('receipt_value')))
                ctx.count['REMOVED'] = ctx.count.get('REMOVED', 0) + 1
    for decree, meta, rec, action, old in plan:
        ctx.actions.append({'site': ctx.site, 'receipt_id': rec['receipt_id'], 'decree_number': decree, 'action': action, 'old_value': old, 'new_value': rec.get('value'),
                            'status': rec.get('status'), 'card': meta.get('card')})
    return lists, regrows, ledger, plan, todo

def process_chunk(ctx, smc, store, reg, chunk):
    """chunk: [(decree, meta)] -> decides, reads items ONLY where needed, writes ledger + registry + audit actions."""
    today = ctx.today.isoformat(); err0 = len(ctx.errors)
    lists, regrows, ledger, plan, todo = decide_chunk(ctx, smc, store, reg, chunk)
    if not lists: return
    recent_from = (ctx.today - dt.timedelta(days=ctx.backfill_days)).isoformat()
    if ctx.plan_only: return
    # a receipt queued again by self-heal (known, stored total cleared) is not a new purchase: log it only if its lines really change
    plan = [(d, m, rec, 'EDITED', regrows[rec['receipt_id']].get('items_value')) if act == 'NEW' and rec['receipt_id'] in regrows else (d, m, rec, act, old)
            for d, m, rec, act, old in plan]
    df, info = investigate(smc, todo, ctx)
    read_rids = list(info)
    removed_rids = [rec['receipt_id'] for _, _, rec, a, _ in plan if a == 'REMOVED']
    per = apply_lines(store, df, read_rids, removed_rids, ctx, {rec['receipt_id']: meta.get('card') for _, meta, rec, _, _ in plan})
    for decree, meta, rec, action, old in plan:                           # audit trail: one row per receipt that really changed the ledger
        rid = rec['receipt_id']; stt = ctx.rstat.get(rid, {})
        if action == 'REMOVED':
            ctx.aud.append(audit.action(rid, 'removed', decree=decree, lines=stt.get('lines', 0), units=stt.get('units'), before=old, note='gone from the decree receipt list'))
        elif action in NEEDS_READ and rid in info:
            i = info[rid]
            if action in ('EDITED', 'RECHECK') and not any(per.get(rid, [0, 0, 0])): continue      # read again but nothing differs (e.g. the other site saved it first): no audit row
            if action in ('NEW', 'BACKFILL', 'REAPPEARED'):
                late_entry = (rec.get('registered_at') or '9999')[:10] < recent_from
                kind = 'backfill' if (action == 'BACKFILL' or (ctx.reconcile and late_entry)) else 'new'
            else: kind = 'changed'
            ctx.aud.append(audit.action(rid, kind, card=meta.get('card'), decree=decree, lines=i['items'], units=stt.get('units'),
                                        before=old if kind == 'changed' else None, after=i['sum'],
                                        note=('reappeared on the dashboard' if action == 'REAPPEARED' else None) or (i['note'] or None)))
    if not ctx.write: return
    # —— registry + events (written after the lines, so a crash in between just repeats this chunk) ——
    rrows, events = [], []
    for decree, meta, rec, action, old in plan:
        rid = rec['receipt_id']; prev = regrows.get(rid); n = per.get(rid, [0, 0, 0])
        if action == 'REMOVED':
            rrows.append({'receipt_id': rid, 'decree_number': decree, 'removed_at': today, 'last_seen': today, 'source_site': ctx.site})
            events.append(ev(ctx, rid, decree, prev.get('patient_id'), 'REMOVED', old, None, prev.get('status'), None, n, 'gone from the decree receipt list')); continue
        if action in NEEDS_READ and rid not in info and rid not in ctx.empty_pages: continue            # read failed: stays unknown, retried next run
        i = info.get(rid) or ctx.empty_pages.get(rid)
        row = {'receipt_id': rid, 'decree_number': decree, 'patient_id': (i or {}).get('patient_id') or meta.get('patient_id') or (prev or {}).get('patient_id'),
               'status': rec['status'], 'status_text': rec['status_text'], 'card': meta.get('card') or (prev or {}).get('card'), 'receipt_value': rec['value'],
               'claim_no': rec['claim_no'] or None, 'registered_at': rec['registered_at'], 'last_seen': today, 'removed_at': None, 'source_site': ctx.site}
        if prev is None: row['first_seen'] = today
        if i:
            row.update(items_count=i['items'], items_value=i['sum'], last_investigated=today,
                       investigations=int((prev or {}).get('investigations') or 0) + 1, note=i['note'] or None)
            if i['note']: events.append(ev(ctx, rid, decree, row['patient_id'], 'ITEMS_MISMATCH', old, rec['value'], None, rec['status'], n, i['note']))
        if action == 'SEEDED':      # lines already in the ledger (old exports): remember them as "investigated", no page read
            row.update(items_count=sum(1 for v in ledger.get(rid, {}).values() if not v[2]), items_value=old, investigations=0,
                       note='already in the ledger (old exports); total matched')
        noop = action in ('EDITED', 'RECHECK') and not any(n)
        if action != 'SAME' and not noop and not (action == 'RECHECK' and not any(n)):
            events.append(ev(ctx, rid, decree, row['patient_id'], 'NEW' if action == 'BACKFILL' else ('EDITED' if action == 'RECHECK' else action), old, rec['value'], (prev or {}).get('status'), rec['status'], n,
                             'backfill: missing from the ledger' if action == 'BACKFILL' else ('dispensing dates / notes edited, total unchanged' if action == 'RECHECK' else None)))
        rrows.append(row)
    reg.upsert_receipts(rrows); reg.add_events(events)
    bad = {e['decree_number'] for e in ctx.errors[err0:]}          # a decree with an unread receipt must be looked at again next run
    reg.upsert_decrees([{'decree_number': d, 'sig': m.get('sig'), 'receipts_n': len(lists[d]), 'checked_at': today, 'source_site': ctx.site}
                        for d, m in chunk if d in lists and m.get('sig') and d not in bad])
    reg.commit(); store.commit()
    flush_actions(ctx, store)

def flush_actions(ctx, store):
    """audit rows are saved after every chunk (not at the end), so a worker that dies half way still leaves its trail"""
    new = ctx.aud[ctx.aud_flushed:]
    if not new or not ctx.write: return
    rows = [{**x, 'run_id': ctx.run_id, 'site': ctx.site} for x in new]
    if store.name == 'local': store.write_actions(rows); store.commit()
    else:
        cli = audit.Client()
        for i in range(0, len(rows), 500): cli.post('audit_sf_ingest_actions', rows[i:i + 500])
    ctx.aud_flushed = len(ctx.aud)

def ev(ctx, rid, decree, pid, event, old, new, old_s, new_s, n, note):
    return {'run_id': ctx.run_id, 'source_site': ctx.site, 'receipt_id': rid, 'decree_number': decree, 'patient_id': pid, 'event': event, 'old_value': old, 'new_value': new,
            'old_status': old_s, 'new_status': new_s, 'lines_new': n[0], 'lines_changed': n[1], 'lines_removed': n[2], 'note': note}

def scan_cards(smc, a, ctx):
    """-> {decree: {'patient_id', 'card', 'sig', ...}} from every requested dashboard card."""
    out = {}
    found = smc.discover_cards(a.date_from, a.date_to) if a.discover else {}
    ctx.found = dict(found); ctx.dash_figures = dict(getattr(smc, 'dash_figures', {}) or {})
    if found:
        ctx.log('dashboard cards with receipts: ' + ', '.join(f'{k}={v}' for k, v in sorted(found.items())))
        wanted = [c for c in a.cards if found.get(c, 0) > 0]
        extra = [f for f, n in sorted(found.items()) if n > 0 and CARD_RE.match(f) and f not in a.cards]
        skipped0 = [c for c in a.cards if c not in wanted]
        if skipped0: ctx.log(f'   cards at zero (nothing to read): {", ".join(skipped0)}')
        if extra: ctx.log(f'   additional cards that now hold receipts and are followed: {", ".join(extra)}')
        a.cards = wanted + extra; ctx.cards_used = list(a.cards)
    elif a.discover: ctx.log('   WARNING: dashboard cards could not be discovered - following the configured cards only')
    for flag in a.cards:
        summ = smc.card_summary(flag, a.date_from, a.date_to)
        rows, total = smc.card_rows(flag, a.date_from, a.date_to)
        ctx.log(f'card {flag}: {len(rows)} rows read (page footer says {total}; summary page says {summ[0] if summ else "?"} invoices'
                f'{f", cost {summ[1]:,.0f}" if summ and summ[1] is not None else ""})')
        ctx.card_info[flag] = {'rows': len(rows), 'footer_total': total, 'invoices': summ[0] if summ else None, 'cost': summ[1] if summ else None,
                               'invoice_value': round(sum(r['invoice_value'] or 0 for r in rows), 2)}
        if len(rows) != total: ctx.log(f'   WARNING card {flag}: rows read ({len(rows)}) differ from the footer total ({total}) — some pages may have been missed')
        for r in rows:
            m = out.setdefault(r['decree'], {'patient_id': r['patient_id'], 'card': [], 'sig': []})
            m['card'].append(flag); m['sig'].append(f"{flag}:{r['invoice_value']:g}" if r['invoice_value'] is not None else flag)
    for m in out.values(): m['card'] = ','.join(sorted(set(m['card']))); m['sig'] = '|'.join(sorted(m['sig']))
    return out

def credentials(site):
    """NEW site: receipts / dashboard / _3 accounts.  OLD site: ONLY SMC_OLD_USERNAME / SMC_OLD_PASSWORD (never the new account)."""
    if site == 'old':
        u, p = os.environ.get('SMC_OLD_USERNAME'), os.environ.get('SMC_OLD_PASSWORD')
        return (u, p) if u and p else None
    pairs = [('SMC_RECEIPTS_USERNAME', 'SMC_RECEIPTS_PASSWORD'), ('SMC_DASHBOARD_USERNAME', 'SMC_DASHBOARD_PASSWORD'), ('SMC_USERNAME_3', 'SMC_PASSWORD_3')]
    return next(((os.environ[u], os.environ[p]) for u, p in pairs if os.environ.get(u) and os.environ.get(p)), None)

def site_settings(site):
    if site == 'old':
        base = os.environ.get('SMC_OLD_BASE_URL') or os.environ.get('SMC_BASE_URL', BASE_URL_DEFAULT)
        return base, os.environ.get('SMC_OLD_HOSPITAL_ID') or SITE_DEFAULTS['old'][0], os.environ.get('SMC_OLD_HOSPITAL_TYPES') or SITE_DEFAULTS['old'][1]
    return os.environ.get('SMC_BASE_URL', BASE_URL_DEFAULT), os.environ.get('SMC_HOSPITAL_ID', SITE_DEFAULTS['new'][0]), os.environ.get('SMC_HOSPITAL_TYPES', SITE_DEFAULTS['new'][1])

def new_ctx(a, run_id=None):
    ctx = Ctx()
    ctx.today = cairo_today(); ctx.run_id = run_id or int(time.time()); ctx.tol = a.tol; ctx.late_days = a.late_days
    ctx.write = not (a.dry_run or a.plan_only); ctx.plan_only = a.plan_only
    ctx.read_all = a.read_all; ctx.site = a.site; ctx.reconcile = a.reconcile; ctx.backfill_days = a.backfill_days
    ctx.count, ctx.actions, ctx.errors, ctx.by_month, ctx.new_dates = {}, [], [], {}, []
    ctx.dash, ctx.aud, ctx.card_info, ctx.rstat, ctx.aud_flushed = {}, [], {}, {}, 0
    ctx.n_new = ctx.n_changed = ctx.n_removed = ctx.n_source = ctx.late = 0
    ctx.v_new = ctx.v_changed = ctx.v_removed = ctx.late_value = ctx.no_date_value = 0.0; ctx.no_date = 0
    ctx.log = lambda s: print(s, flush=True)
    ctx.fatal = None; ctx.cards_used = []; ctx.found = {}; ctx.dash_figures = {}; ctx.snapshot = None
    ctx.recheck = set(); ctx.final = set(a.final_statuses); ctx.bad = []; ctx.empty_pages = {}; ctx.review_ok = True
    return ctx

def connect(a, ctx):
    """log in to this site's dashboard. A login that is refused is retried after 10-20 s (see SMC.login_retry). -> SMC or None (ctx.fatal says why)"""
    cred = credentials(a.site)
    if not cred:
        ctx.fatal = ('No SMC credentials for the OLD site: add the repository secrets SMC_OLD_USERNAME and SMC_OLD_PASSWORD.' if a.site == 'old'
                     else 'No SMC credentials for the NEW site (SMC_RECEIPTS_USERNAME / SMC_RECEIPTS_PASSWORD).')
        return None
    base, hid, htype = site_settings(a.site)
    smc = SMC(base, cred[0], cred[1], hid, htype, sleep=a.sleep)
    if a.stagger: time.sleep(random.uniform(0, a.stagger))             # parallel sessions do not all knock on the door in the same second
    if not smc.login_retry(a.login_attempts): ctx.fatal = f'SMC login failed for the {a.site} site ({base}) after {a.login_attempts} attempts - check the account / password / address.'
    return smc

def select_decrees(a, ctx, smc, reg, store=None):
    """cards -> decrees; a decree whose card row is unchanged since its last look (and looked at < deep-days ago) is skipped without a single extra request."""
    cards = scan_cards(smc, a, ctx)
    decrees = list(cards)[:a.limit_decrees] if a.limit_decrees else list(cards)
    ds = reg.decree_states(decrees) if decrees else {}
    horizon = (ctx.today - dt.timedelta(days=a.deep_days)).isoformat()
    todo, skipped = [], []
    for d in decrees:
        s = ds.get(d)
        if (not a.deep) and s and s.get('sig') == cards[d]['sig'] and str(s.get('checked_at') or '') >= horizon: skipped.append(d); continue
        todo.append((d, cards[d]))
    rule_rows = rules_receipts(store, reg, set(a.final_statuses), a.rule_reread_max, ctx.log) if (store is not None and a.rule_reread_max > 0) else []
    if a.reread_max > 0 or a.reread_max_returned > 0 or rule_rows:        # editable receipts not read for a while (+ receipts a new notes rule applies to): their decree is checked even if its card row is unchanged
        fin = set(a.final_statuses)
        before = (ctx.today - dt.timedelta(days=a.reread_days)).isoformat()
        before_ret = (ctx.today - dt.timedelta(days=a.reread_days_returned)).isoformat()
        stale = []
        if a.reread_max_returned > 0: stale += reg.stale_receipts(fin, before_ret, a.reread_max_returned, prone=True)       # returned to the hospital: the receipts most likely to be corrected
        if a.reread_max > 0: stale += reg.stale_receipts(fin, before, a.reread_max, prone=False)
        stale += [r for r in rule_rows if r['receipt_id'] not in {x['receipt_id'] for x in stale}]
        ctx.recheck = {r['receipt_id'] for r in stale}
        stale_dec = {r['decree_number'] for r in stale}
        have = {d for d, _ in todo}
        for d in decrees:
            if d in stale_dec and d not in have: todo.append((d, cards[d])); have.add(d); skipped = [x for x in skipped if x != d]
        for r in stale:
            d = r['decree_number']
            if d not in have: todo.append((d, {'patient_id': r.get('patient_id'), 'card': None, 'sig': None})); have.add(d); decrees.append(d)
        n_ret = sum(1 for r in stale if str(r.get('status') or '').startswith('R'))
        ctx.log(f'{len(ctx.recheck)} editable receipts are re-read in {len(stale_dec)} decrees: {n_ret} returned (not read for {a.reread_days_returned}+ days, cap {a.reread_max_returned}) '
                f'+ {len(ctx.recheck) - n_ret} others (not read for {a.reread_days}+ days, cap {a.reread_max})')
    ctx.log(f'{len(decrees)} decrees on the cards: {len(skipped)} unchanged since the last look (skipped), {len(todo)} to check')
    return decrees, todo, skipped

def departed_decrees(a, ctx, reg, decrees):
    if a.no_departed: return []
    dep = reg.open_receipts(decrees, set(a.final_statuses), a.max_departed)
    dd = {}
    for r in dep: dd.setdefault(r['decree_number'], {'patient_id': r.get('patient_id'), 'card': None, 'sig': None})
    if dd: ctx.log(f'following {len(dd)} decrees whose receipts left the cards (status sweep, max {a.max_departed} receipts)')
    return list(dd.items())

def emit_outputs(prefix, **kv):
    """GitHub Actions step outputs, prefixed with the site so the two sites never overwrite each other"""
    txt = ''.join(f'{prefix}_{k}={v}\n' for k, v in kv.items())
    print(txt, end='', flush=True)
    out = os.environ.get('GITHUB_OUTPUT')
    if out:
        with open(out, 'a', encoding='utf-8') as fh: fh.write(txt)

def make_batches(work, per_batch, max_batches):
    """work = [(decree, meta, receipts_to_read)].  All receipts of one decree stay in ONE batch; batches are filled evenly (largest decree first,
    each to the least-loaded batch) because the run ends when the slowest worker ends. Batch count = ceil(load / per_batch), capped at max_batches."""
    if not work: return []
    w = lambda r: r + 0.2                                                   # a decree with nothing to read still costs its receipt-list request
    n = min(max_batches, max(1, math.ceil(sum(w(r) for _, _, r in work) / max(1, per_batch))), len(work))
    batches, load = [[] for _ in range(n)], [0.0] * n
    for d, m, r in sorted(work, key=lambda x: (-x[2], x[0])):
        i = min(range(n), key=load.__getitem__); batches[i].append([d, m]); load[i] += w(r)
    return [b for b in batches if b]

def prefetch_lists(a, ctx, smc, decrees):
    """The planning phase waits for ONE receipt-list request per decree, one after the other.  With --plan-sessions N the same requests are made by N independent
    logged-in sessions (as the parallel workers already do).  Only the READING is parallel: every decision is still taken afterwards, one chunk at a time, by
    decide_chunk - so the plan is identical to a single session's.  -> {decree: list | None}"""
    n = max(1, int(a.plan_sessions)); sessions = [smc]
    for i in range(n - 1):
        try:
            if EXTRA_SESSION_FACTORY: sm = EXTRA_SESSION_FACTORY()
            else:
                cred = credentials(a.site); base, hid, htype = site_settings(a.site)
                sm = SMC(base, cred[0], cred[1], hid, htype, sleep=a.sleep); time.sleep(random.uniform(3, 10))
                if not sm.login_retry(a.login_attempts): sm = None
        except Exception as e: sm = None; ctx.log(f'   extra planning session {i + 2} could not start ({str(e)[:100]})')
        if sm is not None: sessions.append(sm)
    ctx.log(f'   reading {len(decrees):,} receipt lists with {len(sessions)} session(s)')
    out, errs = {}, []
    def work(k):
        for d in decrees[k::len(sessions)]:
            if errs: return
            try: out[d] = sessions[k].receipts_list(d)
            except FetchFailed as e: errs.append(e); return
            except Exception: out[d] = None                       # decide_chunk records it as 'receipt list not readable'
    with ThreadPoolExecutor(len(sessions)) as ex: list(ex.map(work, range(len(sessions))))
    if errs: raise errs[0]
    smc.requests_made += sum(getattr(s, 'requests_made', 0) for s in sessions[1:])
    return out

def run_plan(a, ctx, smc, store, reg, t0):
    """PHASE 1 (one session): which decrees have anything to do?  Receipts whose number AND value already match the database are never read again.
    Writes plan_<site>.json (batches for the parallel workers + the dashboard figures for the final verification)."""
    status, err, work, skipped, clean_n = 'ok', None, [], [], 0
    def decide_all(items, remember):
        nonlocal clean_n
        pre = prefetch_lists(a, ctx, smc, [d for d, _ in items]) if (getattr(a, 'plan_sessions', 1) or 1) > 1 and len(items) > 2 * a.chunk else None
        for c in chunks(items, a.chunk):
            err0 = len(ctx.errors)
            lists, _, _, plan, _ = decide_chunk(ctx, smc, store, reg, c, pre)
            bad = {e['decree_number'] for e in ctx.errors[err0:]}
            reads, nonsame = {}, set()
            for decree, meta, rec, action, old in plan:
                if action != 'SAME': nonsame.add(decree)
                if action in NEEDS_READ: reads[decree] = reads.get(decree, 0) + 1
            clean = []
            for d, m in c:
                if d not in lists or d in bad: continue
                if d in nonsame: work.append((d, m, reads.get(d, 0)))
                elif m.get('sig'): clean.append({'decree_number': d, 'sig': m['sig'], 'receipts_n': len(lists[d]), 'checked_at': ctx.today.isoformat(), 'source_site': ctx.site})
            clean_n += len(clean)
            if remember and clean and ctx.write: reg.upsert_decrees(clean); reg.commit()      # fully matching decrees are remembered: tomorrow they cost nothing
            ctx.log(f'   … {sum(ctx.count.values()):,} receipts compared | ' + ', '.join(f'{k} {v}' for k, v in sorted(ctx.count.items())) + f' | decrees with work: {len(work)}')
    try:
        decrees, todo, skipped = select_decrees(a, ctx, smc, reg, store)
        decide_all(todo, True)
        decide_all(departed_decrees(a, ctx, reg, decrees), False)
    except FetchFailed as e:
        status, err = 'failed', f'RUN STOPPED (planning): {e}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err}); ctx.log(err)
    except Exception as e:
        import traceback; traceback.print_exc()
        status, err = 'failed', f'{type(e).__name__}: {str(e)[:300]}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err})
    if status == 'ok' and ctx.errors: status = 'partial'
    if status != 'failed': snapshot_step(a, ctx, smc)
    batches = make_batches(work, a.per_batch, a.max_batches)
    doc = {'site': a.site, 'run_id': ctx.run_id, 'status': status, 'error': err, 't_start': t0, 'cards': list(a.cards), 'reconcile': bool(a.reconcile),
           'batches': batches, 'dash': ctx.dash, 'card_info': ctx.card_info, 'skipped': skipped, 'count': ctx.count, 'errors': ctx.errors[:50],
           'decrees_with_work': len(work), 'decrees_all_matching': clean_n, 'recheck': sorted(ctx.recheck), 'snapshot': ctx.snapshot}
    path = a.plan_out or f'plan_{a.site}.json'
    with open(path, 'w', encoding='utf-8') as fh: json.dump(doc, fh, ensure_ascii=False)
    emit_outputs(a.site, count=len(batches), matrix=json.dumps([{'idx': i, 'name': f'batch-{i + 1}'} for i in range(len(batches))]), plan='true')
    ctx.log('\n' + '=' * 70)
    ctx.log(f"[{a.site}] PLAN: " + (', '.join(f'{k} {v}' for k, v in sorted(ctx.count.items())) or 'no receipts') +
            f" | {len(skipped)} decrees skipped unchanged | {clean_n} decrees fully matching the database | {len(work)} decrees to investigate in {len(batches)} parallel session(s) | status {status}")
    for i, b in enumerate(batches): ctx.log(f'   batch-{i + 1}: {len(b)} decrees')
    if a.report and ctx.actions: pd.DataFrame(ctx.actions).to_csv(a.report, index=False, encoding='utf-8-sig'); ctx.log(f'report written: {a.report}')
    return 0

def run_work(a, ctx, plan, smc, store, reg, t0):
    """PHASE 2 (one of several parallel sessions): investigate this batch's decrees. Receipts that match the database are still not read."""
    batch = plan['batches'][a.batch] if a.batch < len(plan['batches']) else []
    todo = [(d, m) for d, m in batch]
    ctx.log(f'worker {a.batch + 1}: {len(todo)} decrees to investigate')
    status, err = 'ok', None
    try:
        for c in chunks(todo, a.chunk):
            process_chunk(ctx, smc, store, reg, c)
            ctx.log(f'   … {sum(ctx.count.values()):,} receipts looked at so far | ' + ', '.join(f'{k} {v}' for k, v in sorted(ctx.count.items())))
    except FetchFailed as e:
        status, err = 'failed', f'RUN STOPPED: {e}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err}); ctx.log(f'{err}\nEverything finished so far is saved; the next run continues.')
    except Exception as e:
        import traceback; traceback.print_exc()
        status, err = 'failed', f'{type(e).__name__}: {str(e)[:300]}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err})
    if status == 'ok' and ctx.errors: status = 'partial'
    return write_result(a, ctx, smc, t0, len(todo), status, err)

def write_result(a, ctx, smc, t0, n_decrees, status, err):
    res = {'site': ctx.site, 'batch': a.batch, 'status': status, 'error': err, 'decrees': n_decrees, 'count': ctx.count, 'requests': smc.requests_made,
           'n_new': ctx.n_new, 'n_changed': ctx.n_changed, 'n_removed': ctx.n_removed, 'n_source': ctx.n_source,
           'v_new': ctx.v_new, 'v_changed': ctx.v_changed, 'v_removed': ctx.v_removed, 'late': ctx.late, 'late_value': ctx.late_value,
           'no_date': ctx.no_date, 'no_date_value': ctx.no_date_value, 'by_month': ctx.by_month,
           'min_new_date': min(ctx.new_dates) if ctx.new_dates else None, 'max_new_date': max(ctx.new_dates) if ctx.new_dates else None,
           'errors': ctx.errors[:50], 'seconds': round(time.time() - t0, 1),
           'dash': ctx.dash}              # receipt totals as listed by the dashboard WHEN THIS WORKER READ THEM (minutes after the plan): the final check compares against these
    path = a.result or f'result_{ctx.site}_{a.batch}.json'
    with open(path, 'w', encoding='utf-8') as fh: json.dump(res, fh, ensure_ascii=False)
    ctx.log('\n' + '=' * 70)
    ctx.log(f"[{ctx.site}] worker {a.batch + 1}: " + (', '.join(f'{k} {v}' for k, v in sorted(ctx.count.items())) or 'nothing') + f" | decrees {n_decrees} | SMC requests {smc.requests_made}")
    ctx.log(f"ledger lines: NEW {ctx.n_new:,} ({ctx.v_new:,.0f}) | CHANGED {ctx.n_changed:,} ({ctx.v_changed:,.0f}) | REMOVED {ctx.n_removed:,} ({ctx.v_removed:,.0f})")
    for e in ctx.errors[:15]: ctx.log(f"   ERROR {e['decree_number']} {e['receipt_id']}: {e['why']}")
    ctx.log(f'done in {time.time() - t0:.0f}s (status {status}, result {path})')
    return 1 if status == 'failed' else 0

def run(a, smc=None, store=None, reg=None):
    t0 = time.time()
    if a.phase == 'finalize': return run_finalize(a, store, reg, t0)
    ctx = new_ctx(a)
    if a.read_all: a.deep = True      # every decree is listed and every editable receipt on it is opened
    if a.date_from is None: a.date_from = dt.date.fromisoformat(DATE_FROM_DEFAULT[a.site])
    if a.date_to is None: a.date_to = ctx.today + dt.timedelta(days=1)
    if isinstance(a.cards, str): a.cards = [c.strip() for c in a.cards.split(',') if c.strip()]
    if a.reconcile:
        a.cards = list(dict.fromkeys(list(a.cards) + ALL_CARDS)); a.deep = True       # every tab, every decree
    ctx.cards_used = list(a.cards)
    ctx.log(f'=== site: {a.site} | phase {a.phase} | cards {",".join(a.cards)} | from {a.date_from} to {a.date_to}{" | RECONCILE" if a.reconcile else ""}')

    store = store or (L.MemoryStore(a.state_dir) if a.store == 'local' else L.SupabaseStore())
    reg = reg or (LocalRegistry(a.state_dir, a.site) if a.store == 'local' else SupabaseRegistry(store, a.site))
    if ctx.write and hasattr(reg, 'preflight'): reg.preflight()
    if ctx.write and a.phase in ('work', 'all'):
        try:
            L.set_overrides(store.load_overrides())
            if L.OVERRIDES: ctx.log(f'   {len(L.OVERRIDES)} manual notes correction(s) in force')
        except Exception as e: ctx.log(f'WARNING: manual notes corrections could not be read ({str(e)[:120]}) - the parser result is used')
        try:
            L.set_note_rules(store.load_rules())
            if L.NOTE_RULES: ctx.log(f'   {len(L.NOTE_RULES)} notes rule(s) in force')
        except Exception as e: ctx.log(f'WARNING: notes rules could not be read ({str(e)[:120]}) - the parser result is used')
    plan = None
    if a.phase == 'work':
        with open(a.plan, encoding='utf-8') as fh: plan = json.load(fh)
        ctx.run_id = plan['run_id']; ctx.recheck = set(plan.get('recheck') or [])
    if smc is None: smc = connect(a, ctx)
    if ctx.fatal:
        ctx.log('FATAL: ' + ctx.fatal)
        class _Dead: requests_made = 0
        if a.phase == 'work': return write_result(a, ctx, _Dead(), t0, 0, 'failed', ctx.fatal)
        if a.phase == 'plan': emit_outputs(a.site, count=0, matrix='[]', plan='false')
        return finish(a, ctx, store, reg, _Dead(), t0, 0, [], 'failed', ctx.fatal)
    if a.phase == 'plan': return run_plan(a, ctx, smc, store, reg, t0)
    if a.phase == 'work': return run_work(a, ctx, plan, smc, store, reg, t0)

    todo, skipped_ds, status, err = [], [], 'ok', None
    try:
        decrees, todo, skipped_ds = select_decrees(a, ctx, smc, reg, store)
        for c in chunks(todo, a.chunk):
            process_chunk(ctx, smc, store, reg, c)
            ctx.log(f'   … {sum(ctx.count.values()):,} receipts looked at so far | ' + ', '.join(f'{k} {v}' for k, v in sorted(ctx.count.items())))
        for c in chunks(departed_decrees(a, ctx, reg, decrees), a.chunk): process_chunk(ctx, smc, store, reg, c)
    except FetchFailed as e:
        status, err = 'failed', f'RUN STOPPED: {e}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err})
        ctx.log(f'RUN STOPPED SAFELY: {e}\nEverything finished so far is saved; the next run continues.')
    except Exception as e:                                               # database / parsing problem: still leave a 'failed' row for the monitor
        import traceback; traceback.print_exc()
        status, err = 'failed', f'{type(e).__name__}: {str(e)[:300]}'
        ctx.errors.append({'receipt_id': '', 'decree_number': '', 'why': err})
    if status == 'ok' and ctx.errors: status = 'partial'
    if status != 'failed': snapshot_step(a, ctx, smc)
    return finish(a, ctx, store, reg, smc, t0, len(todo), skipped_ds, status, err)

def verify(ctx, store, reg, skipped_ds):
    """dashboard figures vs the ledger AFTER the writes.  Decrees skipped as 'unchanged' are checked against the totals the registry saw last time.
    Every difference is CLASSIFIED (sf_sync_audit.classify_difference): what the ledger can not be blamed for (SMC lists a receipt with no item rows, SMC's own page
    does not add up to its list) is EXPLAINED - recorded in sfi_verify_diffs and shown, not red and not re-read for ever; our own faults stay red.
    Σ dashboard = Σ ledger + Σ explained + Σ unexplained, always."""
    dash = dict(ctx.dash)
    if skipped_ds:
        for r in reg.receipts_of_decrees(skipped_ds):
            if not r.get('removed_at') and r.get('receipt_value') is not None and r['receipt_id'] not in dash:
                dash[r['receipt_id']] = {'card': r.get('card') or '?', 'decree': r['decree_number'], 'total': float(r['receipt_value'])}
    led = ledger_view(store, list(dash))
    cards, verified, diff = audit.verify_cards(dash, led)
    bad_all = [rid for rid, d in dash.items() if not (led.get(rid) or {}).get('lines') or abs(float(d['total']) - float(led[rid]['value'])) > audit.TOL_RECEIPT]
    regmap = reg.receipts_by_ids(bad_all) if bad_all else {}
    ctx.bad, ctx.bad_detail, ctx.diff_rows, ex_by_class, ex_value, un_value = [], [], [], {}, 0.0, 0.0
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for rid in bad_all:
        d = dash[rid]; l = led.get(rid) or {}; has = bool(l.get('lines'))
        klass, why = audit.classify_difference(d['total'], regmap.get(rid), l if has else {})
        dv, lv = float(d['total']), (float(l['value']) if has else 0.0)
        reg_row = regmap.get(rid) or {}
        ctx.diff_rows.append({'site': ctx.site, 'receipt_id': str(rid), 'decree_number': d.get('decree'), 'card': d.get('card'), 'dash_total': round(dv, 2), 'ledger_value': round(lv, 2),
                              'ledger_lines': int(l.get('lines') or 0), 'items_count': reg_row.get('items_count'), 'items_value': reg_row.get('items_value'),
                              'class': klass, 'explained': klass in audit.EXPLAINED, 'why': why, 'run_id': ctx.run_id, 'checked_at': now})
        c = cards.setdefault(d.get('card') or '?', {'dash_receipts': 0, 'dash_value': 0.0, 'ledger_receipts': 0, 'ledger_value': 0.0, 'missing': 0, 'mismatched': 0})
        if klass in audit.EXPLAINED:
            k = 'explained_missing' if not has else 'explained_mismatched'; c[k] = int(c.get(k) or 0) + 1
            ex_by_class[klass] = ex_by_class.get(klass, 0) + 1; ex_value += abs(dv - lv)
        else:
            ctx.bad.append(rid); un_value += abs(dv - lv)
            ctx.bad_detail.append((rid, d.get('card'), d.get('decree'), dv, (lv if has else None)))
    verified = bool(cards) and not ctx.bad
    ctx.explained_n, ctx.explained_value, ctx.explained_by_class = sum(ex_by_class.values()), round(ex_value, 2), ex_by_class
    cards['_dash'] = ctx.card_info
    cards['_explained'] = {'receipts': ctx.explained_n, 'value': ctx.explained_value, 'by_class': ex_by_class}
    if ctx.write:
        try: store.replace_diffs(ctx.site, ctx.diff_rows)              # the integrity screen reads this table; a failure here is only a warning
        except Exception as e: ctx.log(f'WARNING: sfi_verify_diffs could not be written ({str(e)[:120]}) - run sfi_migration.sql')
    return cards, verified, round(un_value, 2)

def log_bad(ctx):
    for rid, card, dec, d, l in sorted(getattr(ctx, 'bad_detail', []), key=lambda x: -abs(x[3] - (x[4] or 0)))[:20]:
        ctx.log(f"   differs: receipt {rid} (decree {dec}, card {card}): dashboard {d:,.2f} | ledger " + (f'{l:,.2f} (Δ {l - d:+,.2f})' if l is not None else 'no lines'))

def log_explained(ctx):
    if getattr(ctx, 'explained_n', 0):
        ctx.log(f"EXPLAINED [{ctx.site}]: {ctx.explained_n} receipt(s) differ from the dashboard for SMC-side reasons {ctx.explained_by_class} (Σ {ctx.explained_value:,.2f}) - listed in sfi_verify_diffs, not red")
        for r in sorted([x for x in ctx.diff_rows if x['explained']], key=lambda x: -abs(x['dash_total'] - x['ledger_value']))[:10]:
            ctx.log(f"   explained: receipt {r['receipt_id']} (decree {r['decree_number']}, card {r['card']}) {r['class']}: dashboard {r['dash_total']:,.2f} | ledger {r['ledger_value']:,.2f} - {r['why']}")

def self_heal(ctx, reg):
    """receipts whose ledger total still differs from the dashboard are made 'unknown' in the registry, so the NEXT run reads them again (verification alone only reported them)"""
    if not ctx.bad or not ctx.write: return
    try:
        reg.reset_receipts(ctx.bad[:3000]); reg.commit()
        ctx.log(f'SELF-HEAL [{ctx.site}]: {len(ctx.bad)} receipt(s) do not match the dashboard - queued to be read again on the next run')
    except Exception as e: ctx.log(f'WARNING: self-heal could not run ({str(e)[:150]})')

def record_run(store, entry):
    if store.name == 'local': store.write_log(entry)
    else: audit.Client().post('audit_sf_ingest_log', [entry])

def load_actions(store, run_id, site):
    """the per-receipt rows the parallel workers saved for this run"""
    if store.name == 'local': return [x for x in store.actions if str(x.get('run_id')) == str(run_id) and x.get('site') == site]
    out, off = [], 0
    while True:
        rows = store._req('GET', f'audit_sf_ingest_actions?select=*&run_id=eq.{run_id}&site=eq.{site}&order=id.asc&limit=1000&offset={off}').json(); out += rows
        if len(rows) < 1000: return out
        off += 1000

def write_summary(ctx, title, status, verified, diff):
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summ: return
    c = ctx.count
    with open(summ, 'a', encoding='utf-8') as fh:
        fh.write(f"### {title} — {ctx.site.upper()} site — {status}\n| receipts | n |\n|---|---:|\n" + ''.join(f'| {k} | {v} |\n' for k, v in sorted(c.items())) +
                 f"\n| ledger lines | n | value |\n|---|---:|---:|\n| new | {ctx.n_new:,} | {ctx.v_new:,.0f} |\n| changed | {ctx.n_changed:,} | {ctx.v_changed:,.0f} |\n"
                 f"| removed | {ctx.n_removed:,} | {ctx.v_removed:,.0f} |\n\nerrors: {len(ctx.errors)} | dashboard = ledger: {verified} (Σ diff {diff})\n")

def record_entry(a, ctx, store, aud, status, err, cards, verified, diff, t0):
    """ONE audit_sf_ingest_log row for the site's run (always - a quiet day is also a recorded day), refresh of the daily table, banner meta."""
    c = ctx.count
    entry = audit.summarize(aud, site=ctx.site, run_id=ctx.run_id, mode='receipts', lines_in_source=ctx.n_source, cards=cards, verified=verified, verify_diff=diff,
                            reconcile=ctx.reconcile, duration_s=time.time() - t0, status=status, error=err, late_days=ctx.late_days,
                            source=f'SMC dashboard ({ctx.site}): ' + ','.join(ctx.cards_used),
                            note=(a.note + ' | ' if a.note else '') + 'receipts: ' + ', '.join(f'{k} {v}' for k, v in sorted(c.items())) + (f' | errors {len(ctx.errors)}' if ctx.errors else ''))
    entry['lines_removed'] = max(entry['lines_removed'], int(ctx.n_removed))
    entry.update(late_lines=ctx.late, late_value=round(ctx.late_value, 2), by_month=ctx.by_month,
                 min_new_date=min(ctx.new_dates) if ctx.new_dates else None, max_new_date=max(ctx.new_dates) if ctx.new_dates else None)
    try:
        record_run(store, entry)
        if ctx.n_new or ctx.n_changed or ctx.n_removed:
            try: store.refresh_daily()
            except Exception as e: ctx.log(f'WARNING: refresh_sf_service_daily failed ({str(e)[:120]}); run  select refresh_sf_service_daily();  in the SQL editor')
        lr = {k: entry[k] for k in ('run_id', 'lines_new', 'lines_changed', 'lines_removed', 'value_new')}
        now = dt.datetime.now().strftime('%Y-%m-%dT%H:%M:%S'); patch = {'built_at': now, 'mode': 'receipts', 'last_run': lr, f'last_run_{ctx.site}': {**lr, 'status': status, 'verified': verified, 'at': now}}
        tv, tl = ledger_totals(store)           # the banner used to keep the total of the last Excel push next to a fresh date
        if tv is not None: patch['total'] = tv
        if tl is not None: patch['lines'] = tl
        if tv is not None or tl is not None: patch['totals_at'] = now
        update_meta(store, patch)
        store.commit()
    except Exception as e:
        ctx.log(f'ERROR: could not write the run log ({str(e)[:200]})'); return 'failed'
    return status

def finish(a, ctx, store, reg, smc, t0, n_decrees, skipped_ds, status, err):
    """single-process run (--phase all) and the 'could not even log in' case of the plan phase"""
    mode = 'plan' if ctx.plan_only else ('dry-run' if a.dry_run else 'receipts')
    c = ctx.count
    ctx.log('\n' + '=' * 70)
    ctx.log(f"[{a.site}] receipts: " + (', '.join(f'{k} {v}' for k, v in sorted(c.items())) or 'none') + f" | decrees read: {n_decrees} | SMC requests: {smc.requests_made}")
    if not ctx.plan_only:
        ctx.log(f"ledger lines: NEW {ctx.n_new:,} ({ctx.v_new:,.0f}) | CHANGED {ctx.n_changed:,} ({ctx.v_changed:,.0f}) | REMOVED {ctx.n_removed:,} ({ctx.v_removed:,.0f}) | "
                f"late new (> {ctx.late_days} d old) {ctx.late:,} ({ctx.late_value:,.0f})")
        if ctx.no_date: ctx.log(f'   {ctx.no_date} lines with an unreadable dispensing date were not stored ({ctx.no_date_value:,.0f})')
    for e in ctx.errors[:15]: ctx.log(f"   ERROR {e['decree_number']} {e['receipt_id']}: {e['why']}")
    if len(ctx.errors) > 15: ctx.log(f'   … and {len(ctx.errors) - 15} more')
    if a.report and ctx.actions: pd.DataFrame(ctx.actions).to_csv(a.report, index=False, encoding='utf-8-sig'); ctx.log(f'report written: {a.report}')
    cards = verified = diff = None
    write_snapshot(store, ctx.snapshot, ctx, a.state_dir)
    if ctx.write and status != 'failed':
        try:
            cards, verified, diff = verify(ctx, store, reg, skipped_ds)
            ctx.log(f"VERIFY [{a.site}]: dashboard vs ledger -> {'MATCH' if verified else 'MISMATCH'} (Σ|diff| {diff:,.2f}) " +
                    ' | '.join(f"{k}: dash {v['dash_receipts']} / ledger {v['ledger_receipts']} (missing {v['missing']}, differs {v['mismatched']})" for k, v in cards.items() if not k.startswith('_')))
            log_bad(ctx); log_explained(ctx); self_heal(ctx, reg)
        except Exception as e:
            ctx.log(f'WARNING: verification could not run ({str(e)[:150]})'); cards = verified = diff = None
    write_summary(ctx, f'SF receipts sync — {mode}', status, verified, diff)
    if ctx.write: status = record_entry(a, ctx, store, ctx.aud, status, err, cards, verified, diff, t0)
    ctx.log(f'done in {time.time() - t0:.0f}s (run_id {ctx.run_id}, status {status})')
    if status == 'failed': return 1
    return 3 if (ctx.errors and not a.allow_errors) else 0

def run_finalize(a, store, reg, t0):
    """PHASE 3 (one session, after all workers): merge the workers' results, check dashboard == ledger, write the ONE log row of the site."""
    with open(a.plan, encoding='utf-8') as fh: plan = json.load(fh)
    a.site = plan['site']; ctx = new_ctx(a, plan['run_id']); ctx.write = True
    ctx.dash, ctx.card_info, ctx.count, ctx.cards_used, ctx.reconcile = plan['dash'], plan['card_info'], dict(plan['count']), plan['cards'], plan['reconcile']
    store = store or (L.MemoryStore(a.state_dir) if a.store == 'local' else L.SupabaseStore())
    reg = reg or (LocalRegistry(a.state_dir, a.site) if a.store == 'local' else SupabaseRegistry(store, a.site))
    files = sorted(glob.glob(os.path.join(a.results_dir, f'result_{a.site}_*.json')))
    res = []
    for f in files:
        with open(f, encoding='utf-8') as fh: res.append(json.load(fh))
    ctx.errors = list(plan['errors'])
    write_snapshot(store, plan.get('snapshot'), ctx, a.state_dir)
    for r in res: ctx.dash.update(r.get('dash') or {})       # a receipt edited between the plan and its worker's read is compared with the newer total, not the plan's
    for r in res:
        ctx.n_new += r['n_new']; ctx.n_changed += r['n_changed']; ctx.n_removed += r['n_removed']; ctx.n_source += r['n_source']
        ctx.v_new += r['v_new']; ctx.v_changed += r['v_changed']; ctx.v_removed += r['v_removed']; ctx.late += r['late']; ctx.late_value += r['late_value']
        ctx.no_date += r['no_date']; ctx.no_date_value += r['no_date_value']; ctx.errors += r['errors']
        for m, o in (r['by_month'] or {}).items():
            t = ctx.by_month.setdefault(m, {'lines': 0, 'value': 0.0}); t['lines'] += o['lines']; t['value'] = round(t['value'] + o['value'], 2)
        ctx.new_dates += [d for d in (r['min_new_date'], r['max_new_date']) if d]
    status, err = plan['status'], plan.get('error')
    wanted = len(plan['batches'])
    if a.workers_result in ('failure', 'cancelled') or len(res) < wanted or any(r['status'] == 'failed' for r in res):
        if status != 'failed': status = 'partial'
        err = err or f'{wanted - len([r for r in res if r["status"] != "failed"])} of {wanted} parallel session(s) did not finish - everything they saved is kept and the next run continues'
    elif status == 'ok' and ctx.errors: status = 'partial'
    if ctx.errors and not err: err = f"{len(ctx.errors)} receipt(s) could not be read: {ctx.errors[0]['why']}"
    rows = load_actions(store, ctx.run_id, a.site)
    aud = [audit.action(x['receipt_id'], x['action'], card=x.get('card_flag'), decree=x.get('decree_number'), lines=x.get('lines'), units=x.get('units'),
                        before=x.get('value_before'), after=x.get('value_after'), note=x.get('note')) for x in rows]
    cards = verified = diff = None
    try:
        cards, verified, diff = verify(ctx, store, reg, plan['skipped'])
        ctx.log(f"VERIFY [{a.site}]: dashboard vs ledger -> {'MATCH' if verified else 'MISMATCH'} (Σ|diff| {diff:,.2f}) " +
                ' | '.join(f"{k}: dash {v['dash_receipts']} / ledger {v['ledger_receipts']} (missing {v['missing']}, differs {v['mismatched']})" for k, v in cards.items() if not k.startswith('_')))
        log_bad(ctx); log_explained(ctx); self_heal(ctx, reg)
    except Exception as e:
        ctx.log(f'WARNING: verification could not run ({str(e)[:150]})')
    ctx.t_note = None
    t_start = plan.get('t_start') or t0
    write_summary(ctx, 'SF receipts sync — final', status, verified, diff)
    status = record_entry(a, ctx, store, aud, status, err, cards, verified, diff, t_start)
    ctx.log(f'FINAL [{a.site}] status {status}: receipts new {sum(1 for x in aud if x["action"] == "new")}, changed {sum(1 for x in aud if x["action"] == "changed")}, '
            f'removed {sum(1 for x in aud if x["action"] == "removed")}, backfill {sum(1 for x in aud if x["action"] == "backfill")} | {len(res)}/{wanted} worker results')
    if status == 'failed': return 1
    return 3 if (status == 'partial' and not a.allow_errors) else 0

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='Dashboard-driven daily feed of the State-fund line ledger (NEW and OLD SMC site).')
    ap.add_argument('--site', choices=['new', 'old'], default='new', help='which SMC dashboard to read (old uses SMC_OLD_USERNAME / SMC_OLD_PASSWORD)')
    ap.add_argument('--phase', choices=['all', 'plan', 'work', 'finalize'], default='all',
                    help='all = one process (default) | plan = decide what must be read, split it into batches | work = investigate one batch (run several in parallel) | finalize = verify + write the run log')
    ap.add_argument('--plan', default='', help='work / finalize: the plan JSON written by --phase plan')
    ap.add_argument('--plan-out', default='', help='plan: where to write the plan (default plan_<site>.json)')
    ap.add_argument('--batch', type=int, default=0, help='work: which batch of the plan (0-based)')
    ap.add_argument('--result', default='', help='work: result JSON path (default result_<site>_<batch>.json)')
    ap.add_argument('--results-dir', default='results', help='finalize: folder holding the result_<site>_*.json files of the workers')
    ap.add_argument('--workers-result', default='', help='finalize: outcome of the worker jobs (success / failure / cancelled / skipped)')
    ap.add_argument('--per-batch', type=int, default=120, help='plan: about this many receipts to read per parallel session')
    ap.add_argument('--max-batches', type=int, default=8, help='plan: hard ceiling on parallel sessions per site')
    ap.add_argument('--stagger', type=float, default=0, help='work: wait a random 0..N seconds before logging in (sessions do not all log in in the same second)')
    ap.add_argument('--plan-sessions', type=int, default=1, help='plan: read the receipt lists with this many parallel logged-in sessions (1 = as before). Decisions are identical.')
    ap.add_argument('--login-attempts', type=int, default=6, help='login tries; a refused login is retried after 10-20 s')
    ap.add_argument('--reconcile', action='store_true', help='follow EVERY dashboard tab, re-check every decree, and add receipts missing from the loaded data (action "backfill")')
    ap.add_argument('--backfill-days', type=int, default=14, help='with --reconcile: a NEW receipt registered earlier than this many days ago is logged as "backfill" (absent from the loaded data)')
    ap.add_argument('--cards', default=DEFAULT_CARDS, help='dashboard card flags to follow (P pending, R01 returned, A02/A0 under review ...)')
    ap.add_argument('--date-from', default=None, type=lambda s: dt.date.fromisoformat(s), help='default: 2026-01-09 for the new site, 0001-11-09 (= all) for the old one')
    ap.add_argument('--date-to', default=None, type=lambda s: dt.date.fromisoformat(s), help='default: tomorrow')
    ap.add_argument('--store', choices=['supabase', 'local'], default='supabase')
    ap.add_argument('--state-dir', default='sf_state')
    ap.add_argument('--dry-run', action='store_true', help='read everything, show the line diff, write nothing')
    ap.add_argument('--plan-only', action='store_true', help='only scan the cards + receipt lists and say what would be read')
    ap.add_argument('--deep', action='store_true', help='check every decree even if its card row is unchanged')
    ap.add_argument('--read-all', action='store_true', help='open EVERY editable receipt on the cards in this run (edits, removals, quantities)')
    ap.add_argument('--deep-days', type=int, default=7, help='a decree is re-checked at least this often even when unchanged')
    ap.add_argument('--no-discover', dest='discover', action='store_false', help='do not read the dashboard counts; follow exactly --cards')
    ap.add_argument('--reread-days', type=int, default=5, help='an editable receipt (not approved) whose total is unchanged is still re-read after this many days (date / notes edits)')
    ap.add_argument('--reread-max', type=int, default=300, help='at most this many such re-reads per run and site (0 = off)')
    ap.add_argument('--reread-days-returned', type=int, default=2, help='a RETURNED receipt (status R*, sent back to the hospital for correction) is re-read after this many days - they are the ones most likely to be edited')
    ap.add_argument('--reread-max-returned', type=int, default=400, help='at most this many returned-receipt re-reads per run and site, on top of --reread-max (0 = off)')
    ap.add_argument('--rule-reread-max', type=int, default=300, help='max receipts re-read per run because a notes rule was saved/changed (0 = off)')
    ap.add_argument('--no-snapshot', dest='snapshot', action='store_false', help='do not write the daily dashboard snapshot (audit_smc_snapshots)')
    ap.add_argument('--no-departed', action='store_true', help='do not follow receipts that left the cards')
    ap.add_argument('--max-departed', type=int, default=200)
    ap.add_argument('--final-statuses', default='M1', type=lambda s: [x.strip() for x in s.split(',') if x.strip()])
    ap.add_argument('--tol', type=float, default=0.01, help='totals closer than this count as equal')
    ap.add_argument('--late-days', type=int, default=L.LATE_DAYS_DEFAULT)
    ap.add_argument('--chunk', type=int, default=40, help='decrees processed (and saved) together')
    ap.add_argument('--limit-decrees', type=int, default=0, help='testing: only the first N decrees')
    ap.add_argument('--sleep', type=float, default=0.3)
    ap.add_argument('--report', default='', help='CSV with one row per receipt decision')
    ap.add_argument('--allow-errors', action='store_true', help='exit 0 even when some receipts could not be read')
    ap.add_argument('--note', default='')
    return ap.parse_args(argv)

if __name__ == '__main__':
    sys.exit(run(parse_args()))
