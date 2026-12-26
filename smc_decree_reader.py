# -*- coding: utf-8 -*-
"""SMC reading: login, request list, Details page, letters, recommendations, printed decree.
Taken from SMC_Decree_Requests_Extractor.py (same parsers); credentials come only from the environment."""
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta

import requests
from bs4 import BeautifulSoup

# =============================================================================
# CONFIGURATION
# =============================================================================
BASE_URL = "https://smc.smcegy.com"
USERNAME = os.environ.get("SMC_USERNAME") or ""
PASSWORD = os.environ.get("SMC_PASSWORD") or ""
OUTPUT_DIR = "."

SESSIONS = 10             # parallel sessions by default
MAX_SESSIONS = 45
DELAY = 0.2               # pause after each call, per session
REPORT_CHUNK_DAYS = 20    # longest period asked for in one report call (wider ones fail)
RECHECK_HOURS = 12        # non-final requests older than this in the cache are fetched again

log = logging.getLogger("smc_extractor")


class FetchError(Exception):
    """Data could not be obtained. Never treated as 'no data'."""


# =============================================================================
# TEXT HELPERS
# =============================================================================
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def en(text) -> str:
    return str(text or "").translate(_DIGITS)


def clean(text) -> str:
    return " ".join(str(text or "").split())


def norm_ar(text) -> str:
    """Folds the spelling variants the site mixes (أ/إ/آ, ى/ي, ة/ه)."""
    t = clean(text).translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ـ": None}))
    return t


def find_date(text):
    """First dd-mm-yyyy or yyyy/mm/dd date in the text (Arabic digits accepted)."""
    t = en(text)
    m = re.search(r"(20\d\d)[/\-](\d{1,2})[/\-](\d{1,2})", t)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.search(r"(\d{1,2})[/\-](\d{1,2})[/\-](20\d\d)", t)
        if not m:
            return None
        d, mo, y = map(int, m.groups())
    try:
        return date(y, mo, d)
    except ValueError:
        return None


APPROVED, REC_INIT, REC_FINAL, LETTER, OTHER = (
    "Final Decree", "Preliminary Recommendation", "Final Recommendation", "Admin Letter", "Other")


def category(status: str) -> str:
    s = norm_ar(status)
    if s.startswith("قرار نها"):
        return APPROVED
    if s.startswith("خطاب اداري"):
        return LETTER
    if s.startswith("توصيه") and "مبد" in s:
        return REC_INIT
    if s.startswith("توصيه") and "نها" in s:
        return REC_FINAL
    return OTHER          # includes "توصية مع عرض لجنة", "لجنة طبية", cancellations ...


def extract_value(text: str):
    """'... بنفقات 542 جنيه' -> 542.0"""
    found = re.findall(r"(\d[\d,]*(?:\.\d+)?)\s*(?:جنيه|جنية|ج\.م)", en(text))
    if not found:
        return None
    return float(found[-1].replace(",", ""))


# =============================================================================
# PARSERS (pure functions: HTML in, data out)
# =============================================================================
def soup_of(html: str) -> BeautifulSoup:
    s = BeautifulSoup(html, "html.parser")
    for t in s(["script", "style"]):
        t.extract()
    return s


def parse_report(raw) -> list:
    """SendRequestStatusJson: a JSON string that itself contains a JSON array."""
    data = raw
    for _ in range(3):
        if isinstance(data, str):
            data = json.loads(data)
    if not isinstance(data, list):
        raise ValueError("report response is not a list")
    rows = []
    for r in data:
        num = en(r.get("REQUESTID")).split(".")[0].strip()
        if not num:
            continue
        rd = str(r.get("REQUESTDATE") or "")
        m = re.search(r"/Date\((\d+)", rd)          # older serialisation, kept just in case
        if m:
            rd = (datetime.utcfromtimestamp(int(m.group(1)) / 1000) + timedelta(hours=3)).date().isoformat()
        rows.append({
            "request_no": num,
            "request_date": rd[:10],
            "patient_name": clean(r.get("CITIZENFULLNAMEARABIC")).rstrip(" -"),
            "national_id": en(r.get("CITIZENSSN")).split(".")[0].strip(),
            "facility": clean(r.get("SITEARABICNAME")).rstrip(" *"),
            "status": clean(r.get("STATUSARABICNAME")),
        })
    return rows


def parse_search(html: str, request_no: str) -> str:
    """GetRequests result -> the Details href (with hash) of exactly this request."""
    s = BeautifulSoup(html, "html.parser")
    for a in s.find_all("a", href=True):
        m = re.search(r"/Requests/Details/(\d+)", a["href"])
        if m and m.group(1) == request_no:
            return a["href"].strip()
    return ""


