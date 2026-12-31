"""HIO portal worker, run by .github/workflows/hio.yml. It never submits an invoice.
  sync  : where is each approval on the site (pending invoices / new decisions / not found)
  check : compare the app's unclaimed dispensing with the pending invoice, change nothing
  apply : add only what is missing, then compare again
An item with no HIO code (not mapped, or a custom "other" line) is added through the portal's
"other service" box (name, quantity, price) when the run was started with allow_other.
The repository is public: never print patient data, codes or page text."""
import json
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
CAPTCHA_DIGITS, LOGIN_ATTEMPTS = 5, 3       # 2 by OCR, then 1 typed by you; low to avoid locking the account
_ocr = None

class Refused(RuntimeError):
    """a refusal with a fixed reason code: the code is safe for the public Actions log, the text goes to the app only"""
    def __init__(s, code, text): super().__init__(f"[{code}] {text}"); s.code = code

def reason(e):
    """short, safe name of what went wrong (never page content, names or numbers)"""
    return getattr(e, "code", None) or type(e).__name__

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

CURRENT_STEP = "startup"

def trace(message):
    """Timestamped diagnostic output for the GitHub Actions log; never log payloads."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)

def mark_step(name):
    """Remember the active operation so caught per-approval errors identify where they happened."""
    global CURRENT_STEP
    CURRENT_STEP = name
    trace(f"STEP begin: {name}")

LAST_BEAT = 0.0     # when the run record was last written; 0 until a real run has written it

def run_row(**change):
    """update the run record (also the heartbeat); stops the run if the user pressed cancel"""
    row = db("GET", "hio_run", params={"id": "eq.1", "select": "*"})[0]
    if row["status"] == "CANCEL" and change.get("status") != "CANCELLED": raise Cancelled()
    if change:
        db("PATCH", "hio_run", params={"id": "eq.1"}, json={**change, "updated_at": now()})
        global LAST_BEAT
        LAST_BEAT = time.time()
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
    raise Refused("CAPTCHA_NOT_ANSWERED", "the OCR could not read the CAPTCHA and nobody typed it within 4 minutes")

class Site:
    def __init__(s):
        s.h = requests.Session(); s.page = None; s.url = None
        s.h.headers.update({"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8"})

    def login(s, user, password):
        trace("LOGIN begin")
        unreadable, said = 0, []
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            typed = attempt == LOGIN_ATTEMPTS      # if a typed code fails too, the OCR is not the problem
            while True:
                r = s.h.get(LOGIN_URL, timeout=60); r.raise_for_status()
                soup = make_soup(r.text); form = fields_from(soup)
                img = soup.find("img", id="imgCaptcha") or next(
                    (i for i in soup.find_all("img") if "captcha" in (i.get("src") or "").lower()), None)
                img_url = urljoin(r.url, img["src"]) if img is not None and img.get("src") else \
                    urljoin(r.url, "CaptchaImage.ashx?t=%d" % int(time.time() * 1000))
                c = s.h.get(img_url, timeout=60, headers={"Referer": r.url}); c.raise_for_status()
                if typed: code = ask_app(c.content).strip(); break
                code = ocr_captcha(c.content)
                if len(code) == CAPTCHA_DIGITS: break
                unreadable += 1                       # a fresh image costs no login attempt
                if unreadable > 3: code = ask_app(c.content); break
            form.update({"__EVENTTARGET": "btnsave", "__EVENTARGUMENT": "",
                         "txtloginName": user, "txtpassword": password, "txtCaptcha": code})
            r = s.h.post(LOGIN_URL, data=form, timeout=60, allow_redirects=True, headers={"Referer": LOGIN_URL, "Origin": ORIGIN})
            r.raise_for_status()
            if "txtloginName" not in r.text and "ProviderLogin" not in r.url:
                trace("LOGIN complete")
                return
            trace(f"LOGIN attempt {attempt} rejected; portal returned login page")
            label = make_soup(r.text).find(id=re.compile(r"(lbl|Label).*(msg|error|mess)", re.I))
            said.append(f"{attempt} ({'typed' if typed else 'OCR'}): {label.get_text(' ', strip=True) if label else 'no message'}")
            time.sleep(0.5)
        hint = " | a secret starts or ends with a space" if user != user.strip() or password != password.strip() else ""
        trace("LOGIN failed after configured attempts")
        raise Refused("LOGIN_FAILED", f"login failed after {LOGIN_ATTEMPTS} attempts. Site said: {'; '.join(said)}{hint}")

    # ------------------------------------------------------------ pages
    def _take(s, r):
        trace(f"HTTP response status={r.status_code} bytes={len(r.content or b'')} content_type={r.headers.get('Content-Type', 'unknown')}")
        if r.status_code >= 400:      # a portal server error: name it, with the step it happened in (the page text is never logged)
            raise Refused(f"PORTAL_HTTP_{r.status_code}", f"the portal answered HTTP {r.status_code} ({len(r.content or b'')} bytes) during '{getattr(s, 'last', '')}'")
        if "ProviderLogin" in r.url:
            trace("Portal redirected to login; session is lost")
            raise SessionLost()
        # ASP.NET UpdatePanel can return an error envelope with HTTP 200, e.g.
        # the real HAR's `0|error|500||`. Never parse that as an empty HTML page:
        # doing so discards the current viewstate/form and makes later actions
        # operate on stale or nonexistent controls.
        body = r.text or ""
        failure = re.match(r"^\s*0\|error\|(\d+)\|", body)
        if failure:
            trace(f"PORTAL ERROR: ASP.NET postback returned error {failure.group(1)} (HTTP itself was {r.status_code})")
            raise Refused(
                "PORTAL_POSTBACK_ERROR", f"HIO ASP.NET postback failed (server error {failure.group(1)}); "
                "the current form was preserved. Reopen the invoice and retry the step."
            )
        # A successful partial UpdatePanel response is not a whole HTML page.
        # The worker deliberately sends ordinary full postbacks; if that ever
        # changes, fail closed rather than replacing the page with an empty parse.
        soup = make_soup(body)
        if not soup.find("form") and not soup.find(id=re.compile(r"grd|UpdatePanel", re.I)):
            trace("PORTAL ERROR: response was neither a full form nor a recognized page fragment")
            raise Refused("PORTAL_NOT_A_PAGE", "HIO returned an unexpected non-page response; current form was preserved")
        s.url, s.page = r.url, soup
    def get(s, path):
        s.last = f"GET {path}"
        mark_step(f"portal GET {path}")
        trace(f"PORTAL GET begin path={path}")
        s._take(s.h.get(urljoin(BASE, path), timeout=120, headers={"Referer": BASE + "HomeHospital.aspx"}))
        trace(f"PORTAL GET complete path={path}")
    def fields(s):
        d = fields_from(s.page)
        for e in s.page.select("input[disabled][name]"): d.pop(e["name"], None)   # as the browser does
        return d
    def post(s, target="", button=None, arg="", files=None, **changes):
        action = target or (f"button:{button}" if button else "form-post")
        s.last = f"POST {action}"
        mark_step(f"portal POST action={action} upload={'yes' if files else 'no'}")
        trace(f"PORTAL POST begin action={action} upload={'yes' if files else 'no'}")
        d = s.fields(); d.update({k if k.startswith("ctl00") else C + k: v for k, v in changes.items()})
        d["__EVENTTARGET"], d["__EVENTARGUMENT"] = (target if target.startswith("ctl00") else C + target) if target else "", arg
        if button:
            b = s.page.select_one(f'[name="{C + button}"]')
            if not b: raise Refused("PORTAL_BUTTON_MISSING", f"button {button} is not on the page")
            d[C + button] = b.get("value", "")
        s._take(s.h.post(s.url, data=d, files=files, timeout=getattr(s, "timeout", 600), headers={"Referer": s.url, "Origin": ORIGIN}))
        trace(f"PORTAL POST complete action={action}")
    def pick(s, name, value): s.post(target=name, **{name: value})
    def options(s, name):
        return {o.get("value"): o.text.strip() for o in s.page.select(f'[name="{C + name}"] option') if o.get("value") not in (None, "0", "-1")}
    def text(s, i):
        e = s.page.select_one("#" + I + i); return e.get_text(" ", strip=True) if e else ""
    def table(s, tid):
        t = s.page.select_one("#" + I + tid)
        return [[c.get_text(" ", strip=True) for c in tr.find_all("td", recursive=False)] for tr in t.find_all("tr") if tr.find("td", recursive=False)] if t else []

# ------------------------------------------------------------------ portal steps
def base_number(number): return re.sub(r"_R\d+$", "", number.strip())

def search(site, page, date_from, date_to):
    """'عرض' for all branches on pending invoices or on new decisions; returns every row with its select position"""
    trace(f"SEARCH begin page={page} date_from={date_from} date_to={date_to}")
    site.get(page)
    extra = {"txtna": "", "txtsearch": ""} if page.startswith("Request") else {}
    site.post(button="btnview", txtfrom=date_from, txtto=date_to, drpBranch="00000", drpCenter="0", DrPmain="-1", **extra)
    rows = site.table("grddecision")
    trace(f"SEARCH complete page={page} rows={len(rows)}")
    return rows

def open_pending(site, number, issue_date):
    trace("INVOICE lookup begin")
    day = dt.date.fromisoformat(issue_date[:10])
    back = 90 if base_number(number) != number else 0       # an extension's base approval is older
    rows = search(site, "PenndingInvoiceAtProvider.aspx", (day - dt.timedelta(days=back)).isoformat(), (day + dt.timedelta(days=1)).isoformat())
    for n, row in enumerate(rows):
        if base_number(number) in row:
            site.post(target="grddecision", arg=f"Select${n}")
            if base_number(number) != number and not any(number in r for r in site.table("grdRenewed")):
                raise Refused("EXTENSION_NOT_LISTED", "this extension is not listed under its base approval")
            trace("INVOICE opened from pending list")
            return True
    trace("INVOICE not found in pending list")
    return False

def invoice_no(site):
    rows = site.table("grdInvoice"); return rows[0][0] if rows and rows[0] else ""

def number_(text):
    try: return float(str(text).replace(",", ""))
    except ValueError: return None

def norm_name(text):
    """one spelling for comparing item names typed by a person"""
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()

def other_key(name, price):
    return ("O", norm_name(name), round(float(price or 0), 2))

def on_invoice(site):
    """{key: [quantity, price, name]} as the invoice shows them.
    key is (list, code); a line the site stores with code 0 is an 'other service' and is keyed (O, name, price)"""
    out = {}
    for kind, grid, qty, price in (("S", "grdextraservice", 4, 5), ("I", "grdExtraDrug", 5, 4)):
        for r in site.table(grid):
            if len(r) > max(qty, price) and r[2].isdigit():
                p = number_(r[price])
                key = other_key(r[3], p) if kind == "S" and int(r[2]) == 0 else (kind, int(r[2]))
                row = out.setdefault(key, [0.0, p, r[3]])
                row[0] += number_(r[qty]) or 0
    return out

def align(want, have):
    """the site may shorten or re-space a typed name: treat the same price and a name that starts the same as one item.
    A coded item that went in through the 'other service' box (the site does not offer its code) is matched back to
    its code by name and price, so it is never added twice; such a row gets a 4th value, True."""
    out = {}
    alt = {w["alt"]: k for k, w in want.items() if w.get("alt") and k not in have}
    for key, row in have.items():
        as_other = False
        if key[0] == "O" and key not in want:
            near = [k for k in list(want) + list(alt) if k[0] == "O" and k[2] == key[2] and len(min(k[1], key[1], key=len)) >= 4
                    and (k[1].startswith(key[1]) or key[1].startswith(k[1]))]
            if key not in alt and len(set(near)) == 1: key = near[0]
            if key not in want and key in alt: key, as_other = alt[key], True
        if key in out: out[key][0] += row[0]
        else: out[key] = list(row) + ([True] if as_other else [])
    return out

def plan(lines, other=False):
    """{key: {qty, price, name, category}} of the app's unclaimed dispensing.
    A line with no HIO code is an 'other service' (key O, name, price) when other is on, otherwise the approval is refused."""
    parts = {}
    for l in lines: parts[l["purchase_id"]] = parts.get(l["purchase_id"], 0) + 1
    want = {}
    if not other and any(not l["mapped"] for l in lines):
        un = [l for l in lines if not l["mapped"]]
        raise Refused("UNMAPPED_ITEM", f"{len(un)} line(s) have no HIO code and this run's 'other service' option is OFF (allow_other=false in the run record). "
                      + "; ".join(f"{str(l.get('item_name') or '(no name)')[:40]} x{l.get('quantity')} @{l.get('unit_price')} [item {l.get('service_item_id')}, list {l.get('hio_list')}, code {l.get('hio_code')}]" for l in un[:8])
                      + (" ..." if len(un) > 8 else "") + ". Map them in the app, or tick the option: if it was ticked, the edge function 'hio' or the allow_other column is not updated.")
    for l in lines:
        if not l["mapped"]:
            name, qty, price = re.sub(r"\s+", " ", str(l.get("item_name") or "")).strip(), float(l["quantity"] or 0), round(float(l["unit_price"] or 0), 2)
            if not name: raise Refused("UNMAPPED_NO_NAME", "an unmapped line has no item name")
            if qty <= 0 or price <= 0: raise Refused("UNMAPPED_NO_QTY_OR_PRICE", "an unmapped line has no quantity or no unit price: the site needs both")
            w = want.setdefault(other_key(name, price), {"qty": 0.0, "value": 0.0, "name": name, "category": None, "priced": True})
            w["qty"] += qty; w["value"] += qty * price
            continue
        key = ("S" if l["hio_list"].lower().startswith("serv") else "I", int(l["hio_code"]))
        w = want.setdefault(key, {"qty": 0.0, "value": 0.0, "name": l["hio_item_name"], "category": l["category"], "priced": True})
        w["qty"] += float(l["quantity"]); w["value"] += float(l["quantity"]) * float(l["unit_price"])
        if parts[l["purchase_id"]] > 1: w["priced"] = False      # one app line split into several codes
    for key, w in want.items():
        w["price"] = key[2] if key[0] == "O" else round(w["value"] / w["qty"], 3) if w["priced"] and w["qty"] else None
        if key[0] != "O" and w["price"] and w["qty"] > 0 and norm_name(w["name"]): w["alt"] = other_key(w["name"], w["price"])
    return want

def compare(want, site_items):
    out = []
    for key in sorted(set(want) | set(site_items)):
        a, b = want.get(key), site_items.get(key)
        state = "missing" if not b else "extra" if not a else "qty" if abs(a["qty"] - b[0]) > 1e-6 else "ok"
        as_other = bool(b) and len(b) > 3
        out.append({"list": "O" if as_other else key[0], "code": 0 if as_other or key[0] == "O" else key[1], "name": a["name"] if a else b[2], "state": state,
                    "app_qty": a and a["qty"], "app_price": a and a["price"], "site_qty": b and b[0], "site_price": b and b[1],
                    **({"as_other": True} if as_other else {})})
    return out

# ------------------------------------------------------------------ bill period and attachment
def bill_plan(approval_id, lines):
    """(from, to, lines of this bill). The period chosen in the app wins."""
    days = sorted({l["service_date"][:10] for l in lines if l["service_date"]})
    saved = db("GET", "hio_plan", params={"approval_id": "eq." + approval_id})
    if saved: kind, start, end = saved[0]["kind"], saved[0]["bill_from"], saved[0]["bill_to"]
    else:
        stays = db("GET", "purchases", params={"approval_id": "eq." + approval_id, "stay_to": "not.is.null", "claim_id": "is.null", "select": "stay_to"})
        if stays: kind, start, end = "in", lines[0]["issue_date"][:10], max(s["stay_to"][:10] for s in stays)
        elif len(days) == 1: kind, start, end = "out", days[0], days[0]
        else: raise Refused("NO_BILL_PERIOD", "several dispensing dates and no bill period: open the approval in the app and choose it")
    chosen = [l for l in lines if start <= (l["service_date"] or "")[:10] <= end]
    if not chosen: raise Refused("NO_LINES_IN_PERIOD", "no dispensing inside the chosen bill period")
    if kind == "in" and len(chosen) != len(lines): raise Refused("OUTSIDE_STAY_PERIOD", "inpatient: some dispensing is outside the stay period")
    return start, end, chosen

def period(site):
    rows = site.table("grdInvoice")
    return (rows[0][1][:10], rows[0][2][:10]) if rows and len(rows[0]) > 2 else ("", "")

def set_period(site, start, end):
    trace(f"BILL PERIOD verify requested={start}..{end}")
    if period(site) == (start, end):
        trace("BILL PERIOD already correct")
        return
    button = site.page.select_one(f'[name="{C}btnExcute"]')
    if not button or button.has_attr("disabled"): raise Refused("PERIOD_LOCKED", "the site does not allow changing the bill period now")
    site.post(target="txtEnd", txtStart=start, txtEnd=end)
    site.post(button="btnExcute", txtStart=start, txtEnd=end)
    trace(f"BILL PERIOD portal said {portal_msg(site, 'lbmsgExcute')}")
    if period(site) != (start, end): raise Refused("PERIOD_NOT_SAVED", "the site did not save the bill period: " + site.text("lbmsgExcute"))
    trace("BILL PERIOD saved and verified")

def delete_code(site, kind, code, name="", price=None):
    """delete every row of one code; an 'other service' (kind O, code 0) is found by name and price instead"""
    grid = "grdExtraDrug" if kind == "I" else "grdextraservice"
    def hit(r):
        if len(r) < 6 or r[2] != str(code): return False
        if kind != "O": return True
        near = other_key(r[3], number_(r[5]))
        want = other_key(name, price)
        return near[2] == want[2] and (near[1] == want[1] or (len(min(near[1], want[1], key=len)) >= 4 and (near[1].startswith(want[1]) or want[1].startswith(near[1]))))
    for _ in range(20):
        n = next((n for n, r in enumerate(site.table(grid)) if hit(r)), None)
        if n is None: return
        site.post(target=grid, arg=f"Delete${n}")
    raise Refused("DELETE_FAILED", f"could not delete code {code}")

LIMIT = 1_000_000                 # the site rejects a file of 1MB or more
ATTACH_LABELS = ("7", "5")        # "الكل" and "المرفقات الداله على تقديم الخدمة": the only two that mean these papers

def make_pdf(parts):
    """merge the PDFs as they are: colours and text untouched"""
    import fitz
    doc = fitz.open()
    for data in parts: doc.insert_pdf(fitz.open(stream=data, filetype="pdf"))
    return doc.tobytes(garbage=4, deflate=True)

def split_pdf(data, limit=LIMIT):
    """files under the limit, cut between pages. Only a page too big by itself is re-rendered, in colour."""
    if len(data) < limit: return [data]
    import fitz
    doc = fitz.open(stream=data, filetype="pdf")
    def cut(a, b):
        part = fitz.open(); part.insert_pdf(doc, from_page=a, to_page=b)
        return part.tobytes(garbage=4, deflate=True)
    out, start = [], 0
    while start < len(doc):
        low, high, best = start, len(doc) - 1, None
        while low <= high:
            mid = (low + high) // 2
            piece = cut(start, mid)
            if len(piece) < limit: best, end, low = piece, mid, mid + 1
            else: high = mid - 1
        if best is None:
            page, end = doc[start], start
            for dpi, quality in ((150, 80), (120, 70), (100, 60)):
                small = fitz.open(); new = small.new_page(width=page.rect.width, height=page.rect.height)
                new.insert_image(new.rect, stream=page.get_pixmap(dpi=dpi).tobytes("jpg", jpg_quality=quality))
                best = small.tobytes(garbage=4, deflate=True)
                if len(best) < limit: break
            if len(best) >= limit: raise Refused("PDF_TOO_BIG", f"page {start + 1} alone is {len(best) // 1024} KB")
        out.append(best); start = end + 1
    return out

def html_to_pdf(html):
    """print the claim module's own page with Chrome, as its print dialog does"""
    import pathlib, shutil, subprocess, tempfile
    chrome = os.environ.get("CHROME_BIN") or next((p for p in map(shutil.which, ("google-chrome", "chromium", "chromium-browser")) if p), None)
    if not chrome: raise Refused("NO_CHROME", "no Chrome on the runner")
    with tempfile.TemporaryDirectory() as tmp:
        page, out = pathlib.Path(tmp, "pack.html"), pathlib.Path(tmp, "pack.pdf")
        page.write_bytes(html)
        subprocess.run([chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer", "--virtual-time-budget=20000",
                        f"--user-data-dir={tmp}/profile", f"--print-to-pdf={out}", page.as_uri()], check=True, capture_output=True, timeout=240)
        if not out.exists() or not out.stat().st_size: raise Refused("PDF_NOT_MADE", "Chrome produced no PDF")
        return out.read_bytes()

