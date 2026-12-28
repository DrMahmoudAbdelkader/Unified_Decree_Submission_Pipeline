"""HIO portal worker, run by .github/workflows/hio.yml. It cannot upload attachments or submit an invoice.
  sync  : where is each approval on the site (pending invoices / new decisions / not found)
  check : compare the app's unclaimed dispensing with the pending invoice, change nothing
  apply : add only what is missing, then compare again
The repository is public: never print patient data, codes or page text."""
import base64, datetime as dt, io, os, re, sys, time
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

ORIGIN = "https://serviceprovider.hiocdis.org"
BASE = ORIGIN + "/serviceprovider/"
LOGIN_URL = BASE + "ProviderLogin.aspx"
C, I = "ctl00$ContentPlaceHolder1$", "ContentPlaceHolder1_"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
CAPTCHA_DIGITS, LOGIN_ATTEMPTS = 5, 5       # hard cap to avoid locking the account
_ocr = None

class Cancelled(Exception): pass
class SessionLost(Exception): pass

# ------------------------------------------------------------------ database
def db(method, path, **kw):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": "Bearer " + key, **kw.pop("headers", {})}
    r = requests.request(method, os.environ["SUPABASE_URL"] + "/rest/v1/" + path, headers=headers, timeout=60, **kw)
    r.raise_for_status()
    return r.json() if method == "GET" else None

def now(): return dt.datetime.now(dt.timezone.utc).isoformat()

def run_row(**change):
    """update the run record (also the heartbeat); stops the run if the user pressed cancel"""
    row = db("GET", "hio_run", params={"id": "eq.1", "select": "*"})[0]
    if row["status"] == "CANCEL" and change.get("status") != "CANCELLED": raise Cancelled()
    if change: db("PATCH", "hio_run", params={"id": "eq.1"}, json={**change, "updated_at": now()})
    return {**row, **change}

def job_row(approval_id, **row):
    db("POST", "hio_jobs", params={"on_conflict": "approval_id"}, headers={"Prefer": "resolution=merge-duplicates"},
       json={"approval_id": approval_id, "updated_at": now(), **row})

# ------------------------------------------------------------------ login (same logic as the proven extract script)
def make_soup(html): return BeautifulSoup(html, "html.parser")

def fields_from(root):
    out = {}
    for el in root.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name or (el.has_attr("disabled") and el.name != "input"): continue
        if el.name == "input":
            t = (el.get("type") or "text").lower()
            if t in ("submit", "button", "image", "file", "reset"): continue
            if t in ("checkbox", "radio"):
                if el.has_attr("checked"): out[name] = el.get("value", "on")
                continue
            out[name] = el.get("value", "")
        elif el.name == "select":
            if el.has_attr("multiple"): continue
            opts = el.find_all("option")
            chosen = [o for o in opts if o.has_attr("selected")]
            o = chosen[0] if chosen else (opts[0] if opts else None)
            if o is not None: out[name] = o.get("value", o.get_text(strip=True))
        else: out[name] = el.text or ""
    return out

def ocr_captcha(img_bytes):
    global _ocr
    import ddddocr
    from PIL import Image
    if _ocr is None: _ocr = ddddocr.DdddOcr(show_ad=False, beta=True)
    try:
        im = Image.open(io.BytesIO(img_bytes)).convert("L")
        im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
        buf = io.BytesIO(); im.save(buf, format="PNG"); payload = buf.getvalue()
    except Exception:
        payload = img_bytes
    try: return "".join(ch for ch in _ocr.classification(payload) if ch.isdigit())
    except Exception: return ""

def ask_app(img_bytes):
    """the extract script opens the image for typing; here the app shows it"""
    run_row(status="WAITING_CAPTCHA", captcha_image="data:image/png;base64," + base64.b64encode(img_bytes).decode(), captcha_answer=None)
    until = time.time() + 240
    while time.time() < until:
        time.sleep(3)
        answer = run_row()["captcha_answer"]
        if answer:
            run_row(status="RUNNING", captcha_image=None, captcha_answer=None)
            return answer
    raise RuntimeError("the OCR could not read the CAPTCHA and nobody typed it within 4 minutes")

