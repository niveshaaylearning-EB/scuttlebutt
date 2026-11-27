"""Live WhatsApp feed through the Evolution API gateway (EVOLUTION_* in .env).

Read-only: it reads the PE team's events group and adds new events in India to Events.
It never sends, reacts to or marks messages as read.
"""
import logging
import threading
import time
from datetime import datetime

import httpx

from . import config
from .db import session_scope
from .events_fetch import get_setting, set_setting
from .pe_events import import_parsed, parse_chat

log = logging.getLogger("sbportal.whatsapp")

PAGE_SIZE = 100
_lock = threading.Lock()
progress = {"running": False}


def configured() -> bool:
    return bool(config.EVOLUTION_API_URL and config.EVOLUTION_API_KEY and config.EVOLUTION_INSTANCE)


def _client() -> httpx.Client:
    return httpx.Client(base_url=config.EVOLUTION_API_URL, headers={"apikey": config.EVOLUTION_API_KEY}, timeout=60)


def connection() -> dict:
    """{'ok': bool, 'state': str, 'number': str|None, 'name': str|None, 'error': str|None}"""
    if not configured():
        return {"ok": False, "state": "not set up", "error": "EVOLUTION_API_URL / KEY / INSTANCE missing in .env"}
    try:
        with _client() as c:
            st = c.get(f"/instance/connectionState/{config.EVOLUTION_INSTANCE}").json()
            state = (st.get("instance") or {}).get("state", "unknown")
            info = c.get("/instance/fetchInstances", params={"instanceName": config.EVOLUTION_INSTANCE}).json()
            inst = info[0] if isinstance(info, list) and info else {}
        return {"ok": state == "open", "state": state, "number": inst.get("number"),
                "name": inst.get("profileName"), "error": None}
    except Exception as e:
        return {"ok": False, "state": "unreachable", "error": str(e)[:200]}


def _group_jid(c: httpx.Client) -> tuple[str, str]:
    target = config.WHATSAPP_EVENTS_GROUP
    if target.endswith("@g.us"):
        return target, target
    r = c.get(f"/group/fetchAllGroups/{config.EVOLUTION_INSTANCE}", params={"getParticipants": "false"})
    r.raise_for_status()
    hits = [g for g in r.json() if (g.get("subject") or "").strip().lower() == target.lower()]
    if not hits:
        raise RuntimeError(f"The WhatsApp number isn't in a group called '{target}'.")
    if len(hits) > 1:
        raise RuntimeError(f"Several groups are called '{target}'. Put the group id in WHATSAPP_EVENTS_GROUP.")
    return hits[0]["id"], hits[0].get("subject") or target


def _text(rec: dict) -> str:
    m = rec.get("message") or {}
    return (m.get("conversation") or (m.get("extendedTextMessage") or {}).get("text")
            or (m.get("imageMessage") or {}).get("caption") or (m.get("documentMessage") or {}).get("caption") or "")


def _messages_since(c: httpx.Client, jid: str, since_ts: int) -> list[tuple[int, str]]:
    """Messages newer than since_ts, oldest first. The API returns newest first, so stop at the first old one."""
    out, page = [], 1
    while True:
        r = c.post(f"/chat/findMessages/{config.EVOLUTION_INSTANCE}",
                   json={"where": {"key": {"remoteJid": jid}}, "page": page, "offset": PAGE_SIZE})
        r.raise_for_status()
        block = r.json().get("messages") or {}
        recs = block.get("records") or []
        reached_old = False
        for rec in recs:
            ts = int(rec.get("messageTimestamp") or 0)
            if ts <= since_ts:
                reached_old = True
                break
            out.append((ts, _text(rec)))
        if reached_old or not recs or page >= int(block.get("pages") or 1):
            break
        page += 1
    out.sort(key=lambda x: x[0])
    return out


def sync_events(full: bool = False) -> dict:
    """Pull new messages from the events group into Events. full=True re-reads the whole group history."""
    if not configured():
        return {"error": "WhatsApp isn't set up"}
    if not _lock.acquire(blocking=False):
        return {"error": "A WhatsApp sync is already running"}
    progress["running"] = True
    try:
        with session_scope() as db:
            since = 0 if full else int(get_setting(db, "whatsapp_events_last_ts") or 0)
        with _client() as c:
            jid, group = _group_jid(c)
            msgs = _messages_since(c, jid, since)
        parsed = []
        for _, text in msgs:
            parsed.extend(parse_chat(text))
        with session_scope() as db:
            stats = import_parsed(db, parsed, source="PE team WhatsApp")
            if msgs:
                set_setting(db, "whatsapp_events_last_ts", str(msgs[-1][0]))
            summary = (f"{len(msgs)} new messages in '{group}': {stats['new']} new events, {stats['updated']} updated, "
                       f"{stats['hidden']} hidden by keyword, {stats['outside India']} outside India and "
                       f"{stats['past']} already-over skipped")
            set_setting(db, "whatsapp_last_sync", datetime.now().isoformat(timespec="seconds"))
            set_setting(db, "whatsapp_last_summary", summary)
        log.info("WhatsApp sync: %s", summary)
        if stats["new"]:
            from . import events_enrich
            events_enrich.start()  # websites / sectors for the new ones
        return {**stats, "messages": len(msgs), "summary": summary}
    except Exception as e:
        log.warning("WhatsApp sync failed: %s", e)
        with session_scope() as db:
            set_setting(db, "whatsapp_last_sync", datetime.now().isoformat(timespec="seconds"))
            set_setting(db, "whatsapp_last_summary", f"Error: {str(e)[:200]}")
        return {"error": str(e)}
    finally:
        progress["running"] = False
        _lock.release()


def start_sync_thread(full: bool = False):
    threading.Thread(target=sync_events, args=(full,), name="whatsapp-sync", daemon=True).start()


def _loop():
    time.sleep(30)
    while True:
        try:
            sync_events()
        except Exception:
            log.exception("WhatsApp sync loop")
        time.sleep(max(5, config.WHATSAPP_SYNC_MINUTES) * 60)


def start_background_sync():
    if configured():
        threading.Thread(target=_loop, name="whatsapp-loop", daemon=True).start()