def storage(method, path, **kw):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": "Bearer " + key, **kw.pop("headers", {})}
    r = requests.request(method, os.environ["SUPABASE_URL"] + "/storage/v1/object/" + path, headers=headers, timeout=120, **kw)
    r.raise_for_status()
    return r

def file_names(folder):
    return [f["name"] for f in storage("POST", "list/hio-docs", json={"prefix": folder, "limit": 100, "sortBy": {"column": "name", "order": "asc"}}).json()]

def stored_pdfs(folder):
    return [storage("GET", f"hio-docs/{folder}/{n}").content for n in file_names(folder) if n.lower().endswith(".pdf")]

def claim_packs(ids):
    """[(approval_id, file)]: the newest claim paper the app saved for each approval"""
    found = ((i, sorted(n for n in file_names(f"{i}/claim") if n.startswith("pack_"))) for i in ids)
    return [(i, names[-1]) for i, names in found if names]

def upload(site, parts, reopen, log, done=0, on_sent=lambda n: None):
    """one file after another under the same label; a stalled upload is retried, and only the site's grid is believed"""
    most = int(os.environ.get("HIO_MAX_PARTS") or 10)
    if len(parts) > most: raise Refused("TOO_MANY_PARTS", f"the papers need {len(parts)} files, the limit is {most}")
    for n in range(done, len(parts)):
        for attempt in (1, 2, 3):
            run_row()
            before = len(site.table("grdDoc"))
            trace(f"ATTACHMENT upload part={n + 1}/{len(parts)} bytes={len(parts[n])} attempt={attempt}")
            site.timeout = (30, 120)
            try: site.post(button="btnUpload", files={C + "FileUpload1": (f"attachment-{n + 1}.pdf", parts[n], "application/pdf")}, drpDocType=ATTACH_LABELS[0])
            except requests.exceptions.RequestException:
                trace("ATTACHMENT upload got no answer; reading the invoice again"); reopen()
            finally: site.timeout = 600
            if len(site.table("grdDoc")) > before: break
        else: raise Refused("ATTACH_NOT_KEPT", f"the site did not keep file {n + 1} of {len(parts)}: {site.text('lbmsg_doc')}")
        on_sent(n + 1)
        log.append(f"attached file {n + 1} of {len(parts)} ({len(parts[n]) // 1024} KB)")