class Site:
    def __init__(s):
        s.h = requests.Session(); s.page = None; s.url = None
        s.h.headers.update({"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"})

    def login(s, user, password):
        unreadable = 0
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            while True:
                r = s.h.get(LOGIN_URL, timeout=60); r.raise_for_status()
                soup = make_soup(r.text); form = fields_from(soup)
                img = soup.find("img", id="imgCaptcha") or next(
                    (i for i in soup.find_all("img") if "captcha" in (i.get("src") or "").lower()), None)
                img_url = urljoin(r.url, img["src"]) if img is not None and img.get("src") else \
                    urljoin(r.url, "CaptchaImage.ashx?t=%d" % int(time.time() * 1000))
                c = s.h.get(img_url, timeout=60, headers={"Referer": r.url}); c.raise_for_status()
                code = ocr_captcha(c.content)
                if len(code) == CAPTCHA_DIGITS: break
                unreadable += 1                       # a fresh image costs no login attempt
                if unreadable > 3: code = ask_app(c.content); break
            form.update({"__EVENTTARGET": "btnsave", "__EVENTARGUMENT": "",
                         "txtloginName": user, "txtpassword": password, "txtCaptcha": code})
            r = s.h.post(LOGIN_URL, data=form, timeout=60, allow_redirects=True, headers={"Referer": LOGIN_URL, "Origin": ORIGIN})
            r.raise_for_status()
            if "txtloginName" not in r.text and "ProviderLogin" not in r.url: return
            time.sleep(0.5)
        raise RuntimeError(f"login failed after {LOGIN_ATTEMPTS} attempts; stopped to avoid locking the account")

    # ------------------------------------------------------------ pages
    def _take(s, r):
        r.raise_for_status()
        if "ProviderLogin" in r.url: raise SessionLost()
        s.url, s.page = r.url, make_soup(r.text)
    def get(s, path): s._take(s.h.get(urljoin(BASE, path), timeout=120, headers={"Referer": BASE + "HomeHospital.aspx"}))
    def fields(s):
        d = fields_from(s.page)
        for e in s.page.select("input[disabled][name]"): d.pop(e["name"], None)   # as the browser does
        return d
    def post(s, target="", button=None, arg="", **changes):
        d = s.fields(); d.update({k if k.startswith("ctl00") else C + k: v for k, v in changes.items()})
        d["__EVENTTARGET"], d["__EVENTARGUMENT"] = (target if target.startswith("ctl00") else C + target) if target else "", arg
        if button:
            b = s.page.select_one(f'[name="{C + button}"]')
            if not b: raise RuntimeError(f"button {button} is not on the page")
            d[C + button] = b.get("value", "")
        s._take(s.h.post(s.url, data=d, timeout=600, headers={"Referer": s.url, "Origin": ORIGIN}))
    def pick(s, name, value): s.post(target=name, **{name: value})
    def options(s, name):
        return {o.get("value"): o.text.strip() for o in s.page.select(f'[name="{C + name}"] option') if o.get("value") not in (None, "0", "-1")}
    def table(s, tid):
        t = s.page.select_one("#" + I + tid)
        return [[c.get_text(" ", strip=True) for c in tr.find_all("td", recursive=False)] for tr in t.find_all("tr") if tr.find("td", recursive=False)] if t else []

# ------------------------------------------------------------------ portal steps
def base_number(number): return re.sub(r"_R\d+$", "", number.strip())

def search(site, page, date_from, date_to):
    """'عرض' for all branches on pending invoices or on new decisions; returns every row with its select position"""
    site.get(page)
    extra = {"txtna": "", "txtsearch": ""} if page.startswith("Request") else {}
    site.post(button="btnview", txtfrom=date_from, txtto=date_to, drpBranch="00000", drpCenter="0", DrPmain="-1", **extra)
    return site.table("grddecision")

def open_pending(site, number, issue_date):
    day = dt.date.fromisoformat(issue_date[:10])
    back = 90 if base_number(number) != number else 0       # an extension's base approval is older
    rows = search(site, "PenndingInvoiceAtProvider.aspx", (day - dt.timedelta(days=back)).isoformat(), (day + dt.timedelta(days=1)).isoformat())
    for n, row in enumerate(rows):
        if base_number(number) in row:
            site.post(target="grddecision", arg=f"Select${n}")
            if base_number(number) != number and not any(number in r for r in site.table("grdRenewed")):
                raise RuntimeError("this extension is not listed under its base approval")
            return True
    return False

