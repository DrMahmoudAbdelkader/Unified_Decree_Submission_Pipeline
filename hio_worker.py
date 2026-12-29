"""HIO portal worker, run by .github/workflows/hio.yml. It never submits an invoice.
  sync  : where is each approval on the site (pending invoices / new decisions / not found)
  check : compare the app's unclaimed dispensing with the pending invoice, change nothing
  apply : add only what is missing, then compare again"""HIO portal worker, run by .github/workflows/hio.yml. It never submits an invoice.
  sync  : where is each approval on the site (pending invoices / new decisions / not found)
  check : compare the app's unclaimed dispensing with the pending invoice, change nothing
  apply : add only what is missing, then compare again
An item with no HIO code (not mapped, or a custom "other" line) is added through the portal's
"other service" box (name, quantity, price) when the run was started with allow_other.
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
CAPTCHA_DIGITS, LOGIN_ATTEMPTS = 5, 3       # 2 by OCR, then 1 typed by you; low to avoid locking the account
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
            if "txtloginName" not in r.text and "ProviderLogin" not in r.url: return
            label = make_soup(r.text).find(id=re.compile(r"(lbl|Label).*(msg|error|mess)", re.I))
            said.append(f"{attempt} ({'typed' if typed else 'OCR'}): {label.get_text(' ', strip=True) if label else 'no message'}")
            time.sleep(0.5)
        hint = " | a secret starts or ends with a space" if user != user.strip() or password != password.strip() else ""
        raise RuntimeError(f"login failed after {LOGIN_ATTEMPTS} attempts. Site said: {'; '.join(said)}{hint}")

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
    def post(s, target="", button=None, arg="", files=None, **changes):
        d = s.fields(); d.update({k if k.startswith("ctl00") else C + k: v for k, v in changes.items()})
        d["__EVENTTARGET"], d["__EVENTARGUMENT"] = (target if target.startswith("ctl00") else C + target) if target else "", arg
        if button:
            b = s.page.select_one(f'[name="{C + button}"]')
            if not b: raise RuntimeError(f"button {button} is not on the page")
            d[C + button] = b.get("value", "")
        s._take(s.h.post(s.url, data=d, files=files, timeout=600, headers={"Referer": s.url, "Origin": ORIGIN}))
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
    """the site may shorten or re-space a typed name: treat the same price and a name that starts the same as one item"""
    out = {}
    for key, row in have.items():
        if key[0] == "O" and key not in want:
            near = [k for k in want if k[0] == "O" and k[2] == key[2] and len(min(k[1], key[1], key=len)) >= 4
                    and (k[1].startswith(key[1]) or key[1].startswith(k[1]))]
            if len(near) == 1: key = near[0]
        if key in out: out[key][0] += row[0]
        else: out[key] = list(row)
    return out

def plan(lines, other=False):
    """{key: {qty, price, name, category}} of the app's unclaimed dispensing.
    A line with no HIO code is an 'other service' (key O, name, price) when other is on, otherwise the approval is refused."""
    parts = {}
    for l in lines: parts[l["purchase_id"]] = parts.get(l["purchase_id"], 0) + 1
    want = {}
    for l in lines:
        if not l["mapped"]:
            if not other: raise RuntimeError("an item has no HIO code: map it, or start the run with the 'other service' option")
            name, qty, price = re.sub(r"\s+", " ", str(l.get("item_name") or "")).strip(), float(l["quantity"] or 0), round(float(l["unit_price"] or 0), 2)
            if not name: raise RuntimeError("an unmapped line has no item name")
            if qty <= 0 or price <= 0: raise RuntimeError("an unmapped line has no quantity or no unit price: the site needs both")
            w = want.setdefault(other_key(name, price), {"qty": 0.0, "value": 0.0, "name": name, "category": None, "priced": True})
            w["qty"] += qty; w["value"] += qty * price
            continue
        key = ("S" if l["hio_list"].lower().startswith("serv") else "I", int(l["hio_code"]))
        w = want.setdefault(key, {"qty": 0.0, "value": 0.0, "name": l["hio_item_name"], "category": l["category"], "priced": True})
        w["qty"] += float(l["quantity"]); w["value"] += float(l["quantity"]) * float(l["unit_price"])
        if parts[l["purchase_id"]] > 1: w["priced"] = False      # one app line split into several codes
    for key, w in want.items(): w["price"] = key[2] if key[0] == "O" else round(w["value"] / w["qty"], 3) if w["priced"] and w["qty"] else None
    return want