def attach_pack(site, packs, reopen, log):
    """claim papers of one invoice (original and extensions together); remembers what already went in"""
    ids, names = [i for i, _ in packs], [f"{i}/{n}" for i, n in packs]
    marker = f"sent_{max(n for _, n in packs)[len('pack_'):-len('.html')]}.json"
    old = storage("GET", f"hio-docs/{ids[0]}/claim/{marker}").json() if marker in file_names(f"{ids[0]}/claim") else {}
    done = old.get("sent", 0) if old.get("packs") == names else 0
    if done and done >= old.get("total", 0):
        log.append("this claim paper is already on the invoice: nothing uploaded"); return
    mark_step("render claim papers to PDF")
    parts = split_pdf(make_pdf([html_to_pdf(storage("GET", f"hio-docs/{i}/claim/{n}").content) for i, n in packs]))
    def on_sent(count):
        for i in ids:
            storage("POST", f"hio-docs/{i}/claim/{marker}", headers={"Content-Type": "application/json", "x-upsert": "true"},
                    data=json.dumps({"packs": names, "sent": count, "total": len(parts)}))
    upload(site, parts, reopen, log, done, on_sent)

def attach(site, folders, log, ids=(), reopen=lambda: None):
    packs = claim_packs(ids)
    if packs:                                   # the claim module's own papers win over hand-uploaded files
        attach_pack(site, packs, reopen, log); return True
    if site.table("grdDoc"):
        log.append("the invoice already has an attachment: nothing uploaded"); return True
    files = [p for folder in folders for p in stored_pdfs(folder)]
    if not files:
        log.append("items done; no PDF was uploaded in the app for this bill"); return False
    upload(site, split_pdf(make_pdf(files)), reopen, log)
    return True