_UNSELECTED_OPTION = re.compile(r"<option(?![^>]*\bselected\b)[^>]*>[^<]*(?:</option>)?")


def parse_details(html: str) -> dict:
    # The page carries thousands of unused dropdown entries. Dropping them first makes
    # parsing several times faster, so parallel sessions do not queue behind it.
    html = _UNSELECTED_OPTION.sub("", html)
    s = BeautifulSoup(html, "html.parser")

    def value(**attrs):
        t = s.find("input", attrs=attrs)
        return clean(t.get("value")) if t else ""

    def selected(name):
        sel = s.find("select", attrs={"name": name})
        o = sel.find("option", selected=True) if sel else None
        return clean(o.get_text()) if o else ""

    plan = s.find("textarea", id="teatmentPlan")          # (the site's own spelling)
    d = {
        "page_request_no": value(id="requestID"),
        "treatment_plan": clean(plan.get_text(" ")) if plan else "",
        "plan_found": plan is not None,
        "diagnosis": value(id="initialICD10Name"),
        "procedure_type": selected("TREATMENTPROCEDUREID"),
        "diagnosis_group": selected("DIAGNOSIS.DEPARTMENTCODE"),
        "priority": selected("RequestImportance"),
        "committee_report_date": value(name="CHECKUPDATE"),
        "gender": value(id="Gender"),
        "birth_date": value(name="CITIZEN.CITIZENBIRTHDATE"),
        "treating_facility": value(name="recommHospital").rstrip(" *"),
        "decrees": [], "letters": [], "recommendations": [],
    }
    # Document links are read ONLY from their own column: elsewhere on the page the site
    # quotes previous decree numbers, which must not be picked up.
    columns = {"القرارات": [], "الخطابات الإدارية": [], "التوصيات": []}
    for th in s.find_all("th"):
        title = clean(th.get_text())
        if title in columns:
            for a in th.find_parent("table").find_all("a"):
                columns[title].append((a.get("onclick", "") + " " + a.get("href", ""), clean(a.get_text())))
    for code, text in columns["القرارات"]:
        m = re.search(r"DecreesReadyToSend=(\d+)", code)
        num = m.group(1) if m else en(text)
        if num.isdigit():
            d["decrees"].append(num)
    for code, text in columns["الخطابات الإدارية"]:
        num = en(text)
        if num.isdigit():
            d["letters"].append(num)
    for code, text in columns["التوصيات"]:
        num = en(text)
        if num.isdigit():
            d["recommendations"].append(num)
    for k in ("decrees", "letters", "recommendations"):
        d[k] = sorted(set(d[k]), key=int)
    return d


def parse_letter(html: str) -> dict:
    s = soup_of(html)
    out = {"text": "", "date": None, "request_no": ""}
    rows = s.find_all("tr")
    collecting, lines = False, []
    for tr in rows:
        cells = tr.find_all("td", recursive=False)
        joined = clean(tr.get_text(" "))
        if collecting:
            if tr.find_parent("table") is not body_table:
                continue
            if re.fullmatch(r"[\d\s/\\\-]*", en(joined)):      # reference numbers close the text
                if lines:
                    break
                continue
            lines.append(joined)
        elif joined == "نص الخطاب":
            collecting, body_table = True, tr.find_parent("table")
        elif "رقم الطلب" in joined and cells:
            m = re.search(r"رقم الطلب\D*(\d+)", en(joined))
            out["request_no"] = m.group(1) if m else ""
    out["text"] = " ".join(lines)
    whole = clean(s.get_text(" "))
    m = re.search(r"تاريخ اللجنة\s*([\d\-/]+)", en(whole)) or re.search(r"تحريرا?ً?\s*(?:في|فى)\s*([\d\-/]+)", en(whole))
    out["date"] = find_date(m.group(1)) if m else None
    return out


def parse_recommendation(html: str) -> dict:
    s = soup_of(html)
    whole = en(clean(s.get_text(" ")))
    paragraphs = [clean(p.get_text(" ")) for p in s.find_all("p")]
    body = [p for p in paragraphs if "الموافق" in p or "بنفقات" in p or "بمبلغ" in p]
    body = max(body or paragraphs or [""], key=len)
    m_date = re.search(r"تاريخ التوصية\s*:?\s*([\d\-/]+)", whole)
    m_req = re.search(r"رقم الطلب\s*:?\s*(\d+)", whole)
    m_prev = re.search(r"قرار سابق رقم\s*(\d{8,})", en(body))
    title = re.search(r"توصية\s+(مبدئية|مبدأية|نهائية)", whole)
    return {
        "title": title.group(0) if title else "",
        "text": body,
        "value": extract_value(body),
        "date": find_date(m_date.group(1)) if m_date else None,
        "request_no": m_req.group(1) if m_req else "",
        "previous_decree": m_prev.group(1) if m_prev else "",
    }