def compare(want, site_items):
    out = []
    for key in sorted(set(want) | set(site_items)):
        a, b = want.get(key), site_items.get(key)
        state = "missing" if not b else "extra" if not a else "qty" if abs(a["qty"] - b[0]) > 1e-6 else "ok"
        out.append({"list": key[0], "code": 0 if key[0] == "O" else key[1], "name": a["name"] if a else b[2], "state": state,
                    "app_qty": a and a["qty"], "app_price": a and a["price"], "site_qty": b and b[0], "site_price": b and b[1]})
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
        else: raise RuntimeError("several dispensing dates and no bill period: open the approval in the app and choose it")
    chosen = [l for l in lines if start <= (l["service_date"] or "")[:10] <= end]
    if not chosen: raise RuntimeError("no dispensing inside the chosen bill period")
    if kind == "in" and len(chosen) != len(lines): raise RuntimeError("inpatient: some dispensing is outside the stay period")
    return start, end, chosen

def period(site):
    rows = site.table("grdInvoice")
    return (rows[0][1][:10], rows[0][2][:10]) if rows and len(rows[0]) > 2 else ("", "")

def set_period(site, start, end):
    if period(site) == (start, end): return
    button = site.page.select_one(f'[name="{C}btnExcute"]')
    if not button or button.has_attr("disabled"): raise RuntimeError("the site does not allow changing the bill period now")
    site.post(target="txtEnd", txtStart=start, txtEnd=end)
    site.post(button="btnExcute", txtStart=start, txtEnd=end)
    if period(site) != (start, end): raise RuntimeError("the site did not save the bill period: " + site.text("lbmsgExcute"))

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
    raise RuntimeError(f"could not delete code {code}")

def make_pdf(parts):
    """merge the PDFs; the site rejects 1MB and more, so re-render in grey until it fits"""
    import fitz
    doc = fitz.open()
    for data in parts: doc.insert_pdf(fitz.open(stream=data, filetype="pdf"))
    data = doc.tobytes(garbage=4, deflate=True)
    for dpi, quality in ((150, 70), (120, 60), (100, 50), (85, 40)):
        if len(data) < 1_000_000: break
        small = fitz.open()
        for page in doc:
            new = small.new_page(width=page.rect.width, height=page.rect.height)
            new.insert_image(new.rect, stream=page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY).tobytes("jpg", jpg_quality=quality))
        data = small.tobytes(garbage=4, deflate=True)
    if len(data) >= 1_000_000: raise RuntimeError(f"the PDF is still {len(data) // 1024} KB after compression")
    return data

def stored_pdfs(folder):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    h, base = {"apikey": key, "Authorization": "Bearer " + key}, os.environ["SUPABASE_URL"] + "/storage/v1/object/"
    r = requests.post(base + "list/hio-docs", headers=h, json={"prefix": folder, "limit": 100, "sortBy": {"column": "name", "order": "asc"}}, timeout=60)
    r.raise_for_status()
    out = []
    for f in r.json():
        d = requests.get(base + f"hio-docs/{folder}/{f['name']}", headers=h, timeout=120); d.raise_for_status(); out.append(d.content)
    return out

def attach(site, folders, log):
    if site.table("grdDoc"): log.append("the invoice already has an attachment: nothing uploaded"); return True
    parts = [p for folder in folders for p in stored_pdfs(folder)]
    if not parts: log.append("items done; no PDF was uploaded in the app for this bill"); return False
    pdf = make_pdf(parts)
    site.post(button="btnUpload", files={C + "FileUpload1": ("attachment.pdf", pdf, "application/pdf")}, drpDocType="7")
    if not site.table("grdDoc"): raise RuntimeError("the site did not keep the attachment: " + site.text("lbmsg_doc"))
    log.append(f"attached {len(pdf) // 1024} KB PDF")
    return True

class PriceConflict(RuntimeError): pass
APPROVAL = None

def record_price(kind, code, name, app_price, site_price):
    """-> True when a person already approved sending this item at this site price; otherwise it is reported as OPEN"""
    q = {"approval_id": "eq." + APPROVAL, "list": "eq." + kind, "code": "eq." + str(code)}
    old = db("GET", "hio_price_conflicts", params=q)
    same = bool(old) and abs(float(old[0]["site_price"]) - site_price) <= 0.01
    if same and old[0]["status"] == "FORCED": return True
    if not (same and old[0]["status"] == "OPEN"):
        db("POST", "hio_price_conflicts", params={"on_conflict": "approval_id,list,code"}, headers={"Prefer": "resolution=merge-duplicates"},
           json={"approval_id": APPROVAL, "list": kind, "code": str(code), "item_name": name, "app_price": app_price, "site_price": site_price,
                 "status": "OPEN", "note": None, "decided_by": None, "decided_at": None, "detected_at": now()})
    return False