def attach_only(site, ids, login):
    """mode 'attach': put the saved claim papers on the pending invoices; items are not touched"""
    rows = db("GET", "approvals", params={"id": "in.(%s)" % ",".join(ids), "select": "id,approval_number,issue_date"})
    families, outcome, done = {}, {}, 0
    for a in rows: families.setdefault(base_number(a["approval_number"]), []).append(a)
    for base, members in families.items():
        run_row()
        members.sort(key=lambda a: a["approval_number"].strip() != base)
        first, log = members[0], []
        def reopen():
            if not open_pending(site, first["approval_number"], first["issue_date"]): raise Refused("NOT_PENDING", "not in the pending invoices")
        for retry in (True, False):
            try:
                mark_step("find approval in pending invoices")
                if not open_pending(site, first["approval_number"], first["issue_date"]) or not invoice_no(site):
                    status = "NOT_PENDING"; log.append("not in pending invoices: nothing uploaded"); break
                packs = claim_packs([str(a["id"]) for a in members])
                if not packs: raise Refused("NO_CLAIM_PAPER", "the app saved no claim paper for this approval")
                attach_pack(site, packs, reopen, log)
                status = "ATTACHED"
            except SessionLost:
                if retry: login(); continue
                status = "ATTACH_FAILED"; log.append("the site session was lost twice")
            except Cancelled: raise
            except Exception as e:
                trace(f"APPROVAL attachment failed: reason={reason(e)}")
                status = "ATTACH_FAILED"; log.append(f"attachment failed: {type(e).__name__}: {e}")
            break
        for a in members: job_row(str(a["id"]), mode="attach", status=status, log=log)
        outcome[status] = outcome.get(status, 0) + 1
        done += len(members); run_row(done=done)
        trace(f"APPROVAL RESULT status={status}")
    return outcome

def snapshot(site):
    """what the pending invoice holds right now"""
    start, end = period(site)
    return {"invoice_no": invoice_no(site), "period": [str(start), str(end)], "docs": site.table("grdDoc"),
            "items": sorted([[k[0], str(k[1]), v[2], v[0], v[1]] for k, v in on_invoice(site).items()])}

def review(site, ids, submit, login):
    """'inspect' saves what the site holds; 'submit' sends the invoice to the reviewer only if it still equals what was reviewed"""
    rows = db("GET", "approvals", params={"id": "in.(%s)" % ",".join(ids), "select": "id,approval_number,issue_date"})
    families, outcome, done = {}, {}, 0
    for a in rows: families.setdefault(base_number(a["approval_number"]), []).append(a)
    for base, members in families.items():
        run_row()
        members.sort(key=lambda a: a["approval_number"].strip() != base)
        first, log = members[0], []
        for retry in (True, False):
            try:
                find = lambda: open_pending(site, first["approval_number"], first["issue_date"]) and invoice_no(site)
                if not find(): status = "NOT_PENDING"; log.append("not in the pending invoices"); break
                now_ = snapshot(site)
                if submit:
                    seen = f"{first['id']}/site.json"
                    old = storage("GET", "hio-docs/" + seen).json() if "site.json" in file_names(str(first["id"])) else None
                    if not old or any(old[k] != now_[k] for k in ("invoice_no", "period", "items", "docs")):
                        status = "CHANGED"; log.append("NOT sent: the invoice differs from what was reviewed (or was never read). Read it again, then submit.")
                    elif not now_["items"] or not now_["docs"]:
                        status = "NOT_READY"; log.append("NOT sent: the invoice has no items or no attachment")
                    else:
                        mark_step("send invoice to reviewer")
                        site.post(button="btnSubmit")
                        status = "SUBMIT_UNCONFIRMED" if find() else "SUBMITTED"
                        log.append("sent to the reviewer" if status == "SUBMITTED" else "pressed send but the invoice is still pending: check the site")
                else: status = "READ"
                now_.update(read_at=now(), status=status)
                for a in members:
                    storage("POST", f"hio-docs/{a['id']}/site.json", headers={"Content-Type": "application/json", "x-upsert": "true"}, data=json.dumps(now_))
            except SessionLost:
                if retry and not submit: login(); continue
                status = "FAILED"; log.append("the site session was lost: check the site before retrying")
            except Cancelled: raise
            except Exception as e:
                trace(f"APPROVAL review failed: reason={reason(e)}"); status = "FAILED"; log.append(f"{type(e).__name__}: {e}")
            break
        if status != "READ":                       # a plain read must not overwrite the job's comparison and status
            for a in members: job_row(str(a["id"]), mode="submit" if submit else "inspect", status=status, log=log)
        outcome[status] = outcome.get(status, 0) + 1
        done += len(members); run_row(done=done)
    return outcome

