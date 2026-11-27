"""Outlook (Microsoft 365) calendar sync through Microsoft Graph.

Needs an Azure app registration (see README): MS_CLIENT_ID / MS_CLIENT_SECRET / MS_TENANT_ID in .env,
redirect URI = MS_REDIRECT_URI, delegated permissions Calendars.ReadWrite + User.Read.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone

import httpx
import msal

from . import config
from .models import Event, User

log = logging.getLogger("sbportal.outlook")

SCOPES = ["Calendars.ReadWrite", "User.Read", "Files.Read.All"]  # Files: OneDrive / SharePoint documents
GRAPH = "https://graph.microsoft.com/v1.0"
IST = "India Standard Time"


def enabled() -> bool:
    return bool(config.MS_CLIENT_ID and config.MS_CLIENT_SECRET)


def _app(cache=None):
    return msal.ConfidentialClientApplication(
        config.MS_CLIENT_ID,
        authority=f"https://login.microsoftonline.com/{config.MS_TENANT_ID}",
        client_credential=config.MS_CLIENT_SECRET,
        token_cache=cache,
    )


def start_flow() -> dict:
    return _app().initiate_auth_code_flow(SCOPES, redirect_uri=config.MS_REDIRECT_URI)


def finish_flow(user: User, flow: dict, params: dict) -> str | None:
    """Returns an error message, or None on success."""
    cache = msal.SerializableTokenCache()
    result = _app(cache).acquire_token_by_auth_code_flow(flow, params)
    if "access_token" not in result:
        return result.get("error_description") or result.get("error") or "Unknown sign-in error"
    user.ms_token_cache = cache.serialize()
    user.ms_account = (result.get("id_token_claims") or {}).get("preferred_username")
    return None


def finish_login(flow: dict, params: dict) -> tuple[dict, str]:
    """Microsoft sign-in: returns (id token claims, token cache to store on the user). Raises on failure."""
    cache = msal.SerializableTokenCache()
    result = _app(cache).acquire_token_by_auth_code_flow(flow, params)
    if "access_token" not in result:
        raise RuntimeError(result.get("error_description") or result.get("error") or "Unknown sign-in error")
    return result.get("id_token_claims") or {}, cache.serialize()


def _token(user: User) -> str | None:
    if not enabled() or not user.ms_token_cache:
        return None
    cache = msal.SerializableTokenCache()
    cache.deserialize(user.ms_token_cache)
    app = _app(cache)
    accounts = app.get_accounts()
    if not accounts:
        return None
    result = app.acquire_token_silent(SCOPES, account=accounts[0])
    if cache.has_state_changed:
        user.ms_token_cache = cache.serialize()
    return (result or {}).get("access_token")


def connected(user: User) -> bool:
    return bool(enabled() and user.ms_token_cache)


def _event_body(ev: Event) -> dict:
    start = ev.start_date or date.today()
    end = (ev.end_date or start) + timedelta(days=1)  # all-day events end at next midnight
    lines = [f"<b>{ev.name}</b>"]
    for label, val in (("Industry", ev.industry), ("Venue", ev.venue), ("City", ev.city),
                       ("Website", ev.url), ("Exhibitor list", ev.exhibitor_url), ("Notes", ev.notes)):
        if val:
            lines.append(f"{label}: {val}")
    lines.append("<i>Added from the Scuttlebutt portal</i>")
    return {
        "subject": f"[SB] {ev.name}",
        "body": {"contentType": "HTML", "content": "<br>".join(lines)},
        "start": {"dateTime": f"{start.isoformat()}T00:00:00", "timeZone": IST},
        "end": {"dateTime": f"{end.isoformat()}T00:00:00", "timeZone": IST},
        "isAllDay": True,
        "showAs": "tentative",
        "location": {"displayName": ", ".join(x for x in (ev.venue, ev.city) if x)[:250]},
        "isReminderOn": True,
        "reminderMinutesBeforeStart": 24 * 60,
    }


def push_event(user: User, ev: Event) -> str:
    """Create or update the event in the user's Outlook calendar. Returns a status message."""
    token = _token(user)
    if not token:
        raise RuntimeError("Outlook is not connected for your account (Account page > Connect Outlook).")
    ids = ev.outlook_ids
    existing = ids.get(str(user.id))
    headers = {"Authorization": f"Bearer {token}"}
    if existing:
        r = httpx.patch(f"{GRAPH}/me/events/{existing}", json=_event_body(ev), headers=headers, timeout=30)
        if r.status_code == 404:
            existing = None
        elif r.status_code >= 300:
            raise RuntimeError(f"Outlook update failed ({r.status_code}): {r.text[:200]}")
        else:
            return "updated in Outlook"
    r = httpx.post(f"{GRAPH}/me/events", json=_event_body(ev), headers=headers, timeout=30)
    if r.status_code >= 300:
        raise RuntimeError(f"Outlook create failed ({r.status_code}): {r.text[:200]}")
    ids[str(user.id)] = r.json()["id"]
    ev.outlook_json = json.dumps(ids)
    return "added to Outlook"