def check_price(kind, code, name, price, box):
    fixed = number_(box.get("value")) if box and box.get("value") else 0
    if price and fixed and abs(fixed - price) > 0.01 and not record_price(kind, code, name, price, fixed):
        raise PriceConflict(f"the site enforces {fixed:g} but the purchasing says {price:g}: review it under price conflicts")

def add_service(site, code, qty, price, index):
    if not index:                                     # walk the site's category tree once
        for m in list(site.options("radMasterClass")):
            site.pick("radMasterClass", m)
            for c in list(site.options("drpClassification")):
                site.pick("drpClassification", c)
                index.update({v: (m, c) for v in site.options("drpservice")})
    if str(code) not in index: raise RuntimeError(f"service {code} is not offered by the site")
    m, c = index[str(code)]
    site.pick("radMasterClass", m); site.pick("drpClassification", c); site.pick("drpservice", str(code))
    box = site.page.select_one(f'[name="{C}txtservicePrice"]')   # editable only when the site has no fixed price
    check_price("S", code, str(code), price, box)
    extra = {"txtservicePrice": f"{price:g}"} if price and box and not box.has_attr("disabled") and not box.get("value") else {}
    site.post(target="btnAdd", txtServiceID=str(code), txtCount=f"{qty:g}", **extra)

def add_drug(site, code, qty, price, category):
    """choose by the drug's code box, as a person does, and save only if the site really selected that drug"""
    def choose():
        site.post(target="txtDrugID", txtDrugID=str(code))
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
    if not find(): raise RuntimeError(f"drug {code} was not found on the site")
    box = site.page.select_one(f'[name="{C}txtprice"]')
    check_price("I", code, str(code), price, box)
    extra = {}
    if box and not box.has_attr("disabled"):          # the site has no fixed price for it
        if not price: raise RuntimeError(f"drug {code}: the app has no single unit price for it")
        extra["txtprice"] = f"{price:g}"
    site.post(button="btndrugsave", txtDrugID=str(code), txtDrugCount=f"{qty:g}", **extra)

def add_other(site, name, qty, price):
    """the portal's 'other service' box: needs the bill dates saved first, then name, count and price"""
    if not site.page.select_one(f'[name="{C}txtOtherserv"]'): raise RuntimeError("the site's 'other service' box is not on the page")
    site.post(button="btnOthersave", txtOtherserv=name, txtotherCount=f"{qty:g}", txtpriceOther=f"{price:g}")
    if "تواريخ" in site.text("lbmsg"): raise RuntimeError("the site wants the bill period saved first")

def label(key): return "other service" if key[0] == "O" else key[1]

def add_missing(site, missing, want, index, reopen, log):
    """one item failing or raising a warning must not stop the others: reopen the approval for a clean form"""
    dirty = False
    for key in missing:
        w, error = want[key], ""
        for _ in range(2):
            run_row()                                  # heartbeat and cancel
            try:
                if dirty: reopen(); dirty = False
                if key in align(want, on_invoice(site)): break
                if key[0] == "O": add_other(site, w["name"], w["qty"], w["price"])
                elif key[0] == "S": add_service(site, key[1], w["qty"], w["price"], index)
                else: add_drug(site, key[1], w["qty"], w["price"], w["category"])
                if site.text("lbAlert"):
                    log.append(f"site warning for {label(key)}: {site.text('lbAlert')}")
                    dirty = True
                if key in align(want, on_invoice(site)): break
                error = site.text("lbmsgDrug" if key[0] == "I" else "lbmsg") or "the invoice did not show it"
            except (Cancelled, SessionLost): raise
            except PriceConflict as e: log.append(f"PRICE CONFLICT {label(key)} {w['name']}: {e}"); dirty = True; break
            except Exception as e: error = f"{type(e).__name__}: {e}"
            dirty = True
        else: log.append(f"NOT ADDED {label(key)} {w['name']}: {error}")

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
    if site.page.select_one(f'#{I}grddecision a[href*="Page$"]'): raise RuntimeError("the new-decisions list has pages: not handled")
    for approval_id, a in approvals.items():
        number = base_number(a["approval_number"])
        hit = next((r for r in pending if number in r), None)
        state = "PENDING" if hit else "NEW" if any(number in r for r in new) else "NOT_FOUND"
        job_row(approval_id, site_state=state, invoice_no=(hit[-1] or None) if hit else None)