class PriceConflict(RuntimeError): pass
APPROVAL = None
ACCEPT_SITE_PRICE = False     # the run option: the user pressed OK on "send even if the price differs"
ACCEPTED = []                 # what was accepted during the current approval, for its log in the app

def record_price(kind, code, name, app_price, site_price):
    """-> True when a person already approved sending this item at this site price; otherwise it is reported as OPEN"""
    q = {"approval_id": "eq." + APPROVAL, "list": "eq." + kind, "code": "eq." + str(code)}
    old = db("GET", "hio_price_conflicts", params=q)
    same = bool(old) and abs(float(old[0]["site_price"]) - site_price) <= 0.01
    if same and old[0]["status"] == "FORCED": return True
    if ACCEPT_SITE_PRICE or not (same and old[0]["status"] == "OPEN"):
        db("POST", "hio_price_conflicts", params={"on_conflict": "approval_id,list,code"}, headers={"Prefer": "resolution=merge-duplicates"},
           json={"approval_id": APPROVAL, "list": kind, "code": str(code), "item_name": name, "app_price": app_price, "site_price": site_price,
                 "status": "FORCED" if ACCEPT_SITE_PRICE else "OPEN", "note": "accepted when the run was started" if ACCEPT_SITE_PRICE else None,
                 "decided_by": None, "decided_at": now() if ACCEPT_SITE_PRICE else None, "detected_at": now()})
    if ACCEPT_SITE_PRICE: ACCEPTED.append(f"price accepted {code} {name}: site {site_price:g}, purchasing {app_price:g}")
    return ACCEPT_SITE_PRICE

def check_price(kind, code, name, price, box):
    fixed = number_(box.get("value")) if box and box.get("value") else 0
    trace(f"PRICE check type={kind} site_fixed_price={'yes' if fixed else 'no'} app_price={'yes' if price else 'no'} differs={'yes' if price and fixed and abs(fixed - price) > 0.01 else 'no'}")
    if price and fixed and abs(fixed - price) > 0.01 and not record_price(kind, code, name, price, fixed):
        raise PriceConflict(f"the site enforces {fixed:g} but the purchasing says {price:g}: review it under price conflicts")

OTHER_CLASS = "1000"      # main category «اخرى»: the 'other service' box only exists on the page while it is selected

def build_index(site, index, need):
    """walk the site's category tree; stop as soon as every wanted code is found (the full walk takes minutes).
    index['*complete'] is set only when the whole tree was read, so a later approval knows whether a missing code is really not offered"""
    need = {str(c) for c in need}
    for m in sorted(site.options("radMasterClass"), key=lambda v: v == OTHER_CLASS):     # «اخرى» last: reached only when nothing else has the code
        site.pick("radMasterClass", m)
        for c in list(site.options("drpClassification")):
            if LAST_BEAT and time.time() - LAST_BEAT > 30: run_row(message=None)   # a long walk: stay alive, obey cancel
            site.pick("drpClassification", c)
            index.update({v: (m, c) for v in site.options("drpservice")})
            if need and need <= set(index): return save_index(index)
    index["*complete"] = (time.time(),)
    save_index(index)

INDEX_FILE = os.environ.get("HIO_INDEX_FILE", "")     # portal service tree kept between runs (catalogue codes only)
COMPLETE_DAYS = 3       # how long "the site does not offer this code" is believed before the tree is read again

def load_index():
    try:
        with open(INDEX_FILE) as f: index = {k: tuple(v) for k, v in json.load(f).items()}
    except (OSError, ValueError): return {}
    if "*complete" in index and time.time() - index["*complete"][0] > COMPLETE_DAYS * 86400: del index["*complete"]
    return index

def save_index(index):
    if INDEX_FILE and index:
        with open(INDEX_FILE, "w") as f: json.dump(index, f)

def selected(site, name):
    o = site.page.select_one(f'[name="{C}{name}"] option[selected]')
    return o.get("value") if o else None

def open_class(site, code, m, c):
    """show the category that lists this service, posting only what is not already selected. False: the entry is out of date"""
    if selected(site, "radMasterClass") != m or c not in site.options("drpClassification"):
        if m not in site.options("radMasterClass"): return False
        site.pick("radMasterClass", m)
    if selected(site, "drpClassification") != c or str(code) not in site.options("drpservice"):
        if c not in site.options("drpClassification"): return False
        site.pick("drpClassification", c)
    return str(code) in site.options("drpservice")

def add_service(site, code, qty, price, index, need=(), name=None):
    if str(code) not in index and not index.get("*complete"):
        build_index(site, index, {str(code), *map(str, need)})
    if str(code) not in index: raise Refused("SERVICE_NOT_OFFERED", f"service {code} is not offered by the site")
    if not open_class(site, code, *index[str(code)]):     # the site moved it since it was remembered: read the tree again
        index.clear(); build_index(site, index, {str(code), *map(str, need)})
        if str(code) not in index or not open_class(site, code, *index[str(code)]): raise Refused("SERVICE_NOT_OFFERED", f"service {code} is not offered by the site")
    site.pick("drpservice", str(code))
    box = site.page.select_one(f'[name="{C}txtservicePrice"]')   # editable only when the site has no fixed price
    check_price("S", code, name or str(code), price, box)
    extra = {"txtservicePrice": f"{price:g}"} if price and box and not box.has_attr("disabled") and not box.get("value") else {}
    site.post(target="btnAdd", txtServiceID=str(code), txtCount=f"{qty:g}", **extra)

def add_drug(site, code, qty, price, category, name=None):
    """choose by the drug's code box, as a person does, and save only if the site really selected that drug"""
    def choose():
        try: site.post(target="txtDrugID", txtDrugID=str(code))
        except Refused as e:
            if e.code != "PORTAL_HTTP_500": raise
            raise Refused("DRUG_CODE_CRASHES", f"the portal answers HTTP 500 when drug code {code} is typed")
        chosen = site.page.select_one(f'[name="{C}drpdrug"] option[selected]')
        return bool(chosen) and chosen.get("value") == str(code)
    def find():
        if choose(): return True
        for main in list(site.options("radDrugMain")):
            site.pick("radDrugMain", main)
            if choose(): return True
            for value, label in list(site.options("drpSubDrugCLass").items()):
                if label != (category or "").strip(): continue
                site.pick("drpSubDrugCLass", value)
                if choose(): return True
        return False
    if not find(): raise Refused("DRUG_NOT_FOUND", f"drug {code} was not found on the site")
    box = site.page.select_one(f'[name="{C}txtprice"]')
    check_price("I", code, name or str(code), price, box)
    extra = {}
    if box and not box.has_attr("disabled"):          # the site has no fixed price for it
        if not price: raise Refused("DRUG_NO_SINGLE_PRICE", f"drug {code}: the app has no single unit price for it")
        extra["txtprice"] = f"{price:g}"
    site.post(button="btndrugsave", txtDrugID=str(code), txtDrugCount=f"{qty:g}", **extra)

