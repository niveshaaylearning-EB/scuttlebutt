"""Email from the portal: sign-in codes, access requests to the admins, approvals.

Zoho first (ZOHO_MAIL_HOST / ZOHO_MAIL_KEY / ZOHO_MAIL_FROM: the send-mail API, "Authorization: Zoho-enczapikey …").
Without Zoho: an Outlook / Microsoft 365 mailbox over SMTP (SMTP_HOST / SMTP_USER / SMTP_PASSWORD), or Microsoft Graph
through the Azure app with the Mail.Send application permission, sending as MAIL_FROM. Keys only ever come from the
environment (.env locally, the host's settings on the server).
"""
import html
import smtplib
import ssl
from email.message import EmailMessage

import httpx

from . import config


def how() -> str | None:
    if config.ZOHO_MAIL_HOST and config.ZOHO_MAIL_KEY and config.ZOHO_MAIL_FROM:
        return "zoho"
    if config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASSWORD:
        return "smtp"
    if config.MS_CLIENT_ID and config.MS_CLIENT_SECRET and config.MAIL_FROM \
            and config.MS_TENANT_ID not in ("organizations", "common"):
        return "graph"
    return None


def enabled() -> bool:
    return how() is not None


def _zoho(to: str, subject: str, text: str):
    key = config.ZOHO_MAIL_KEY
    if not key.lower().startswith("zoho-enczapikey"):
        key = f"Zoho-enczapikey {key}"
    body = "<div style=\"font-family:Arial,sans-serif;font-size:15px;line-height:1.5\">" + \
           "<br>".join(html.escape(line) for line in text.split("\n")) + "</div>"
    r = httpx.post(f"https://{config.ZOHO_MAIL_HOST}/v1.1/email", timeout=30,
                   headers={"Authorization": key, "Accept": "application/json", "Content-Type": "application/json"},
                   json={"from": {"address": config.ZOHO_MAIL_FROM, "name": config.ZOHO_MAIL_FROM_NAME},
                         "to": [{"email_address": {"address": to}}], "subject": subject,
                         "htmlbody": body, "textbody": text})
    if r.status_code >= 300:
        raise RuntimeError(f"Zoho {r.status_code}: {r.text[:300]}")


def send(to: str, subject: str, text: str):
    """Plain-text email (shown as simple HTML by Zoho). Raises if it couldn't be sent."""
    way = how()
    if way == "zoho":
        _zoho(to, subject, text)
    elif way == "smtp":
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = config.MAIL_FROM, to, subject
        msg.set_content(text)
        tls = ssl.create_default_context()
        if config.SMTP_PORT == 465:
            with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=30, context=tls) as s:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(msg)
        else:
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as s:
                s.starttls(context=tls)
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(msg)
    elif way == "graph":
        tok = httpx.post(f"https://login.microsoftonline.com/{config.MS_TENANT_ID}/oauth2/v2.0/token", timeout=30,
                         data={"grant_type": "client_credentials", "client_id": config.MS_CLIENT_ID,
                               "client_secret": config.MS_CLIENT_SECRET, "scope": "https://graph.microsoft.com/.default"})
        tok.raise_for_status()
        r = httpx.post(f"https://graph.microsoft.com/v1.0/users/{config.MAIL_FROM}/sendMail", timeout=30,
                       headers={"Authorization": f"Bearer {tok.json()['access_token']}"},
                       json={"message": {"subject": subject, "body": {"contentType": "Text", "content": text},
                                         "toRecipients": [{"emailAddress": {"address": to}}]},
                             "saveToSentItems": False})
        r.raise_for_status()
    else:
        raise RuntimeError("Email isn't set up on the portal (ZOHO_MAIL_* in the environment)")