def one(site, family, apply, replace, index, other=False):
    """one invoice: the original approval together with its extensions. family = [(approval_id, lines)], original first"""
    global APPROVAL
    APPROVAL = approval_id = family[0][0]
    bills = []
    for member, rows in family:
        try: bills.append((member, *bill_plan(member, rows)))
        except RuntimeError as e: raise RuntimeError(f"{rows[0]['approval_number']}: {e}")
    start, end = min(b[1] for b in bills), max(b[2] for b in bills)
    lines = [l for b in bills for l in b[3]]
    extensions = [rows[0]["approval_number"].strip() for _, rows in family if base_number(rows[0]["approval_number"]) != rows[0]["approval_number"].strip()]
    want, log = plan(lines, other), []
    if len(family) > 1: log.append("billed together on the original approval: " + ", ".join(rows[0]["approval_number"] for _, rows in family))
    if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]):
        return {"status": "NOT_PENDING", "log": ["not in pending invoices: a new decision must be accepted on the site first"]}
    unlisted = [n for n in extensions if not any(n in r for r in site.table("grdRenewed"))]
    if unlisted: raise RuntimeError("extension not listed under its original approval: " + ", ".join(unlisted))
    inv = invoice_no(site)
    if not inv: return {"status": "NOT_PENDING", "site_state": "PENDING", "log": ["the site shows no invoice for this approval"]}
    diff = compare(want, align(want, on_invoice(site)))
    for d in diff:                                      # lines already on the invoice at another price
        if d["state"] == "ok" and d["list"] != "O" and d["app_price"] and d["site_price"] and abs(d["app_price"] - d["site_price"]) > 0.01:
            if not record_price(d["list"], d["code"], d["name"], d["app_price"], d["site_price"]): log.append(f"PRICE CONFLICT {d['code']} {d['name']}: site {d['site_price']:g}, purchasing {d['app_price']:g}")
    result = lambda status: {"status": status, "site_state": "PENDING", "invoice_no": inv, "diff": diff, "log": log}
    log.append(f"bill period in app {start} to {end}; on site {' to '.join(period(site))}")
    if not apply: return result("MATCHED" if all(d["state"] == "ok" for d in diff) and period(site) == (start, end) else "CHECKED")
    wrong = [d for d in diff if d["state"] in ("extra", "qty")]
    if wrong and not replace:
        log.append("nothing changed: the invoice has other items or quantities (tick the delete option to replace them)")
        return result("REVIEW")
    def reopen():
        if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]): raise RuntimeError("could not reopen the invoice")
    try:
        set_period(site, start, end)
        for d in wrong:
            run_row()
            delete_code(site, d["list"], d["code"], d["name"], d["site_price"] if d["site_price"] is not None else d["app_price"])
        have = align(want, on_invoice(site))
        add_missing(site, [k for k in want if k not in have], want, index, reopen, log)
        reopen()
        diff = compare(want, align(want, on_invoice(site)))   # trust only what the invoice shows now
    except (Cancelled, SessionLost): raise
    except Exception as e:
        log.append(f"{type(e).__name__}: {e}")
        return result("FAILED")
    try: attached = attach(site, [f"{b[0]}/{b[1]}" for b in bills], log)   # even if an item failed
    except (Cancelled, SessionLost): raise
    except Exception as e:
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
        run_row(status="RUNNING")
        approvals, lines = {}, {}
        for approval_id in ids:                        # read the app before touching the site
            rows = load_lines(approval_id, bool(run.get("allow_other"))) if mode != "sync" else \
                   db("GET", "v_hio_approvals", params={"approval_id": "eq." + approval_id})
            if rows: approvals[approval_id], lines[approval_id] = rows[0], rows
        if not approvals: raise RuntimeError("no unclaimed dispensing on the chosen approvals")
        site = Site()
        login = lambda: site.login(os.environ["HIO_USER"].strip("\r\n"), os.environ["HIO_PASSWORD"].strip("\r\n"))
        stage = "logging in to the HIO site"
        login()
        stage = "reading the HIO lists" if mode == "sync" else "processing approvals"
        if mode == "sync": sync(site, approvals)
        else:
            index, outcome = {}, {}
            done, handled, other = 0, set(), bool(run.get("allow_other"))
            for chosen in approvals:
                if chosen in handled: continue
                run_row()
                family = [(chosen, lines[chosen])]
                for retry in (True, False):
                    try:
                        family = load_family(lines[chosen][0]["approval_number"], other) or family
                        fields = one(site, family, mode == "apply", run["allow_extra"], index, other)
                    except SessionLost:
                        if retry: login(); continue
                        fields = {"status": "FAILED", "log": ["the site session was lost twice"]}
                    except Cancelled: raise
                    except Exception as e: fields = {"status": "FAILED", "log": [f"{type(e).__name__}: {e}"]}
                    break
                for member, _ in family:
                    job_row(member, mode=mode, **fields)
                    handled.add(member)
                done = len(handled & set(approvals))
                outcome[fields["status"]] = outcome.get(fields["status"], 0) + 1
                run_row(done=done)
        run_row(status="DONE", captcha_image=None)
        if mode == "sync": return print("finished: sync (reads the lists only)")
        print("finished:", mode, outcome)             # counts only
        if set(outcome) & {"FAILED", "REVIEW", "NOT_PENDING", "PARTIAL", "ATTACH_FAILED"}: sys.exit("some approvals were not completed: see the app")
    except Cancelled:
        run_row(status="CANCELLED", captcha_image=None); print("cancelled")
    except Exception as e:
        run_row(status="FAILED", message=f"{stage}: {type(e).__name__}: {e}", captcha_image=None)
        # public log: our own fixed texts or an HTTP status, never URLs or page content
        code = getattr(getattr(e, "response", None), "status_code", None)
        safe = str(e).split(" Site said:")[0] if type(e) is RuntimeError else f"HTTP {code}" if code else "details are in the app"
        sys.exit(f"failed while {stage}: {type(e).__name__}: {safe}")