def invoice_no(site):
    rows = site.table("grdInvoice"); return rows[0][0] if rows and rows[0] else ""

def number_(text):
    try: return float(str(text).replace(",", ""))
    except ValueError: return None

def on_invoice(site):
    """{(list, code): [quantity, price, name]} as the invoice shows them"""
    out = {}
    for kind, grid, qty, price in (("S", "grdextraservice", 4, 5), ("I", "grdExtraDrug", 5, 4)):
        for r in site.table(grid):
            if len(r) > max(qty, price) and r[2].isdigit():
                row = out.setdefault((kind, int(r[2])), [0.0, number_(r[price]), r[3]])
                row[0] += number_(r[qty]) or 0
    return out

def plan(lines):
    """{(list, code): {qty, price, name, category}} of the app's unclaimed dispensing"""
    parts = {}
    for l in lines: parts[l["purchase_id"]] = parts.get(l["purchase_id"], 0) + 1
    want = {}
    for l in lines:
        if not l["mapped"]: raise RuntimeError("an item has no HIO code")
        key = ("S" if l["hio_list"].lower().startswith("serv") else "I", int(l["hio_code"]))
        w = want.setdefault(key, {"qty": 0.0, "value": 0.0, "name": l["hio_item_name"], "category": l["category"], "priced": True})
        w["qty"] += float(l["quantity"]); w["value"] += float(l["quantity"]) * float(l["unit_price"])
        if parts[l["purchase_id"]] > 1: w["priced"] = False      # one app line split into several codes
    for w in want.values(): w["price"] = round(w["value"] / w["qty"], 3) if w["priced"] and w["qty"] else None
    return want

def compare(want, site_items):
    out = []
    for key in sorted(set(want) | set(site_items)):
        a, b = want.get(key), site_items.get(key)
        state = "missing" if not b else "extra" if not a else "qty" if abs(a["qty"] - b[0]) > 1e-6 else "ok"
        out.append({"list": key[0], "code": key[1], "name": a["name"] if a else b[2], "state": state,
                    "app_qty": a and a["qty"], "app_price": a and a["price"], "site_qty": b and b[0], "site_price": b and b[1]})
    return out

def add_service(site, code, qty, index):
    if not index:                                     # walk the site's category tree once
        for m in list(site.options("radMasterClass")):
            site.pick("radMasterClass", m)
            for c in list(site.options("drpClassification")):
                site.pick("drpClassification", c)
                index.update({v: (m, c) for v in site.options("drpservice")})
    if str(code) not in index: raise RuntimeError(f"service {code} is not offered by the site")
    m, c = index[str(code)]
    site.pick("radMasterClass", m); site.pick("drpClassification", c); site.pick("drpservice", str(code))
    site.post(target="btnAdd", txtServiceID=str(code), txtCount=f"{qty:g}")

def add_drug(site, code, qty, category):
    def save():
        site.pick("drpdrug", str(code)); site.post(button="btndrugsave", txtDrugCount=f"{qty:g}")
    if str(code) in site.options("drpdrug"): return save()
    for main in list(site.options("radDrugMain")):
        site.pick("radDrugMain", main)
        if str(code) in site.options("drpdrug"): return save()
        for value, label in list(site.options("drpSubDrugCLass").items()):
            if label != (category or "").strip(): continue
            site.pick("drpSubDrugCLass", value)
            if str(code) in site.options("drpdrug"): return save()
    raise RuntimeError(f"drug {code} not found under '{category}'")

# ------------------------------------------------------------------ modes
def sync(site, approvals):
    days = [dt.date.fromisoformat(a["issue_date"][:10]) for a in approvals.values()]
    first, last = (min(days) - dt.timedelta(days=90)).isoformat(), dt.date.today().isoformat()
    pending = search(site, "PenndingInvoiceAtProvider.aspx", first, last); run_row()
    new = search(site, "RequestByProviderId.aspx", first, last)
    if site.page.select_one(f'#{I}grddecision a[href*="Page$"]'): raise RuntimeError("the new-decisions list has pages: not handled")
    for approval_id, a in approvals.items():
        number = base_number(a["approval_number"])
        hit = next((r for r in pending if number in r), None)
        state = "PENDING" if hit else "NEW" if any(number in r for r in new) else "NOT_FOUND"
        job_row(approval_id, site_state=state, invoice_no=(hit[-1] or None) if hit else None)