def add_other(site, name, qty, price):
    """the portal's 'other service' box: needs the bill dates saved first, then name, count and price"""
    if not site.page.select_one(f'[name="{C}txtOtherserv"]'):      # the box is shown only for the main category «اخرى»
        if OTHER_CLASS not in site.options("radMasterClass"): raise Refused("OTHER_CLASS_MISSING", "the site no longer offers the main category «اخرى»")
        site.pick("radMasterClass", OTHER_CLASS)
        trace("OTHER SERVICE category selected")
    if not site.page.select_one(f'[name="{C}txtOtherserv"]'): raise Refused("OTHER_BOX_MISSING", "the site's 'other service' box is not on the page even with the category «اخرى» selected")
    def send():
        site.post(button="btnOthersave", txtOtherserv=name, txtotherCount=f"{qty:g}", txtpriceOther=f"{price:g}")
        trace(f"OTHER SERVICE posted; portal said {portal_msg(site)}")
    send()
    if "تواريخ" in site.text("lbmsg"):      # the invoice shows the period but it was never saved: save it, then send again
        start, end = period(site)
        if start and end and site.page.select_one(f'[name="{C}btnExcute"]:not([disabled])'):
            trace("OTHER SERVICE needs the bill period saved; saving it")
            site.post(target="txtEnd", txtStart=start, txtEnd=end)
            site.post(button="btnExcute", txtStart=start, txtEnd=end)
            send()
    if "تواريخ" in site.text("lbmsg"): raise Refused("OTHER_NEEDS_PERIOD", "the site wants the bill period saved first")

KNOWN_MSG = (("تم الاضافة", "ADDED"), ("تواريخ", "DATES_FIRST"), ("تم الحفظ", "SAVED"), ("تم الحذف", "DELETED"))
def portal_msg(site, *ids):
    """what the portal said after a step, as a fixed code: never the page text itself (the repository is public)"""
    for i in ids or ("lbmsg",):
        t = site.text(i)
        if t: return next((c for k, c in KNOWN_MSG if k in t), f"OTHER({len(t)} chars)")
    return "NONE"

def label(key): return "other service" if key[0] == "O" else key[1]

def add_missing(site, missing, want, index, reopen, log, budget=None, must=(), other=False):
    """budget = [items that may still be added in this run]; keys in must (removed to be re-entered) ignore it.
    Only items that really went in are counted, so items that keep failing cannot block the rest. Returns how many were left."""
    """one item failing or raising a warning must not stop the others: reopen the approval for a clean form"""
    trace(f"ITEMS add_missing begin count={len(missing)}")
    dirty, left = False, 0
    def took():
        if budget: budget[0] -= 1
    missing = sorted(missing, key=lambda k: (k not in must, k[0], index.get(str(k[1]), ("", "")) if k[0] == "S" else ("", "")))
    need = {str(k[1]) for k in missing if k[0] == "S"}
    for key in missing:
        if budget and budget[0] <= 0 and key not in must:
            left += 1; continue
        trace(f"ITEM begin type={key[0]}" + (f" code={key[1]}" if key[0] in ("S", "I") else ""))     # catalogue codes are public, never a name or a patient
        w, error = want[key], ""
        tries, as_other = 2, False
        while tries:
            tries -= 1
            run_row(message=None)                      # heartbeat (a plain read would not move updated_at) and cancel
            try:
                if dirty: reopen(); dirty = False
                if key in align(want, on_invoice(site)):
                    trace(f"ITEM already present type={key[0]}")
                    break
                if as_other: add_other(site, re.sub(r"\s+", " ", str(w["name"])).strip(), w["qty"], w["alt"][2])
                elif key[0] == "O": add_other(site, w["name"], w["qty"], w["price"])
                elif key[0] == "S": add_service(site, key[1], w["qty"], w["price"], index, need, w["name"])
                else: add_drug(site, key[1], w["qty"], w["price"], w["category"], w["name"])
                if site.text("lbAlert"):
                    log.append(f"site warning for {label(key)}: {site.text('lbAlert')}")
                    dirty = True
                if key in align(want, on_invoice(site)):
                    trace(f"ITEM added and verified type={key[0]}" + (" via=other_service" if as_other else "")); took()
                    if as_other: log.append(f"ADDED AS OTHER SERVICE (the site could not add code {key[1]}): {w['name']}")
                    break
                error = site.text("lbmsgDrug" if key[0] == "I" else "lbmsg") or "the invoice did not show it"
                trace(f"ITEM not verified after portal postback type={key[0]} portal_said={portal_msg(site, 'lbmsgDrug' if key[0] == 'I' else 'lbmsg')} warning={'yes' if site.text('lbAlert') else 'no'}")
            except (Cancelled, SessionLost): raise
            except PriceConflict as e:
                trace(f"ITEM blocked by price conflict type={key[0]}")
                log.append(f"PRICE CONFLICT {label(key)} {w['name']}: {e}"); dirty = True; break
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                trace(f"ITEM exception type={key[0]} reason={reason(e)}")
                why = getattr(e, "code", "")
                crashes = why == "DRUG_CODE_CRASHES" and not tries          # only when a clean retry crashed too
                if (why in ("SERVICE_NOT_OFFERED", "DRUG_NOT_FOUND") or crashes) and other and w.get("alt") and not as_other:
                    trace(f"ITEM code not offered; using the other service box type={key[0]} code={key[1]}")
                    tries, as_other, dirty = 2, True, True
                    continue
                if getattr(e, "code", "") in ("SERVICE_NOT_OFFERED", "DRUG_NOT_FOUND", "DRUG_NO_SINGLE_PRICE"):     # a second try cannot change these
                    log.append(f"NOT ADDED {label(key)} {w['name']}: {error}"); dirty = True; break
            dirty = True
        else:
            trace(f"ITEM failed after retries type={key[0]}")
            log.append(f"NOT ADDED {label(key)} {w['name']}: {error}")
    return left

# ------------------------------------------------------------------ app data
def load_lines(approval_id, other):
    """unclaimed dispensing lines of one approval. With other on, lines that have no HIO code are completed from
    v_hio_details (the item's name, and any such line the lines view leaves out), so they can go in as 'other service'."""
    rows = db("GET", "v_hio_lines", params={"approval_id": "eq." + approval_id, "order": "purchase_id,hio_code", "limit": "1000"})
    if not other: return rows
    det = [d for d in db("GET", "v_hio_details", params={"approval_id": "eq." + approval_id, "select": "purchase_id,service_date,item_name,quantity,unit_price,mapped", "order": "purchase_id", "limit": "1000"}) if not d["mapped"]]
    base = rows[0] if rows else (db("GET", "v_hio_approvals", params={"approval_id": "eq." + approval_id}) or [None])[0]
    if base is None: return rows
    name = {d["purchase_id"]: d["item_name"] for d in det}
    for r in rows:
        if not r["mapped"] and not r.get("item_name"): r["item_name"] = name.get(r["purchase_id"])
    have = {r["purchase_id"] for r in rows if not r["mapped"]}
    for d in det:
        if d["purchase_id"] not in have:
            rows.append({"approval_id": approval_id, "approval_number": base["approval_number"], "issue_date": base["issue_date"], "purchase_id": d["purchase_id"],
                         "service_date": d["service_date"], "item_name": d["item_name"], "quantity": d["quantity"], "unit_price": d["unit_price"],
                         "mapped": False, "hio_list": None, "hio_code": None, "hio_item_name": None, "category": None})
    return rows