if __name__ == "__main__":
    try: main()
    except Exception as e: sys.exit("error: " + type(e).__name__)   # public log: type only
An item with no HIO code (not mapped, or a custom "other" line) is added through the portal's
"other service" box (name, quantity, price) when the run was started with allow_other.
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
CAPTCHA_DIGITS, LOGIN_ATTEMPTS = 5, 3       # 2 by OCR, then 1 typed by you; low to avoid locking the account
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
            if "txtloginName" not in r.text and "ProviderLogin" not in r.url: return
            label = make_soup(r.text).find(id=re.compile(r"(lbl|Label).*(msg|error|mess)", re.I))
            said.append(f"{attempt} ({'typed' if typed else 'OCR'}): {label.get_text(' ', strip=True) if label else 'no message'}")
            time.sleep(0.5)
        hint = " | a secret starts or ends with a space" if user != user.strip() or password != password.strip() else ""
        raise RuntimeError(f"login failed after {LOGIN_ATTEMPTS} attempts. Site said: {'; '.join(said)}{hint}")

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
    def post(s, target="", button=None, arg="", files=None, **changes):
        d = s.fields(); d.update({k if k.startswith("ctl00") else C + k: v for k, v in changes.items()})
        d["__EVENTTARGET"], d["__EVENTARGUMENT"] = (target if target.startswith("ctl00") else C + target) if target else "", arg
        if button:
            b = s.page.select_one(f'[name="{C + button}"]')
            if not b: raise RuntimeError(f"button {button} is not on the page")
            d[C + button] = b.get("value", "")
        s._take(s.h.post(s.url, data=d, files=files, timeout=600, headers={"Referer": s.url, "Origin": ORIGIN}))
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
    """the site may shorten or re-space a typed name: treat the same price and a name that starts the same as one item"""
    out = {}
    for key, row in have.items():
        if key[0] == "O" and key not in want:
            near = [k for k in want if k[0] == "O" and k[2] == key[2] and len(min(k[1], key[1], key=len)) >= 4
                    and (k[1].startswith(key[1]) or key[1].startswith(k[1]))]
            if len(near) == 1: key = near[0]
        if key in out: out[key][0] += row[0]
        else: out[key] = list(row)
    return out

def plan(lines, other=False):
    """{key: {qty, price, name, category}} of the app's unclaimed dispensing.
    A line with no HIO code is an 'other service' (key O, name, price) when other is on, otherwise the approval is refused."""
    parts = {}
    for l in lines: parts[l["purchase_id"]] = parts.get(l["purchase_id"], 0) + 1
    want = {}
    for l in lines:
        if not l["mapped"]:
            if not other: raise RuntimeError("an item has no HIO code: map it, or start the run with the 'other service' option")
            name, qty, price = re.sub(r"\s+", " ", str(l.get("item_name") or "")).strip(), float(l["quantity"] or 0), round(float(l["unit_price"] or 0), 2)
            if not name: raise RuntimeError("an unmapped line has no item name")
            if qty <= 0 or price <= 0: raise RuntimeError("an unmapped line has no quantity or no unit price: the site needs both")
            w = want.setdefault(other_key(name, price), {"qty": 0.0, "value": 0.0, "name": name, "category": None, "priced": True})
            w["qty"] += qty; w["value"] += qty * price
            continue
        key = ("S" if l["hio_list"].lower().startswith("serv") else "I", int(l["hio_code"]))
        w = want.setdefault(key, {"qty": 0.0, "value": 0.0, "name": l["hio_item_name"], "category": l["category"], "priced": True})
        w["qty"] += float(l["quantity"]); w["value"] += float(l["quantity"]) * float(l["unit_price"])
        if parts[l["purchase_id"]] > 1: w["priced"] = False      # one app line split into several codes
    for key, w in want.items(): w["price"] = key[2] if key[0] == "O" else round(w["value"] / w["qty"], 3) if w["priced"] and w["qty"] else None
    return want

