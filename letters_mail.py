"""Weekly admin-letters mail: preview to yourself, send to recipients after you reply APPROVED.
   python letters_mail.py test | preview | run"""
import datetime as dt, email, imaplib, os, re, secrets, smtplib, subprocess, sys
from email.message import EmailMessage
from email.utils import parseaddr
from zoneinfo import ZoneInfo

E = os.environ.get
ME, PASSWORD, HOST = E("MAIL_USER", ""), E("MAIL_PASSWORD", ""), E("MAIL_HOST", "")
TAG = "Letters preview"
BODY = """Dear Dr. Marina,

Please find attached the periodic Excel report detailing the recently received decree requests that were declined through administrative letters, predominantly citing the following recurring responses or similar interpretations:

1. Renewal at the End of the Period (التجديد في نهاية المدة).
2. Previous Decision Inclusive (القرار السابق شامل).

The report covers requests related to chemotherapy treatments (Taxanes and Anthracyclines), as well as supportive and hormonal treatment decrees.
Submitted for periodic reporting, review, and consideration of any necessary escalation.

Best regards,
Dr. Mahmoud Abdelkader
"""

def send(to, subject, text, data, name, cc=""):
    m = EmailMessage(); m["From"], m["To"], m["Subject"] = ME, to, subject
    if cc: m["Cc"] = cc
    m.set_content(text)
    m.add_attachment(data, maintype="application", subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=name)
    with smtplib.SMTP_SSL(HOST, int(E("SMTP_PORT") or 465)) as s:
        s.login(ME, PASSWORD); s.send_message(m)

def inbox():
    box = imaplib.IMAP4_SSL(HOST, int(E("IMAP_PORT") or 993)); box.login(ME, PASSWORD); box.select("INBOX")
    return box

def messages(box):
    since = (dt.date.today() - dt.timedelta(days=6)).strftime("%d-%b-%Y")
    for num in box.search(None, "SINCE", since, "SUBJECT", f'"{TAG}"')[1][0].split():
        _, got = box.fetch(num, "(FLAGS BODY.PEEK[])")
        msg = email.message_from_bytes(got[0][1], policy=email.policy.default)
        if parseaddr(str(msg["From"]))[1].lower() == ME.lower():
            yield num, b"\\Flagged" in got[0][0], msg

def approved(msg):
    """True only when the first written line of the reply starts with the approval word."""
    part = msg.get_body(preferencelist=("plain", "html"))
    text = part.get_content() if part else ""
    if part and part.get_content_subtype() == "html":
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>|</(p|div)>", "\n", text))
    first = next((l.strip() for l in text.replace("&nbsp;", " ").splitlines() if l.strip()), "")
    return bool(re.match(r"(approved\b|موافق)", first, re.I))

def preview(week):
    box = inbox()
    if any(str(m["Subject"]).startswith(f"{TAG} {week}") for _, _, m in messages(box)): return print("preview already sent")
    subprocess.run(["node", "letters_build.js", "report.xlsx"], check=True)
    send(ME, f"{TAG} {week} [{secrets.token_hex(4)}]",
         "Check the attached report. To send it, reply with APPROVED as the first line.\nNo reply = nothing is sent.\n\n--- Message that will be sent ---\n\n" + BODY,
         open("report.xlsx", "rb").read(), f"admin_letters_{week}.xlsx")
    print("preview sent")

def release():
    box = inbox(); found = list(messages(box))
    for num, sent, original in found:
        subject = str(original["Subject"]); token = re.search(r"\[([0-9a-f]{8})\]", subject)
        if sent or not token or not subject.startswith(TAG): continue
        if not any(token[0] in str(m["Subject"]) and not str(m["Subject"]).startswith(TAG) and approved(m) for _, _, m in found): continue
        file = next(original.iter_attachments())
        box.store(num, "+FLAGS", "\\Flagged")            # marked first, so it can never be sent twice
        try: send(E("MAIL_TO"), "Periodic report: decree requests declined by administrative letters", BODY, file.get_content(), file.get_filename(), E("MAIL_CC", ""))
        except Exception:
            box.store(num, "-FLAGS", "\\Flagged"); raise
        print("report sent to recipients")

def main(mode):
    if mode == "test":
        inbox(); smtplib.SMTP_SSL(HOST, int(E("SMTP_PORT") or 465)).login(ME, PASSWORD); return print("mail login OK")
    now = dt.datetime.now(ZoneInfo("Africa/Cairo")); week = "%d-W%02d" % now.isocalendar()[:2]
    if mode == "preview" or (now.weekday() == 6 and now.hour >= 9): preview(week)
    release()

if __name__ == "__main__":
    import email.policy
    main(sys.argv[1] if len(sys.argv) > 1 else "run")