def parse_decree_document(html: str) -> dict:
    s = soup_of(html)
    paragraphs = [clean(p.get_text(" ")) for p in s.find_all("p")]
    body = next((p for p in paragraphs if p.startswith("بالموافقة")), "")
    issued = next((p for p in paragraphs if p.startswith(("تحريرا", "تحريراً"))), "")
    return {"text": body, "date": find_date(issued), "value": extract_value(body)}


# =============================================================================
# SITE CLIENT  (one logged-in session per worker thread)
# =============================================================================
class SMC:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/148.0 Safari/537.36"),
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        })

    def login(self):
        url = f"{BASE_URL}/smc/"                      # SMC moved sign-in here from /smc/Home/Index
        self.s.cookies.clear()
        page = self.s.get(url, timeout=45)
        tok = BeautifulSoup(page.text, "html.parser").find("input", {"name": "__RequestVerificationToken"})
        data = {"username": USERNAME, "password": PASSWORD}
        if tok:
            data["__RequestVerificationToken"] = tok["value"]
        r = self.s.post(url, data=data, timeout=45, headers={"Origin": BASE_URL, "Referer": url})
        if "تسجيل الخروج" not in r.text and "logout" not in r.text.lower():
            raise FetchError("login failed - check username / password")

    @staticmethod
    def _logged_out(r) -> bool:
        if r.status_code in (401, 302):
            return True
        return "mcit-logged-out" in r.text or ("/Home/Index" in r.url and 'name="password"' in r.text)

    def call(self, method, path, tries=5, **kw) -> str:
        url = BASE_URL + path
        kw.setdefault("timeout", 90)
        problem, relogins = "", 0
        attempt = 0
        while attempt < tries:
            try:
                r = self.s.request(method, url, **kw)
                if self._logged_out(r):
                    relogins += 1
                    if relogins > 3:
                        raise FetchError("session keeps expiring")
                    self.login()
                    continue
                if r.status_code == 200:
                    time.sleep(DELAY)
                    r.encoding = r.encoding or "utf-8"
                    return r.text
                problem = f"HTTP {r.status_code}"
            except requests.RequestException as exc:
                problem = type(exc).__name__
            attempt += 1
            if attempt < tries:
                time.sleep(min(60, 3 * 2 ** attempt))
        raise FetchError(f"{path.split('?')[0]}: {problem}")

    # --- the site's calls ----------------------------------------------------
    def report(self, start: date, end: date, ssn: str = "") -> list:
        payload = {
            "CitizenName": "",
            "StartDate": f"{start.month}/{start.day}/{start.year} 12:00:00 AM",
            "EndDate": f"{end.month}/{end.day}/{end.year} 11:59:59 PM",
            "SsnNumber": ssn, "RequestNumber": "", "RequestStatusId": "", "SystemUserId": "",
        }
        text = self.call("POST", "/smc//Reports/SendRequestStatusJson", data=payload, timeout=180,
                         headers={"X-Requested-With": "XMLHttpRequest"}, tries=3)
        try:
            return parse_report(text)
        except ValueError as exc:
            raise FetchError(f"unreadable report response: {exc}")

    def details_link(self, request_no: str) -> str:
        payload = {
            "requestId": request_no, "nationalId": "", "REQUESTIMPORTANCEID": "", "TreatmentProcdId": "",
            "patientName": "", "fromDate": "01-01-2015", "toDate": date.today().strftime("%m-%d-%Y"),
            "recommendHosId": "", "statusId": "", "cancerCase": "false", "source": "", "page": "1",
        }
        html = self.call("POST", "/smc/Requests/GetRequests", data=payload, headers={
            "X-Requested-With": "XMLHttpRequest", "Referer": f"{BASE_URL}/smc/Requests"})
        href = parse_search(html, request_no)
        if not href:
            raise FetchError("request not returned by the Requests search")
        return href

    def details(self, request_no: str):
        href = self.details_link(request_no)
        html = self.call("GET", href, headers={"Referer": f"{BASE_URL}/smc/Requests"})
        d = parse_details(html)
        if d["page_request_no"] != request_no or not d["plan_found"]:
            raise FetchError("details page not served correctly")
        return d, html

    def letter(self, letter_id: str) -> dict:
        return parse_letter(self.call("GET", f"/smc/Requests/_PrintLetters?RecommIDs={letter_id},"))

    def recommendation(self, request_no: str, rec_id: str) -> dict:
        return parse_recommendation(self.call(
            "GET", f"/smc/Decrees/PreDecreeRecommendation?RequestID={request_no}&recommID={rec_id}"))

    def decree_document(self, decree_no: str) -> dict:
        return parse_decree_document(self.call(
            "GET", f"/smc/Decrees/DecreeRecommendations?DecreesReadyToSend={decree_no}&isDetails=True"))


