"""First-run setup: the first admin (from .env), event sources, one-time imports and fixes."""
import logging

from sqlalchemy import func, or_, select

from . import config
from .db import init_db, session_scope
from .events_fetch import ensure_default_sources, get_setting, set_setting
from .importers import import_comprehensive, import_events_file, import_live_docs, summarize
from .models import ON_TEAM, User

log = logging.getLogger("sbportal.seed")

WORKBOOKS = {  # the team's old sheets, imported once if they're in the project folder (never in the repository)
    "comprehensive": "Comprehensive Scuttlebutt Sheet (1).xlsx",
    "live_docs": "Live Docs (1).xlsx",
    "events_nov": "Events November (1).xlsx",
}


def ensure_admin(db) -> str | None:
    """The first admin comes from .env (SB_ADMIN_EMAIL / SB_ADMIN_WHATSAPP / SB_ADMIN_NAME), never from the code:
    created if nobody has that email or number yet, otherwise kept an admin who can sign in (blanks filled).
    Everyone else is added by an admin, or asks for access and is approved."""
    email, phone = config.ADMIN_EMAIL, config.ADMIN_WHATSAPP
    if not email and not phone:
        return None
    u = db.scalar(select(User).where(or_(func.lower(User.email) == email if email else False,
                                         User.whatsapp == phone if phone else False)))
    if u is None:
        from .otp import new_account
        u = new_account(db, email=email or None, phone=phone or None, name=config.ADMIN_NAME)
        u.team = True
    u.email, u.whatsapp = u.email or email or None, u.whatsapp or phone or None
    u.is_admin = u.can_login = True
    return u.full_name


def import_workbooks(force: bool = False) -> list[str]:
    """Import the team's existing workbooks found in the project folder (once)."""
    messages = []
    for key, filename in WORKBOOKS.items():
        path = config.BASE_DIR / filename
        flag = f"imported_{key}"
        with session_scope() as db:
            if get_setting(db, flag) and not force:
                continue
        if not path.exists():
            continue
        try:
            with session_scope() as db:
                if key == "live_docs":
                    stats = import_live_docs(db, str(path))
                elif key == "comprehensive":
                    stats = import_comprehensive(db, str(path))
                else:
                    stats = import_events_file(db, str(path), default_status="To review",
                                               source="Excel: Events November")
                set_setting(db, flag, summarize(stats))
            msg = f"Imported {filename}: {summarize(stats)}"
        except Exception as e:  # keep the app usable even if a sheet changes shape
            log.exception("import failed for %s", filename)
            msg = f"Import of {filename} failed: {e}"
        log.info(msg)
        messages.append(msg)
    return messages


def cleanup_name_only(db) -> str:
    """Remove records that are only a name: no phone, no address/location (and no email for contacts)."""
    from sqlalchemy import func, or_

    from .models import Company, Contact, Location

    def empty(col):
        return or_(col.is_(None), func.trim(col) == "")

    n_loc = 0
    for l in db.scalars(select(Location).where(empty(Location.phone), empty(Location.address))):
        db.delete(l)
        n_loc += 1
    db.flush()
    n_con = 0
    for c in db.scalars(select(Contact).where(empty(Contact.phone), empty(Contact.email), empty(Contact.address))):
        db.delete(c)
        n_con += 1
    n_co = 0
    has_loc = select(Location.company_id).distinct()
    for c in db.scalars(select(Company).where(Company.id.not_in(has_loc), empty(Company.phone),
                                              empty(Company.hq_address), empty(Company.email))):
        db.delete(c)
        n_co += 1
    return f"Removed name-only records: {n_co} companies, {n_loc} locations, {n_con} contacts"


def _automap_backfill(db):
    from .automap import backfill_ideas
    return backfill_ideas(db)


def _events_websites_sectors(db):
    from .events_enrich import tidy_existing
    r = tidy_existing(db)
    return f"Events: {r['moved']} listing links kept as fallback links, sectors guessed for {r['guessed']}"