def compare(want, site_items):
    out = []
    for key in sorted(set(want) | set(site_items)):
        a, b = want.get(key), site_items.get(key)
        state = "missing" if not b else "extra" if not a else "qty" if abs(a["qty"] - b[0]) > 1e-6 else "ok"
        out.append({"list": key[0], "code": 0 if key[0] == "O" else key[1], "name": a["name"] if a else b[2], "state": state,
                    "app_qty": a and a["qty"], "app_price": a and a["price"], "site_qty": b and b[0], "site_price": b and b[1]})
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
        else: raise RuntimeError("several dispensing dates and no bill period: open the approval in the app and choose it")
    chosen = [l for l in lines if start <= (l["service_date"] or "")[:10] <= end]
    if not chosen: raise RuntimeError("no dispensing inside the chosen bill period")
    if kind == "in" and len(chosen) != len(lines): raise RuntimeError("inpatient: some dispensing is outside the stay period")
    return start, end, chosen

def period(site):
    rows = site.table("grdInvoice")
    return (rows[0][1][:10], rows[0][2][:10]) if rows and len(rows[0]) > 2 else ("", "")

def set_period(site, start, end):
    if period(site) == (start, end): return
    button = site.page.select_one(f'[name="{C}btnExcute"]')
    if not button or button.has_attr("disabled"): raise RuntimeError("the site does not allow changing the bill period now")
    site.post(target="txtEnd", txtStart=start, txtEnd=end)
    site.post(button="btnExcute", txtStart=start, txtEnd=end)
    if period(site) != (start, end): raise RuntimeError("the site did not save the bill period: " + site.text("lbmsgExcute"))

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
    raise RuntimeError(f"could not delete code {code}")

def make_pdf(parts):
    """merge the PDFs; the site rejects 1MB and more, so re-render in grey until it fits"""
    import fitz
    doc = fitz.open()
    for data in parts: doc.insert_pdf(fitz.open(stream=data, filetype="pdf"))
    data = doc.tobytes(garbage=4, deflate=True)
    for dpi, quality in ((150, 70), (120, 60), (100, 50), (85, 40)):
        if len(data) < 1_000_000: break
        small = fitz.open()
        for page in doc:
            new = small.new_page(width=page.rect.width, height=page.rect.height)
            new.insert_image(new.rect, stream=page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY).tobytes("jpg", jpg_quality=quality))
        data = small.tobytes(garbage=4, deflate=True)
    if len(data) >= 1_000_000: raise RuntimeError(f"the PDF is still {len(data) // 1024} KB after compression")
    return data

def stored_pdfs(folder):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    h, base = {"apikey": key, "Authorization": "Bearer " + key}, os.environ["SUPABASE_URL"] + "/storage/v1/object/"
    r = requests.post(base + "list/hio-docs", headers=h, json={"prefix": folder, "limit": 100, "sortBy": {"column": "name", "order": "asc"}}, timeout=60)
    r.raise_for_status()
    out = []
    for f in r.json():
        d = requests.get(base + f"hio-docs/{folder}/{f['name']}", headers=h, timeout=120); d.raise_for_status(); out.append(d.content)
    return out

def attach(site, approval_id, start, log):
    if site.table("grdDoc"): log.append("the invoice already has an attachment: nothing uploaded"); return True
    parts = stored_pdfs(f"{approval_id}/{start}")
    if not parts: log.append("items done; no PDF was uploaded in the app for this bill"); return False
    pdf = make_pdf(parts)
    site.post(button="btnUpload", files={C + "FileUpload1": ("attachment.pdf", pdf, "application/pdf")}, drpDocType="7")
    if not site.table("grdDoc"): raise RuntimeError("the site did not keep the attachment: " + site.text("lbmsg_doc"))
    log.append(f"attached {len(pdf) // 1024} KB PDF")
    return True

class PriceConflict(RuntimeError): pass
APPROVAL = None

def record_price(kind, code, name, app_price, site_price):
    """-> True when a person already approved sending this item at this site price; otherwise it is reported as OPEN"""
    q = {"approval_id": "eq." + APPROVAL, "list": "eq." + kind, "code": "eq." + str(code)}
    old = db("GET", "hio_price_conflicts", params=q)
    same = bool(old) and abs(float(old[0]["site_price"]) - site_price) <= 0.01
    if same and old[0]["status"] == "FORCED": return True
    if not (same and old[0]["status"] == "OPEN"):
        db("POST", "hio_price_conflicts", params={"on_conflict": "approval_id,list,code"}, headers={"Prefer": "resolution=merge-duplicates"},
           json={"approval_id": APPROVAL, "list": kind, "code": str(code), "item_name": name, "app_price": app_price, "site_price": site_price,
                 "status": "OPEN", "note": None, "decided_by": None, "decided_at": None, "detected_at": now()})
    return False