def one(site, lines, apply, allow_extra, index):
    """returns the job fields for one approval"""
    want = plan(lines)
    if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]):
        return {"status": "NOT_PENDING", "log": ["not in pending invoices: run the site status update; a new decision must be accepted on the site first"]}
    inv = invoice_no(site)
    if not inv: return {"status": "NOT_PENDING", "site_state": "PENDING", "log": ["the site shows no invoice for this approval"]}
    diff, log = compare(want, on_invoice(site)), []
    states = {d["state"] for d in diff}
    result = lambda status: {"status": status, "site_state": "PENDING", "invoice_no": inv, "diff": diff, "log": log}
    if states <= {"ok"}: return result("MATCHED")
    if not apply or ("missing" not in states and "qty" not in states and allow_extra): return result("CHECKED")
    if "qty" in states or ("extra" in states and not allow_extra):
        log.append("nothing was added: the invoice has items that conflict with the app")
        return result("REVIEW")
    try:
        for d in [d for d in diff if d["state"] == "missing"]:
            run_row()                                  # heartbeat and cancel
            w = want[(d["list"], d["code"])]
            add_service(site, d["code"], w["qty"], index) if d["list"] == "S" else add_drug(site, d["code"], w["qty"], w["category"])
    except (Cancelled, SessionLost): raise
    except Exception as e: log.append(f"{type(e).__name__}: {e}")
    diff = compare(want, on_invoice(site))            # trust only what the invoice shows now
    states = {d["state"] for d in diff}
    return result("ITEMS_ADDED" if states <= ({"ok", "extra"} if allow_extra else {"ok"}) else "REVIEW")

def main():
    run = db("GET", "hio_run", params={"id": "eq.1", "select": "*"})[0]
    if run["status"] == "CANCEL": return run_row(status="CANCELLED")
    if run["status"] != "QUEUED": return print("no queued run")
    stage = "reading the app data"
    try:
        mode, ids = run["mode"], run["ids"]
        run_row(status="RUNNING")
        approvals, lines = {}, {}
        for approval_id in ids:                        # read the app before touching the site
            rows = db("GET", "v_hio_lines", params={"approval_id": "eq." + approval_id, "order": "purchase_id,hio_code", "limit": "1000"}) if mode != "sync" else \
                   db("GET", "v_hio_approvals", params={"approval_id": "eq." + approval_id})
            if rows: approvals[approval_id], lines[approval_id] = rows[0], rows
        if not approvals: raise RuntimeError("no unclaimed dispensing on the chosen approvals")
        site = Site()
        login = lambda: site.login(os.environ["HIO_USER"], os.environ["HIO_PASSWORD"])
        stage = "logging in to the HIO site"
        login()
        stage = "reading the HIO lists" if mode == "sync" else "processing approvals"
        if mode == "sync": sync(site, approvals)
        else:
            index = {}
            for done, approval_id in enumerate(approvals, 1):
                run_row()
                for retry in (True, False):
                    try: fields = one(site, lines[approval_id], mode == "apply", run["allow_extra"], index)
                    except SessionLost:
                        if retry: login(); continue
                        fields = {"status": "FAILED", "log": ["the site session was lost twice"]}
                    except Cancelled: raise
                    except Exception as e: fields = {"status": "FAILED", "log": [f"{type(e).__name__}: {e}"]}
                    break
                job_row(approval_id, mode=mode, **fields)
                run_row(done=done)
        run_row(status="DONE", captcha_image=None)
        print("finished")
    except Cancelled:
        run_row(status="CANCELLED", captcha_image=None); print("cancelled")
    except Exception as e:
        run_row(status="FAILED", message=f"{stage}: {type(e).__name__}: {e}", captcha_image=None)
        # public log: our own fixed texts or an HTTP status, never URLs or page content
        code = getattr(getattr(e, "response", None), "status_code", None)
        safe = str(e) if type(e) is RuntimeError else f"HTTP {code}" if code else "details are in the app"
        sys.exit(f"failed while {stage}: {type(e).__name__}: {safe}")

if __name__ == "__main__":
    try: main()
    except Exception as e: sys.exit("error: " + type(e).__name__)   # public log: type only