def _feed_reread(db):
    """Brands now read from their full dealer list (e.g. Ultraviolette: 57 instead of 13): re-read at once."""
    from .models import Company
    from .store_pages import BRAND_FEEDS
    names = []
    for c in db.scalars(select(Company).where(Company.store_url.is_not(None))):
        host = c.store_url.split("://")[-1].split("/")[0].lower().removeprefix("www.")
        if host in BRAND_FEEDS:
            c.last_store_refresh_at = None  # due now; the bigger list is taken as the starting point
            names.append(c.name)
    return f"Re-reading full dealer lists for: {', '.join(names) or 'none'}"


def _retitle_tasks(db):
    """Open WhatsApp tasks saved with the message copied as-is get the new wording (no message is sent again)."""
    import re as _re
    from datetime import time as dtime

    from .models import Project, Task, now
    from .tasks_parse import parse_due, parse_task
    team = {u.full_name.split()[0].lower(): u.id for u in db.scalars(select(User).where(ON_TEAM))}
    ideas = db.scalars(select(Project).where(Project.section == "ideas")).all()
    fixed = []
    for t in db.scalars(select(Task).where(Task.status == "Open", Task.raw_text.is_not(None))):
        if t.title.strip() != t.raw_text.strip():
            continue
        by = db.get(User, t.assigned_by_id)
        p = parse_task(t.raw_text, team, t.assigned_by_id, [], t.created_at, dtime(18, 30),
                       sender_name=by.full_name if by else None)
        if not p:
            continue
        title = p.title
        for pr in ideas:
            if len(pr.title) >= 4:
                title = _re.sub(rf"(?<![A-Za-z0-9]){_re.escape(pr.title)}(?![A-Za-z0-9])", pr.title, title, flags=_re.I)
        t.title = title[:500]
        if t.due_at is None:
            t.due_at, _ = parse_due(t.raw_text, t.created_at, dtime(18, 30))
            t.reminded_at = now()  # its moment has passed; the morning follow-ups list carries it
        fixed.append(t.title)
    return f"Re-worded {len(fixed)} WhatsApp task(s): {'; '.join(fixed)[:200]}"


def _reparse_tasks(db):
    """Open WhatsApp tasks re-read with the newer rules: personal to-dos become private, asked-for reminder times
    ("11 and 4pm every day till done") are set, and instructions to NiaTech drop out of the wording."""
    import re as _re
    from datetime import time as dtime

    from .models import Project, Task, now
    from .tasks_parse import parse_task
    team = {u.full_name.split()[0].lower(): u.id for u in db.scalars(select(User).where(ON_TEAM))}
    ideas = [p for p in db.scalars(select(Project).where(Project.section == "ideas")) if len(p.title) >= 4]
    done = []
    for t in db.scalars(select(Task).where(Task.status == "Open", Task.raw_text.is_not(None))):
        by = db.get(User, t.assigned_by_id)
        p = parse_task(t.raw_text, team, t.assigned_by_id, [], t.created_at, dtime(18, 30),
                       sender_name=by.full_name if by else None)
        if not p:
            continue
        title = p.title
        for pr in ideas:
            title = _re.sub(rf"(?<![A-Za-z0-9]){_re.escape(pr.title)}(?![A-Za-z0-9])", pr.title, title, flags=_re.I)
        t.title, t.private = title[:500], p.private
        if p.remind_times:
            t.remind_times = ",".join(x.strftime("%H:%M") for x in p.remind_times)
            t.remind_from, t.repeat_daily, t.due_at = p.remind_from, p.repeat_daily, p.due_at
            t.reminded_at = now()  # no more single "before the deadline" reminder
        done.append(f"{t.title}{' (private)' if t.private else ''}{' @ ' + t.remind_times if t.remind_times else ''}")
    return f"Re-read {len(done)} open WhatsApp task(s): {'; '.join(done)[:250]}"