def load_family(number, other):
    """the original approval and every _R extension with unclaimed dispensing, original first"""
    base = base_number(number)
    found = db("GET", "v_hio_approvals", params={"approval_number": "like." + base + "*", "select": "approval_id,approval_number", "limit": "200"})
    members = sorted((a for a in found if base_number(a["approval_number"]) == base),
                     key=lambda a: int((re.search(r"_R(\d+)$", a["approval_number"].strip()) or [0, 0])[1]))
    loaded = [(str(a["approval_id"]), load_lines(str(a["approval_id"]), other)) for a in members]
    return [(i, rows) for i, rows in loaded if rows]

# ------------------------------------------------------------------ modes
def sync(site, approvals):
    days = [dt.date.fromisoformat(a["issue_date"][:10]) for a in approvals.values()]
    first, last = (min(days) - dt.timedelta(days=90)).isoformat(), dt.date.today().isoformat()
    pending = search(site, "PenndingInvoiceAtProvider.aspx", first, last); run_row()
    new = search(site, "RequestByProviderId.aspx", first, last)
    if site.page.select_one(f'#{I}grddecision a[href*="Page$"]'): raise Refused("DECISIONS_LIST_PAGED", "the new-decisions list has pages: not handled")
    for approval_id, a in approvals.items():
        number = base_number(a["approval_number"])
        hit = next((r for r in pending if number in r), None)
        state = "PENDING" if hit else "NEW" if any(number in r for r in new) else "NOT_FOUND"
        job_row(approval_id, site_state=state, invoice_no=(hit[-1] or None) if hit else None)

def one(site, family, apply, replace, index, other=False, budget=None, deferred=None):
    """one invoice: the original approval together with its extensions. family = [(approval_id, lines)], original first"""
    global APPROVAL
    APPROVAL = approval_id = family[0][0]
    ACCEPTED.clear()
    mark_step("build bill periods")
    bills = []
    for member, rows in family:
        try: bills.append((member, *bill_plan(member, rows)))
        except RuntimeError as e: e.args = (f"{rows[0]['approval_number']}: {e}",); raise
    start, end = min(b[1] for b in bills), max(b[2] for b in bills)
    lines = [l for b in bills for l in b[3]]
    extensions = [rows[0]["approval_number"].strip() for _, rows in family if base_number(rows[0]["approval_number"]) != rows[0]["approval_number"].strip()]
    mark_step("build expected invoice lines")
    log = [f"run options: other service {'ON' if other else 'OFF'}, delete {'ON' if replace else 'OFF'}, site price {'ACCEPTED' if ACCEPT_SITE_PRICE else 'REVIEW'}, mode {'apply' if apply else 'check'}"]
    want = plan(lines, other)
    trace(f"PLAN expected invoice rows={len(want)} services={sum(k[0] == 'S' for k in want)} drugs={sum(k[0] == 'I' for k in want)} other_service={sum(k[0] == 'O' for k in want)} family={len(family)}")
    if len(family) > 1: log.append("billed together on the original approval: " + ", ".join(rows[0]["approval_number"] for _, rows in family))
    mark_step("find/open approval in pending-invoice list")
    if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]):
        return {"status": "NOT_PENDING", "log": ["not in pending invoices: a new decision must be accepted on the site first"]}
    mark_step("validate extensions on invoice")
    unlisted = [n for n in extensions if not any(n in r for r in site.table("grdRenewed"))]
    if unlisted: raise Refused("EXTENSION_NOT_LISTED", "extension not listed under its original approval: " + ", ".join(unlisted))
    mark_step("read invoice number and current rows")
    inv = invoice_no(site)
    if not inv: return {"status": "NOT_PENDING", "site_state": "PENDING", "log": ["the site shows no invoice for this approval"]}
    mark_step("compare expected lines with portal invoice")
    diff = compare(want, align(want, on_invoice(site)))
    trace("DIFF " + " ".join(f"{k}={sum(d['state'] == k for d in diff)}" for k in ("ok", "missing", "qty", "extra")))
    for d in diff:                                      # lines already on the invoice at another price
        if d["state"] == "ok" and d["list"] != "O" and d["app_price"] and d["site_price"] and abs(d["app_price"] - d["site_price"]) > 0.01:
            if not record_price(d["list"], d["code"], d["name"], d["app_price"], d["site_price"]): log.append(f"PRICE CONFLICT {d['code']} {d['name']}: site {d['site_price']:g}, purchasing {d['app_price']:g}")
    result = lambda status: {"status": status, "site_state": "PENDING", "invoice_no": inv, "diff": diff, "log": log + ACCEPTED}
    log.append(f"bill period in app {start} to {end}; on site {' to '.join(period(site))}")
    if not apply: return result("MATCHED" if all(d["state"] == "ok" for d in diff) and period(site) == (start, end) else "CHECKED")
    wrong = [d for d in diff if d["state"] in ("extra", "qty")]
    if not replace:                  # without the delete option, never remove anything that would not be put back in full
        short = [d for d in wrong if d["state"] == "qty" and d["site_qty"] < d["app_qty"]]
        kept = [d for d in wrong if d not in short]
        if short: log.append("lower quantity on the site, re-entered with the full quantity: " + ", ".join(str(d["code"] or d["name"]) for d in short))
        if kept: log.append("LEFT ON THE INVOICE, check before submitting: " + ", ".join(f"{d['code']} {d['name']} (site {d['site_qty']:g}, app {d['app_qty'] or 0:g})" for d in kept))
        wrong = short
    def reopen():
        if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]): raise Refused("INVOICE_NOT_REOPENED", "could not reopen the invoice")
    try:
        mark_step("save/verify invoice billing period")
        set_period(site, start, end)
        for d in wrong:
            trace(f"INVOICE remove mismatched row type={d['list']}")
            run_row()
            delete_code(site, d["list"], d["code"], d["name"], d["site_price"] if d["site_price"] is not None else d["app_price"])
        mark_step("read current lines before adding missing lines")
        have = align(want, on_invoice(site))
        mark_step("add and verify each missing invoice line")
        must = {k for k in want if k not in have and any((d["list"], d["code"]) == k[:2] or d.get("as_other") and d["name"] == want[k]["name"] for d in wrong)}
        left = add_missing(site, [k for k in want if k not in have], want, index, reopen, log, budget, must, other)
        mark_step("reopen approval after item changes")
        reopen()
        mark_step("final invoice comparison")
        diff = compare(want, align(want, on_invoice(site)))   # trust only what the invoice shows now
        trace(f"INVOICE final comparison complete lines={len(diff)} non_ok={sum(d['state'] != 'ok' for d in diff)}")
    except (Cancelled, SessionLost): raise
    except Exception as e:
        trace(f"APPROVAL failed during invoice edit: reason={reason(e)}")
        log.append(f"{type(e).__name__}: {e}")
        return result("FAILED")
    if left:          # this run's share is done: the attachment waits until every item is in
        log.append(f"{left} items left for the next run: run again on this approval")
        trace(f"RUN item limit reached items_left={left}")
        if deferred is not None: deferred.append(left)
        return result("PARTIAL")
    mark_step("attach/verify bill PDFs")
    try: attached = attach(site, [f"{b[0]}/{b[1]}" for b in bills], log, [b[0] for b in bills], reopen)   # even if an item failed
    except (Cancelled, SessionLost): raise
    except Exception as e:
        trace(f"APPROVAL attachment failed: reason={reason(e)}")
        log.append(f"attachment failed: {type(e).__name__}: {e}")
        attached = None
    ok = sum(d["state"] == "ok" for d in diff)
    if ok < len(diff): return result("PARTIAL" if ok else "FAILED")
    return result("ATTACH_FAILED" if attached is None else "ATTACHED" if attached else "ITEMS_ADDED")

