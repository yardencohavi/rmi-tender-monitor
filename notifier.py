"""Hebrew email notifications sent through Gmail SMTP."""
import html
import logging
import os
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage

from rmi_api import TENDER_PAGE_URL

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT = 30
SEND_ATTEMPTS = 3

EVENT_TITLES = {"new_tender": "מכרז חדש", "results": "פורסמו תוצאות"}

log = logging.getLogger(__name__)


class EmailError(Exception):
    pass


def load_config():
    sender = os.environ.get("EMAIL_SENDER", "").strip()
    password = os.environ.get("EMAIL_PASSWORD", "").strip()
    if not (sender and password):
        raise EmailError("EMAIL_SENDER and EMAIL_PASSWORD must both be set")
    return sender, password


def recipients_from_env(env_name):
    """Parse a comma-separated list of addresses from an environment variable."""
    return [r.strip() for r in os.environ.get(env_name, "").split(",") if r.strip()]


def _format_date(value, with_time=False):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed.strftime("%d/%m/%Y %H:%M" if with_time else "%d/%m/%Y")


def _format_amount(amount):
    return f"{amount:,.0f} ₪" if isinstance(amount, (int, float)) else None


def event_fields(event, cities, designations):
    """Return the (label, value) rows shown for one event, skipping missing values."""
    t = event["tender"]
    city = cities.get(t.get("KodYeshuv"))
    neighborhood = (t.get("Shchuna") or "").strip()
    rows = [
        ("סוג האירוע", EVENT_TITLES.get(event["type"], event["type"])),
        ("מספר מכרז", t.get("MichrazName")),
        ("יישוב", city),
        ("שכונה", neighborhood if neighborhood != city else None),
        ("ייעוד", designations.get(t.get("KodYeudMichraz"))),
        ("יחידות דיור", t.get("YechidotDiur") or None),
        ("תאריך פרסום", _format_date(t.get("PirsumDate"))),
        ("מועד אחרון להגשת הצעות", _format_date(t.get("SgiraDate"), with_time=True)),
        ("זמן זיהוי", _format_date(event["detected_at"], with_time=True)),
    ]
    return [(label, value) for label, value in rows if value not in (None, "")]


def _winner_line(w):
    parts = [f"מתחם {w['lot']}" if w.get("lot") else None, w.get("winner") or None, _format_amount(w.get("amount"))]
    return " – ".join(p for p in parts if p)


def build_subject(events):
    counts = {}
    for e in events:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    parts = []
    if counts.get("new_tender"):
        parts.append(f"{counts['new_tender']} מכרזים חדשים" if counts["new_tender"] > 1 else "מכרז חדש")
    if counts.get("results"):
        parts.append(f"תוצאות ל-{counts['results']} מכרזים" if counts["results"] > 1 else "פורסמו תוצאות")
    return "רמ\"י: " + ", ".join(parts)


def build_bodies(events, cities, designations):
    text_blocks, html_blocks = [], []
    for event in events:
        rows = event_fields(event, cities, designations)
        winners = [_winner_line(w) for w in event.get("winners") or []]
        link = TENDER_PAGE_URL.format(event["tender"]["MichrazID"])

        text = [f"{label}: {value}" for label, value in rows]
        if winners:
            text.append("זוכים:")
            text.extend(f"  • {w}" for w in winners)
        text.append(f"קישור: {link}")
        text_blocks.append("\n".join(text))

        cells = "".join(f"<tr><td style='padding:2px 8px;font-weight:bold'>{html.escape(label)}</td>"
                        f"<td style='padding:2px 8px'>{html.escape(str(value))}</td></tr>" for label, value in rows)
        winners_html = ""
        if winners:
            items = "".join(f"<li>{html.escape(w)}</li>" for w in winners)
            winners_html = f"<p style='margin:8px 0 0'><b>זוכים:</b></p><ul style='margin:4px 0'>{items}</ul>"
        html_blocks.append(
            f"<div style='border:1px solid #ddd;border-radius:6px;padding:10px;margin-bottom:12px'>"
            f"<table>{cells}</table>{winners_html}"
            f"<p style='margin:8px 0 0'><a href='{html.escape(link)}'>לעמוד המכרז באתר רמ\"י</a></p></div>")

    text_body = "\n\n----------\n\n".join(text_blocks)
    html_body = (f"<html><body dir='rtl' style='font-family:Arial,sans-serif;text-align:right'>"
                 f"{''.join(html_blocks)}</body></html>")
    return text_body, html_body


def send_email(subject, text_body, html_body, recipients):
    if not recipients:
        raise EmailError("No recipients configured")
    sender, password = load_config()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as smtp:
                smtp.login(sender, password)
                smtp.send_message(msg)
            log.info("Sent email '%s' to %d recipient(s)", subject, len(recipients))
            return
        except smtplib.SMTPAuthenticationError as e:
            raise EmailError(f"Gmail rejected the login (check the App Password): {e}") from e
        except (smtplib.SMTPException, OSError) as e:
            if attempt == SEND_ATTEMPTS:
                raise EmailError(f"Sending failed after {attempt} attempts: {e}") from e
            delay = 5 * 2 ** (attempt - 1)
            log.warning("Sending failed (attempt %d/%d): %s. Retrying in %ds", attempt, SEND_ATTEMPTS, e, delay)
            time.sleep(delay)


def send_events(events, cities, designations, recipients):
    text_body, html_body = build_bodies(events, cities, designations)
    send_email(build_subject(events), text_body, html_body, recipients)


def send_failure_alert(failures, last_error, last_success_at):
    lines = [
        f"בדיקת מכרזי רמ\"י נכשלה {failures} פעמים ברציפות.",
        f"שגיאה אחרונה: {last_error}",
        f"בדיקה מוצלחת אחרונה: {_format_date(last_success_at, with_time=True) or 'אין'}",
        "יש לבדוק את הלוגים ב-GitHub Actions.",
    ]
    to = recipients_from_env("EMAIL_ALERT_RECIPIENT")
    if not to:
        raise EmailError("EMAIL_ALERT_RECIPIENT is not set")
    send_email("רמ\"י: שגיאה בבדיקת המכרזים", "\n".join(lines), None, to)