# =============================================================================
# ONE REQUEST
# =============================================================================
def save_diagnostic(request_no: str, html: str):
    pass          # patient pages are never written to the runner


def process(client: SMC, row: dict) -> dict:
    rec = dict(row, category=category(row["status"]), documents=[], notes=[], error="",
               decree_no="", value=None, decision_date="", response_text="", approval_text="",
               decree_issue_date="", previous_decree="")
    num = row["request_no"]
    try:
        d, page = client.details(num)
        for k in ("treatment_plan", "diagnosis", "procedure_type", "diagnosis_group", "priority",
                  "committee_report_date", "gender", "birth_date", "treating_facility"):
            rec[k] = d[k]
        m = re.search(r"(\d{3,6})\s*\)?\s*$", en(d["treatment_plan"]))
        rec["plan_code"] = m.group(1) if m else ""
        if not d["treatment_plan"]:
            rec["notes"].append("treatment plan box is empty on the site")
        cat = rec["category"]

        def add(kind, number, when, value, text):
            rec["documents"].append({"type": kind, "number": number,
                                     "date": when.isoformat() if when else "", "value": value, "text": text})

        def check_owner(doc, label):
            if doc.get("request_no") and doc["request_no"] != num:
                raise FetchError(f"{label} belongs to another request ({doc['request_no']})")

        if cat == LETTER:
            for lid in d["letters"]:
                letter = client.letter(lid)
                check_owner(letter, "letter")
                add("Admin letter", lid, letter["date"], None, letter["text"])
            if rec["documents"]:
                last = rec["documents"][-1]                 # highest id = newest letter
                rec["response_text"], rec["decision_date"] = last["text"], last["date"]
            if not rec["response_text"]:
                rec["notes"].append("no response text found")
            if not rec["decision_date"]:
                rec["notes"].append("no letter date found")

        elif cat in (APPROVED, REC_INIT, REC_FINAL):
            latest = None
            for rid in d["recommendations"]:
                r = client.recommendation(num, rid)
                check_owner(r, "recommendation")
                add(r["title"] or "Recommendation", rid, r["date"], r["value"], r["text"])
                latest = r
            if latest:
                rec["value"] = latest["value"]
                rec["decision_date"] = latest["date"].isoformat() if latest["date"] else ""
                rec["approval_text"] = latest["text"]
                rec["previous_decree"] = latest["previous_decree"]
            if d["decrees"]:
                rec["decree_no"] = d["decrees"][-1]
                if len(d["decrees"]) > 1:
                    rec["notes"].append("several decrees: " + ", ".join(d["decrees"]))
                doc = client.decree_document(rec["decree_no"])
                add("Decree", rec["decree_no"], doc["date"], doc["value"], doc["text"])
                rec["decree_issue_date"] = doc["date"].isoformat() if doc["date"] else ""
                rec["approval_text"] = rec["approval_text"] or doc["text"]
                if rec["value"] is None:
                    rec["value"] = doc["value"]
                if not rec["decision_date"]:
                    rec["decision_date"] = rec["decree_issue_date"]
                    rec["notes"].append("decision date taken from the printed decree")
            elif cat == APPROVED:
                rec["notes"].append("final decree status but no decree number on the page")
            if rec["value"] is None:
                rec["notes"].append("no value found in the approval text")
            if not rec["decision_date"]:
                rec["notes"].append("no decision date found")

        if any(n.startswith(("no ", "final decree status")) for n in rec["notes"]):
            save_diagnostic(num, page)
    except FetchError as exc:
        rec["error"] = str(exc)
    except Exception as exc:                                    # one odd page must not stop the run
        log.exception("request %s", num)
        rec["error"] = f"{type(exc).__name__}: {exc}"
    return rec