def check_price(kind, code, name, price, box):
    fixed = number_(box.get("value")) if box and box.get("value") else 0
    if price and fixed and abs(fixed - price) > 0.01 and not record_price(kind, code, name, price, fixed):
        raise PriceConflict(f"the site enforces {fixed:g} but the purchasing says {price:g}: review it under price conflicts")

def add_service(site, code, qty, price, index):
    if not index:                                     # walk the site's category tree once
        for m in list(site.options("radMasterClass")):
            site.pick("radMasterClass", m)
            for c in list(site.options("drpClassification")):
                site.pick("drpClassification", c)
                index.update({v: (m, c) for v in site.options("drpservice")})
    if str(code) not in index: raise RuntimeError(f"service {code} is not offered by the site")
    m, c = index[str(code)]
    site.pick("radMasterClass", m); site.pick("drpClassification", c); site.pick("drpservice", str(code))
    box = site.page.select_one(f'[name="{C}txtservicePrice"]')   # editable only when the site has no fixed price
    check_price("S", code, str(code), price, box)
    extra = {"txtservicePrice": f"{price:g}"} if price and box and not box.has_attr("disabled") and not box.get("value") else {}
    site.post(target="btnAdd", txtServiceID=str(code), txtCount=f"{qty:g}", **extra)

def add_drug(site, code, qty, price, category):
    """choose by the drug's code box, as a person does, and save only if the site really selected that drug"""
    def choose():
        site.post(target="txtDrugID", txtDrugID=str(code))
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
    if not find(): raise RuntimeError(f"drug {code} was not found on the site")
    box = site.page.select_one(f'[name="{C}txtprice"]')
    check_price("I", code, str(code), price, box)
    extra = {}
    if box and not box.has_attr("disabled"):          # the site has no fixed price for it
        if not price: raise RuntimeError(f"drug {code}: the app has no single unit price for it")
        extra["txtprice"] = f"{price:g}"
    site.post(button="btndrugsave", txtDrugID=str(code), txtDrugCount=f"{qty:g}", **extra)

def add_other(site, name, qty, price):
    """the portal's 'other service' box: needs the bill dates saved first, then name, count and price"""
    if not site.page.select_one(f'[name="{C}txtOtherserv"]'): raise RuntimeError("the site's 'other service' box is not on the page")
    site.post(button="btnOthersave", txtOtherserv=name, txtotherCount=f"{qty:g}", txtpriceOther=f"{price:g}")
    if "تواريخ" in site.text("lbmsg"): raise RuntimeError("the site wants the bill period saved first")

def label(key): return "other service" if key[0] == "O" else key[1]

def add_missing(site, missing, want, index, reopen, log):
    """one item failing or raising a warning must not stop the others: reopen the approval for a clean form"""
    dirty = False
    for key in missing:
        w, error = want[key], ""
        for _ in range(2):
            run_row()                                  # heartbeat and cancel
            try:
                if dirty: reopen(); dirty = False
                if key in align(want, on_invoice(site)): break
                if key[0] == "O": add_other(site, w["name"], w["qty"], w["price"])
                elif key[0] == "S": add_service(site, key[1], w["qty"], w["price"], index)
                else: add_drug(site, key[1], w["qty"], w["price"], w["category"])
                if site.text("lbAlert"):
                    log.append(f"site warning for {label(key)}: {site.text('lbAlert')}")
                    dirty = True
                if key in align(want, on_invoice(site)): break
                error = site.text("lbmsgDrug" if key[0] == "I" else "lbmsg") or "the invoice did not show it"
            except (Cancelled, SessionLost): raise
            except PriceConflict as e: log.append(f"PRICE CONFLICT {label(key)} {w['name']}: {e}"); dirty = True; break
            except Exception as e: error = f"{type(e).__name__}: {e}"
            dirty = True
        else: log.append(f"NOT ADDED {label(key)} {w['name']}: {error}")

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