def _split_todo_lists(db):
    """A to-do list sent before lists were understood was saved as one task: split it into its items and send the
    person one corrected list in their own chat."""
    from datetime import time as dtime

    from . import notify
    from .models import Task, now
    from .tasks_parse import parse_task, split_todo_list
    from .wa_updates import _save, _when_txt, dm
    team = {u.full_name.split()[0].lower(): u.id for u in db.scalars(select(User).where(ON_TEAM))}
    fixed = []
    for t in db.scalars(select(Task).where(Task.status == "Open", Task.raw_text.is_not(None))).all():
        items = split_todo_list(t.raw_text)
        if not items or t.title.strip().lower() in {i.strip().lower() for i in items}:
            continue
        sender = db.get(User, t.assigned_by_id)
        new = [_save(db, parse_task(it, team, sender.id, [], t.created_at, dtime(18, 30), sender_name=sender.full_name,
                                    force_private=True), it, t.raw_text, sender, t.source_msg_id, False)
               for it in items]
        t.status, t.done_at, t.done_by_id = "Cancelled", now(), sender.id
        lines = [f"• {notify.clean(x.title)}" + (f" _({_when_txt(x)})_" if x.remind_times or x.due_at else "") for x in new]
        notify.queue(f"task:{t.id}:relist", "Sorry, I read your to-do list as one task. Fixed, your list now has "
                     f"{len(new)}:\n" + "\n".join(lines) + "\nReply *done* and a word from the task (e.g. _done expos_) "
                     "to tick one off.", "task-ack", to_jid=dm(sender), task_id=new[0].id, db=db)
        fixed.append(f"{len(new)} items from '{t.raw_text[:40]}'")
    return f"Split to-do lists: {'; '.join(fixed) or 'none'}"


def _uploads_into_db(db):
    """Files uploaded before documents lived in the database: copy them in (the disk copy stays as it is)."""
    from . import doc_copies
    from .models import Document
    moved = []
    for d in db.scalars(select(Document).where(Document.stored_name.is_not(None), Document.copy_at.is_(None))):
        path = config.UPLOAD_DIR / d.stored_name
        if path.is_file():
            doc_copies.store(db, d, path.read_bytes(), d.filename, d.content_type)
            d.modified_at = d.uploaded_at
            moved.append(d.title)
    return f"Uploaded files now in the database: {len(moved)} ({'; '.join(moved)[:200]})"


def _no_google_links(db):
    """Headlines saved with news.google.com links lose the link (the next news check puts the publisher's own link
    back where it finds the same story); events lose expired Google search-redirect links."""
    from sqlalchemy import update

    from .models import Event, NewsItem
    n = db.execute(update(NewsItem).where(NewsItem.url.like("%news.google.%")).values(url="")).rowcount
    e = db.execute(update(Event).where(Event.source_url.like("%vertexaisearch.cloud.google.%"))
                   .values(source_url=None, website_checked_at=None)).rowcount
    if config.AUTO_FETCH_EVENTS:
        from . import news
        news.start_fetch(days=3)
    return f"Google links removed: {n} headlines, {e} events (re-checked for their own website)"


def private_steps() -> list:
    """The team's own data (ideas, companies we track, news names, team numbers) loads from sbportal/migrations.py,
    which is kept out of the public repository. Without that file these steps are skipped."""
    try:
        from . import migrations
    except ImportError:
        return []
    return migrations.STEPS


def run_once(key: str, fn) -> str | None:
    with session_scope() as db:
        if get_setting(db, key):
            return None
        msg = fn(db)
        set_setting(db, key, msg)
    log.info(msg)
    return msg


def setup() -> list[str]:
    init_db()
    with session_scope() as db:
        admin = ensure_admin(db)
        ensure_default_sources(db)
    if not admin:
        log.warning("No SB_ADMIN_EMAIL / SB_ADMIN_WHATSAPP in .env: set them so the first admin can sign in")
    msgs = import_workbooks()
    from .pe_events import import_pe_zip_if_present
    for key, fn in ([("cleanup_name_only_v1", cleanup_name_only), ("pe_events_v1", import_pe_zip_if_present)]
                    + private_steps()
                    + [("automap_backfill_v1", _automap_backfill), ("events_v3", _events_websites_sectors),
                       ("feed_reread_v1", _feed_reread), ("task_titles_v1", _retitle_tasks),
                       ("tasks_reparse_v2", _reparse_tasks), ("todo_split_v1", _split_todo_lists),
                       ("doc_files_v1", _uploads_into_db), ("no_google_links_v1", _no_google_links)]):
        m = run_once(key, fn)
        if m:
            msgs.append(m)
    return msgs