def remove_event(user: User, ev: Event):
    token = _token(user)
    ids = ev.outlook_ids
    oid = ids.pop(str(user.id), None)
    if token and oid:
        httpx.delete(f"{GRAPH}/me/events/{oid}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    ev.outlook_json = json.dumps(ids)


def pull_events(user: User, days: int = 180) -> list[dict]:
    """Read the user's calendar and return expo / conference / broker-meet style entries."""
    token = _token(user)
    if not token:
        raise RuntimeError("Outlook is not connected for your account.")
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)
    url = (f"{GRAPH}/me/calendarView?startDateTime={start.isoformat()}&endDateTime={end.isoformat()}"
           f"&$top=100&$select=id,subject,start,end,location,organizer,webLink,bodyPreview,isCancelled")
    headers = {"Authorization": f"Bearer {token}", "Prefer": f'outlook.timezone="{IST}"'}
    kw = re.compile(r"(?i)\b(" + "|".join(re.escape(k) for k in config.OUTLOOK_IMPORT_KEYWORDS) + r")\b")
    out = []
    while url:
        r = httpx.get(url, headers=headers, timeout=30)
        if r.status_code >= 300:
            raise RuntimeError(f"Outlook read failed ({r.status_code}): {r.text[:200]}")
        data = r.json()
        for item in data.get("value", []):
            subj = item.get("subject") or ""
            if item.get("isCancelled") or subj.startswith("[SB]") or not kw.search(subj):
                continue
            s = datetime.fromisoformat(item["start"]["dateTime"][:19]).date()
            e = datetime.fromisoformat(item["end"]["dateTime"][:19])
            e = (e - timedelta(seconds=1)).date() if e.time() == datetime.min.time() else e.date()
            out.append({
                "outlook_id": item["id"], "name": subj, "start": s, "end": max(s, e),
                "venue": (item.get("location") or {}).get("displayName") or None,
                "organiser": ((item.get("organizer") or {}).get("emailAddress") or {}).get("name"),
                "url": item.get("webLink"), "notes": (item.get("bodyPreview") or "")[:1000],
            })
        url = data.get("@odata.nextLink")
    return out


def ics_for(ev: Event) -> str:
    """iCalendar file so anyone can add an event to Outlook without the Graph connection."""
    start = ev.start_date or date.today()
    end = (ev.end_date or start) + timedelta(days=1)

    def esc(s):
        return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

    desc = "\\n".join(esc(x) for x in (
        ev.industry and f"Industry: {ev.industry}", ev.url and f"Website: {ev.url}",
        ev.exhibitor_url and f"Exhibitor list: {ev.exhibitor_url}", ev.notes) if x)
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Niveshaay//SB Portal//EN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:sb-event-{ev.id}@niveshaay-sb-portal",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{end.strftime('%Y%m%d')}",
        f"SUMMARY:{esc('[SB] ' + ev.name)}",
        f"LOCATION:{esc(', '.join(x for x in (ev.venue, ev.city) if x))}",
        f"DESCRIPTION:{desc}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT", "END:VCALENDAR", "",
    ])