def one(site, approval_id, lines, apply, replace, index, other=False):
    """returns the job fields for one approval"""
    global APPROVAL
    APPROVAL = approval_id
    start, end, lines = bill_plan(approval_id, lines)
    want, log = plan(lines, other), []
    if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]):
        return {"status": "NOT_PENDING", "log": ["not in pending invoices: a new decision must be accepted on the site first"]}
    inv = invoice_no(site)
    if not inv: return {"status": "NOT_PENDING", "site_state": "PENDING", "log": ["the site shows no invoice for this approval"]}
    diff = compare(want, align(want, on_invoice(site)))
    for d in diff:                                      # lines already on the invoice at another price
        if d["state"] == "ok" and d["list"] != "O" and d["app_price"] and d["site_price"] and abs(d["app_price"] - d["site_price"]) > 0.01:
            if not record_price(d["list"], d["code"], d["name"], d["app_price"], d["site_price"]): log.append(f"PRICE CONFLICT {d['code']} {d['name']}: site {d['site_price']:g}, purchasing {d['app_price']:g}")
    result = lambda status: {"status": status, "site_state": "PENDING", "invoice_no": inv, "diff": diff, "log": log}
    log.append(f"bill period in app {start} to {end}; on site {' to '.join(period(site))}")
    if not apply: return result("MATCHED" if all(d["state"] == "ok" for d in diff) and period(site) == (start, end) else "CHECKED")
    wrong = [d for d in diff if d["state"] in ("extra", "qty")]
    if wrong and not replace:
        log.append("nothing changed: the invoice has other items or quantities (tick the delete option to replace them)")
        return result("REVIEW")
    def reopen():
        if not open_pending(site, lines[0]["approval_number"], lines[0]["issue_date"]): raise RuntimeError("could not reopen the invoice")
    try:
        set_period(site, start, end)
        for d in wrong:
            run_row()
            delete_code(site, d["list"], d["code"], d["name"], d["site_price"] if d["site_price"] is not None else d["app_price"])
        have = align(want, on_invoice(site))
        add_missing(site, [k for k in want if k not in have], want, index, reopen, log)
        reopen()
        diff = compare(want, align(want, on_invoice(site)))   # trust only what the invoice shows now
    except (Cancelled, SessionLost): raise
    except Exception as e:
        log.append(f"{type(e).__name__}: {e}")
        return result("FAILED")
    try: attached = attach(site, approval_id, start, log)   # even if an item failed
    except (Cancelled, SessionLost): raise
    except Exception as e:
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
        run_row(status="RUNNING")
        approvals, lines = {}, {}
        for approval_id in ids:                        # read the app before touching the site
            rows = load_lines(approval_id, bool(run.get("allow_other"))) if mode != "sync" else \
                   db("GET", "v_hio_approvals", params={"approval_id": "eq." + approval_id})
            if rows: approvals[approval_id], lines[approval_id] = rows[0], rows
        if not approvals: raise RuntimeError("no unclaimed dispensing on the chosen approvals")
        site = Site()
        login = lambda: site.login(os.environ["HIO_USER"].strip("\r\n"), os.environ["HIO_PASSWORD"].strip("\r\n"))
        stage = "logging in to the HIO site"
        login()
        stage = "reading the HIO lists" if mode == "sync" else "processing approvals"
        if mode == "sync": sync(site, approvals)
        else:
            index, outcome = {}, {}
            for done, approval_id in enumerate(approvals, 1):
                run_row()
                for retry in (True, False):
                    try: fields = one(site, approval_id, lines[approval_id], mode == "apply", run["allow_extra"], index, bool(run.get("allow_other")))
                    except SessionLost:
                        if retry: login(); continue
                        fields = {"status": "FAILED", "log": ["the site session was lost twice"]}
                    except Cancelled: raise
                    except Exception as e: fields = {"status": "FAILED", "log": [f"{type(e).__name__}: {e}"]}
                    break
                job_row(approval_id, mode=mode, **fields)
                outcome[fields["status"]] = outcome.get(fields["status"], 0) + 1
                run_row(done=done)
        run_row(status="DONE", captcha_image=None)
        if mode == "sync": return print("finished: sync (reads the lists only)")
        print("finished:", mode, outcome)             # counts only
        if set(outcome) & {"FAILED", "REVIEW", "NOT_PENDING", "PARTIAL", "ATTACH_FAILED"}: sys.exit("some approvals were not completed: see the app")
    except Cancelled:
        run_row(status="CANCELLED", captcha_image=None); print("cancelled")
    except Exception as e:
        run_row(status="FAILED", message=f"{stage}: {type(e).__name__}: {e}", captcha_image=None)
        # public log: our own fixed texts or an HTTP status, never URLs or page content
        code = getattr(getattr(e, "response", None), "status_code", None)
        safe = str(e).split(" Site said:")[0] if type(e) is RuntimeError else f"HTTP {code}" if code else "details are in the app"
        sys.exit(f"failed while {stage}: {type(e).__name__}: {safe}")

if __name__ == "__main__":
    try: main()
    except Exception as e: sys.exit("error: " + type(e).__name__)   # public log: type only