def main():
    run = db("GET", "hio_run", params={"id": "eq.1", "select": "*"})[0]
    if run["status"] == "CANCEL": return run_row(status="CANCELLED")
    if run["status"] != "QUEUED": return print("no queued run")
    stage = "reading the app data"
    try:
        mode, ids = run["mode"], run["ids"]
        trace(f"RUN begin mode={mode} approvals={len(ids)} allow_extra={bool(run.get('allow_extra'))} allow_other={bool(run.get('allow_other'))} "
              f"allow_other_column={'present' if 'allow_other' in run else 'MISSING'}")
        global ACCEPT_SITE_PRICE
        ACCEPT_SITE_PRICE = mode == "apply" and bool(run.get("allow_price"))
        trace(f"RUN accept_site_price={ACCEPT_SITE_PRICE}")
        run_row(status="RUNNING")
        if mode in ("inspect", "submit"):
            site = Site()
            login = lambda: site.login(os.environ["HIO_USER"].strip("\r\n"), os.environ["HIO_PASSWORD"].strip("\r\n"))
            stage = "logging in to the HIO site"
            login()
            stage = "reviewing invoices"
            outcome = review(site, [str(i) for i in ids], mode == "submit", login)
            print("finished:", mode, outcome)
            return run_row(status="DONE", captcha_image=None, message=", ".join(f"{k}={v}" for k, v in sorted(outcome.items())))
        if mode == "attach":
            site = Site()
            login = lambda: site.login(os.environ["HIO_USER"].strip("\r\n"), os.environ["HIO_PASSWORD"].strip("\r\n"))
            stage = "logging in to the HIO site"
            login()
            stage = "attaching the claim papers"
            outcome = attach_only(site, [str(i) for i in ids], login)
            print("finished: attach", outcome)
            bad = {k: v for k, v in outcome.items() if k != "ATTACHED"}
            if bad:
                run_row(status="FAILED", message="Approval results: " + ", ".join(f"{k}={v}" for k, v in sorted(bad.items())), captcha_image=None)
                sys.exit("some approvals were not attached; see the app")
            return run_row(status="DONE", captcha_image=None)
        approvals, lines = {}, {}
        for approval_id in ids:                        # read the app before touching the site
            rows = load_lines(approval_id, bool(run.get("allow_other"))) if mode != "sync" else \
                   db("GET", "v_hio_approvals", params={"approval_id": "eq." + approval_id})
            if rows: approvals[approval_id], lines[approval_id] = rows[0], rows
            if mode != "sync":
                un = [r for r in rows if not r.get("mapped")]
                trace(f"LINES loaded n={len(rows)} mapped={len(rows) - len(un)} unmapped={len(un)} unmapped_named={sum(bool(str(r.get('item_name') or '').strip()) for r in un)} "
                      f"unmapped_priced={sum(float(r.get('unit_price') or 0) > 0 and float(r.get('quantity') or 0) > 0 for r in un)} dates={len({str(r.get('service_date'))[:10] for r in rows})}")
        if not approvals: raise Refused("NO_UNCLAIMED_LINES", "no unclaimed dispensing on the chosen approvals")
        site = Site()
        login = lambda: site.login(os.environ["HIO_USER"].strip("\r\n"), os.environ["HIO_PASSWORD"].strip("\r\n"))
        stage = "logging in to the HIO site"
        login()
        stage = "reading the HIO lists" if mode == "sync" else "processing approvals"
        trace(f"RUN portal session ready; next_stage={stage}")
        if mode == "sync": sync(site, approvals)
        else:
            index, outcome = load_index(), {}
            limit, deferred = int(os.environ.get("HIO_MAX_ITEMS") or 30), []
            budget = [limit] if limit > 0 else None
            trace(f"RUN item limit={limit} remembered_services={len(index)}")
            done, handled, other = 0, set(), bool(run.get("allow_other"))
            for chosen in approvals:
                if chosen in handled: continue
                run_row()
                mark_step("load selected approval family")
                family = [(chosen, lines[chosen])]
                for retry in (True, False):
                    try:
                        family = load_family(lines[chosen][0]["approval_number"], other) or family
                        fields = one(site, family, mode == "apply", run["allow_extra"], index, other, budget, deferred)
                    except SessionLost:
                        trace(f"APPROVAL session lost at step={CURRENT_STEP}; retry={retry}")
                        if retry:
                            mark_step("re-login after lost portal session")
                            login(); continue
                        fields = {"status": "FAILED", "log": ["the site session was lost twice"]}
                    except Cancelled: raise
                    except Exception as e:
                        trace(f"APPROVAL FAILED at step={CURRENT_STEP} reason={reason(e)}")
                        fields = {"status": "FAILED", "log": [f"{type(e).__name__}: {e}"]}
                    break
                if fields.get("status") in ("FAILED", "PARTIAL", "ATTACH_FAILED", "NOT_PENDING"):
                    trace(f"APPROVAL RESULT status={fields.get('status')} failed_step={CURRENT_STEP}; see app result for reason")
                else:
                    trace(f"APPROVAL RESULT status={fields.get('status')} last_step={CURRENT_STEP}")
                for member, _ in family:
                    job_row(member, mode=mode, **fields)
                    handled.add(member)
                done = len(handled & set(approvals))
                outcome[fields["status"]] = outcome.get(fields["status"], 0) + 1
                run_row(done=done); save_index(index)
        trace(f"RUN processing loop ended outcomes={outcome if mode != 'sync' else {'sync': 'complete'}}")
        if mode == "sync":
            run_row(status="DONE", captcha_image=None)
            return print("finished: sync (reads the lists only)")
        print("finished:", mode, outcome)
        failures = set(outcome) & {"FAILED", "REVIEW", "NOT_PENDING", "PARTIAL", "ATTACH_FAILED"}
        if failures == {"PARTIAL"} and len(deferred) == outcome["PARTIAL"]:     # nothing failed outright, items are only waiting
            run_row(status="DONE", message=f"{sum(deferred)} items left: run again", captcha_image=None)
            return print("finished: items left for the next run")
        if failures:
            run_row(status="FAILED", message="Approval results: " + ", ".join(f"{k}={outcome[k]}" for k in sorted(failures)), captcha_image=None)
            sys.exit("some approvals were not completed; see preceding APPROVAL FAILED/RESULT log lines and app details")
        run_row(status="DONE", captcha_image=None)
    except Cancelled:
        run_row(status="CANCELLED", captcha_image=None); print("cancelled")
    except Exception as e:
        trace(f"RUN failed stage={stage} reason={reason(e)}")
        run_row(status="FAILED", message=f"{stage}: {type(e).__name__}: {e}", captcha_image=None)
        # public log: our own fixed texts or an HTTP status, never URLs or page content
        code = getattr(getattr(e, "response", None), "status_code", None)
        safe = f"reason {e.code}" if isinstance(e, Refused) else str(e).split(" Site said:")[0] if type(e) is RuntimeError else f"HTTP {code}" if code else "details are in the app"
        sys.exit(f"failed while {stage}: {type(e).__name__}: {safe}")

if __name__ == "__main__":
    try: main()
    except Exception as e: sys.exit("error: " + reason(e))   # public log: a fixed reason code or the error type only
