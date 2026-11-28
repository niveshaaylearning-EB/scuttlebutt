import json
from datetime import date, datetime

from sqlalchemy import (
    Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Table, Text, event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


# automatic notes the portal writes itself - not "SB updates"
SYSTEM_NOTE_PREFIXES = ("Stage changed", "Status changed", "Started this cycle", "Round completed",
                        "Moved to the recurring", "Stopped tracking", "Carried forward")


project_analysts = Table(
    "project_analysts", Base.metadata,
    Column("project_id", ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)

project_contacts = Table(
    "project_contacts", Base.metadata,
    Column("project_id", ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
    Column("contact_id", ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True),
)

group_companies = Table(
    "group_companies", Base.metadata,
    Column("group_id", ForeignKey("company_groups.id", ondelete="CASCADE"), primary_key=True),
    Column("company_id", ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True),
)

# research-library notes and ideas about a company we track (a note can cover several: "Campus & Red Tape")
company_research = Table(
    "company_research", Base.metadata,
    Column("company_id", ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True),
    Column("project_id", ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
)

event_attendees = Table(
    "event_attendees", Base.metadata,
    Column("event_id", ForeignKey("events.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    whatsapp: Mapped[str | None] = mapped_column(String(30))  # e.g. 919876543210: tags them in group reminders
    password_hash: Mapped[str | None] = mapped_column(String(300))
    # set by the person themselves: asked for after they pick their name on "Who are you?"
    passcode_hash: Mapped[str | None] = mapped_column(String(300))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    can_login: Mapped[bool] = mapped_column(Boolean, default=True)  # False = past analyst kept for history
    # False = signs in (a Niveshaay colleague, or a number Rohit approved) but isn't on the Scuttlebutt team: not in
    # analyst lists, never tagged, can't give NiaTech tasks
    team: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    ms_token_cache: Mapped[str | None] = mapped_column(Text)
    ms_account: Mapped[str | None] = mapped_column(String(200))
    google_token_json: Mapped[str | None] = mapped_column(Text)
    google_account: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)

    @property
    def initials(self) -> str:
        parts = [p for p in self.full_name.split() if p]
        return "".join(p[0] for p in parts[:2]).upper() or "?"


ON_TEAM = User.can_login.is_(True) & User.team.is_(True)  # the Scuttlebutt team today: analyst lists, tags, tasks


class VaultFile(Base):
    """A private file only the owner can open (vault.py), kept encrypted with SB_VAULT_KEY."""
    __tablename__ = "vault_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    note: Mapped[str | None] = mapped_column(String(300))
    size: Mapped[int] = mapped_column(Integer)  # before encryption
    sha256: Mapped[str] = mapped_column(String(64))  # of the original, to tell an unchanged re-upload
    data: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class LoginCode(Base):
    """A one-time code sent by email or WhatsApp (otp.py). Only a hash of the code is kept."""
    __tablename__ = "login_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(10))  # email | whatsapp | login (both) | link
    # login | verify_email | verify_whatsapp (an access request) | change_email | change_whatsapp | link
    purpose: Mapped[str | None] = mapped_column(String(20), index=True)
    ref: Mapped[int | None] = mapped_column(Integer)  # the user (login, change) or the access request (verify)
    address: Mapped[str] = mapped_column(String(200), index=True)  # "user:12", a lower-case email or 91… number
    sent_to: Mapped[str | None] = mapped_column(String(200))  # where it went, masked ("ro•••@… and WhatsApp ending 3128")
    code_hash: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    tries: Mapped[int] = mapped_column(Integer, default=0)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)


class AccessRequest(Base):
    """Someone not on the list asking to use the portal. Their email and WhatsApp number are each proved with a code
    first (verifying); then the admins get it by email and WhatsApp and decide on Admin > Sign-ins."""
    __tablename__ = "access_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(30), index=True)
    email: Mapped[str | None] = mapped_column(String(200), index=True)
    name: Mapped[str] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(String(300))
    groups: Mapped[str | None] = mapped_column(String(500))  # unused now (was: NiaTech's WhatsApp groups they're in)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    # verifying (codes sent) | pending (both proved, with the admins) | approved | denied
    status: Mapped[str] = mapped_column(String(12), default="verifying", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    decided_by: Mapped[User | None] = relationship(foreign_keys=[decided_by_id])


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    kind: Mapped[str] = mapped_column(String(30), default="Company")  # Company | Industry group
    industry: Mapped[str | None] = mapped_column(String(150))
    ticker: Mapped[str | None] = mapped_column(String(50))
    listed: Mapped[str | None] = mapped_column(String(20))  # Listed | Private | Unknown
    website: Mapped[str | None] = mapped_column(String(300))
    hq_address: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(120))
    competitors: Mapped[str | None] = mapped_column(Text)  # comma-separated names, each mapped too
    news_keywords: Mapped[str | None] = mapped_column(Text)  # brands / products to watch in the news, comma-separated
    # names it goes by in the news; an everyday word carries what it must appear with: "Galaxy (footwear, shoes)"
    news_names: Mapped[str | None] = mapped_column(Text)
    trend_terms: Mapped[str | None] = mapped_column(Text)  # Google Trends searches to compare (default: name + peers)
    last_store_search_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_store_search_note: Mapped[str | None] = mapped_column(String(300))
    # the brand's store-locator page; re-read every 15 days to catch openings and closures
    store_url: Mapped[str | None] = mapped_column(String(800))
    last_store_refresh_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_store_refresh_note: Mapped[str | None] = mapped_column(String(300))
    # "Companies we track": every company we've worked on (ideas and the research library) or chose to watch.
    # A listed one carries its exchange listing: ticker = NSE symbol, or the BSE code when only BSE lists it.
    tracked: Mapped[bool | None] = mapped_column(Boolean, default=False)
    listed_name: Mapped[str | None] = mapped_column(String(200))  # the listed parent, when an idea is one of its brands
    exchange: Mapped[str | None] = mapped_column(String(10))  # NSE | BSE
    screener_url: Mapped[str | None] = mapped_column(String(300))
    screener_id: Mapped[int | None] = mapped_column(Integer)
    market_checked_at: Mapped[datetime | None] = mapped_column(DateTime)  # results / concalls / filings last read
    market_note: Mapped[str | None] = mapped_column(String(300))
    # its makers' names on Vahan (vehicle registrations), one per line: "GREAVES ELECTRIC MOBILITY LTD"
    vahan_makers: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    locations: Mapped[list["Location"]] = relationship(
        back_populates="company", cascade="all, delete-orphan", order_by="Location.city"
    )
    created_by: Mapped[User | None] = relationship()

    @property
    def is_listed(self) -> bool:
        return self.listed == "Listed" and bool(self.ticker)


class Location(Base):
    """A store / dealer / distributor / office belonging to a researched company."""
    __tablename__ = "locations"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(250))
    kind: Mapped[str] = mapped_column(String(40), default="Store")
    address: Mapped[str | None] = mapped_column(Text)
    area: Mapped[str | None] = mapped_column(String(150))
    city: Mapped[str | None] = mapped_column(String(100), index=True)
    state: Mapped[str | None] = mapped_column(String(60), index=True)
    pincode: Mapped[str | None] = mapped_column(String(10))
    phone: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(200))
    website: Mapped[str | None] = mapped_column(String(400))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    geocode_status: Mapped[str | None] = mapped_column(String(20))  # exact | approx | city | failed | source
    rating: Mapped[float | None] = mapped_column(Float)
    reviews_count: Mapped[int | None] = mapped_column(Integer)
    business_status: Mapped[str | None] = mapped_column(String(40))
    source: Mapped[str | None] = mapped_column(String(120))
    external_id: Mapped[str | None] = mapped_column(String(200), index=True)
    in_sample: Mapped[bool] = mapped_column(Boolean, default=False)
    contacted: Mapped[bool] = mapped_column(Boolean, default=False)
    visited: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
    # store tracking: seen on the brand's page at each refresh; gone twice in a row = closed
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    missed_count: Mapped[int | None] = mapped_column(Integer, default=0)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    company: Mapped[Company] = relationship(back_populates="locations")


class CompanyGroup(Base):
    """Peer group for store tracking, e.g. 'EV two-wheelers': Ultraviolette, Ather, Ola, Ampere, Bajaj Chetak."""
    __tablename__ = "company_groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    companies: Mapped[list[Company]] = relationship(secondary=group_companies, order_by="Company.name")


class StoreChange(Base):
    """A store that opened, closed or came back, found when the brand's store page was re-read."""
    __tablename__ = "store_changes"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(12))  # opened | closed | reopened
    name: Mapped[str | None] = mapped_column(String(250))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(60))
    source: Mapped[str | None] = mapped_column(String(120))
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)

    company: Mapped[Company] = relationship()


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    phone: Mapped[str | None] = mapped_column(String(120))
    phone_key: Mapped[str | None] = mapped_column(String(20), index=True)  # last 10 digits, for duplicate checks
    alt_phone: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(200))
    designation: Mapped[str | None] = mapped_column(String(200))  # occupation / role
    organisation: Mapped[str | None] = mapped_column(String(200))
    contact_type: Mapped[str | None] = mapped_column(String(60))
    sector: Mapped[str | None] = mapped_column(String(150))
    address: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(60))
    linkedin: Mapped[str | None] = mapped_column(String(300))
    tags: Mapped[str | None] = mapped_column(String(300))
    background: Mapped[str | None] = mapped_column(Text)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    source: Mapped[str | None] = mapped_column(String(120))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    company: Mapped[Company | None] = relationship()
    created_by: Mapped[User | None] = relationship()
    meetings: Mapped[list["Meeting"]] = relationship(
        back_populates="contact", cascade="all, delete-orphan",
        order_by=lambda: (Meeting.meeting_date.desc().nulls_last(), Meeting.id.desc()),
    )
    projects: Mapped[list["Project"]] = relationship(secondary=project_contacts, back_populates="contacts")

    @property
    def last_meeting(self):
        return self.meetings[0] if self.meetings else None

    @property
    def open_follow_up(self):
        opens = [m for m in self.meetings if m.follow_up_date and not m.follow_up_done]
        return min(opens, key=lambda m: m.follow_up_date) if opens else None


class Meeting(Base):
    """One dated entry in a contact's meeting log."""
    __tablename__ = "meetings"
    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    meeting_date: Mapped[date | None] = mapped_column(Date, index=True)
    met_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    mode: Mapped[str | None] = mapped_column(String(40))
    place: Mapped[str | None] = mapped_column(String(250))
    notes: Mapped[str | None] = mapped_column(Text)
    follow_up_date: Mapped[date | None] = mapped_column(Date, index=True)
    follow_up_done: Mapped[bool] = mapped_column(Boolean, default=False)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id", ondelete="SET NULL"))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    contact: Mapped[Contact] = relationship(back_populates="meetings")
    met_by: Mapped[User | None] = relationship(foreign_keys=[met_by_id])
    project: Mapped["Project | None"] = relationship(back_populates="meetings")
    event: Mapped["Event | None"] = relationship()


class Project(Base):
    """A piece of scuttlebutt / research work."""
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(250), index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    industry: Mapped[str | None] = mapped_column(String(150))
    research_type: Mapped[str | None] = mapped_column(String(60))
    approach: Mapped[str | None] = mapped_column(String(200))
    idea_origin: Mapped[str] = mapped_column(String(20), default="New")  # New | Recurring
    status: Mapped[str] = mapped_column(String(30), default="Idea", index=True)
    quarter: Mapped[str | None] = mapped_column(String(10), index=True)  # e.g. "Q3FY27" (quarterly ideas tracker)
    priority: Mapped[str | None] = mapped_column(String(20))
    start_date: Mapped[date | None] = mapped_column(Date)
    target_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    sample_size: Mapped[int | None] = mapped_column(Integer)
    budget: Mapped[str | None] = mapped_column(String(100))
    objective: Mapped[str | None] = mapped_column(Text)
    key_questions: Mapped[str | None] = mapped_column(Text)
    conclusion: Mapped[str | None] = mapped_column(Text)
    checklist_json: Mapped[str | None] = mapped_column(Text)
    legacy_assigned: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str | None] = mapped_column(String(120))
    # --- ideas tracker (section == "ideas"); older work lives in section "library"
    section: Mapped[str | None] = mapped_column(String(20), index=True)
    about: Mapped[str | None] = mapped_column(String(300))  # one line: what the company does
    idea_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # a row is a NEW IDEA when start_date is set (opened; end_date = closed)
    # and a RECURRING idea while recurring_since is set and recurring_until is empty
    recurring_since: Mapped[date | None] = mapped_column(Date)
    recurring_until: Mapped[date | None] = mapped_column(Date)
    frequency: Mapped[str | None] = mapped_column(String(20))  # Quarterly | Half-yearly | As needed
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))  # recurring analyst
    last_round_on: Mapped[date | None] = mapped_column(Date)
    round_working: Mapped[bool | None] = mapped_column(Boolean, default=False)
    # Google Drive / OneDrive / SharePoint folder whose files are linked automatically
    cloud_folder_url: Mapped[str | None] = mapped_column(String(800))
    cloud_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    cloud_sync_note: Mapped[str | None] = mapped_column(String(300))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    company: Mapped[Company | None] = relationship()
    idea_by: Mapped[User | None] = relationship(foreign_keys=[idea_by_id])
    owner: Mapped[User | None] = relationship(foreign_keys=[owner_id])
    analysts: Mapped[list[User]] = relationship(secondary=project_analysts, order_by="User.full_name")
    contacts: Mapped[list[Contact]] = relationship(secondary=project_contacts, back_populates="projects")
    notes: Mapped[list["ProjectNote"]] = relationship(
        back_populates="project", cascade="all, delete-orphan",
        order_by=lambda: (ProjectNote.created_at.desc(), ProjectNote.id.desc())
    )
    documents: Mapped[list["Document"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Document.uploaded_at.desc()"
    )
    meetings: Mapped[list[Meeting]] = relationship(back_populates="project")

    @property
    def checklist(self) -> dict:
        try:
            return json.loads(self.checklist_json or "{}")
        except ValueError:
            return {}

    @property
    def is_overdue(self) -> bool:
        return bool(self.target_date and self.status not in ("Concluded", "On Hold") and self.target_date < date.today())

    @property
    def days_taken(self):
        if self.start_date and self.end_date:
            return (self.end_date - self.start_date).days
        return None

    # ---- recurring helpers
    @property
    def cycle_months(self) -> int:
        return {"Quarterly": 3, "Half-yearly": 6}.get(self.frequency or "Quarterly", 3)

    @property
    def cycle_start(self) -> date:
        """Start of the current reporting cycle (Indian FY quarters / halves)."""
        t = date.today()
        fy_start = date(t.year if t.month >= 4 else t.year - 1, 4, 1)
        months = (t.year - fy_start.year) * 12 + t.month - fy_start.month
        k = months // self.cycle_months * self.cycle_months
        y, m = fy_start.year + (fy_start.month - 1 + k) // 12, (fy_start.month - 1 + k) % 12 + 1
        return date(y, m, 1)

    @property
    def round_state(self) -> str:
        """Done (this cycle) / Working / Due - for recurring ideas."""
        if self.frequency != "As needed" and self.last_round_on and self.last_round_on >= self.cycle_start:
            return "Done"
        if self.round_working:
            return "Working"
        return "Due" if self.frequency != "As needed" else "Idle"

    @property
    def last_update(self) -> dict | None:
        """Latest real SB update on this idea: a note someone wrote or a file added (system notes ignored)."""
        best = None
        for n in self.notes:
            if n.author_id is None or n.body.startswith(SYSTEM_NOTE_PREFIXES):
                continue
            if best is None or n.created_at > best["at"]:
                best = {"at": n.created_at, "who": n.author.full_name if n.author else "", "what": n.body}
        for d in self.documents:
            if d.uploaded_at and (best is None or d.uploaded_at > best["at"]):
                best = {"at": d.uploaded_at, "who": d.uploaded_by.full_name if d.uploaded_by else "",
                        "what": f"File: {d.title}"}
        return best

    @property
    def is_recurring(self) -> bool:
        return bool(self.recurring_since and not self.recurring_until)


class ProjectNote(Base):
    __tablename__ = "project_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    project: Mapped[Project] = relationship(back_populates="notes")
    author: Mapped[User | None] = relationship()


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    category: Mapped[str | None] = mapped_column(String(60))
    filename: Mapped[str | None] = mapped_column(String(300))  # original file name
    stored_name: Mapped[str | None] = mapped_column(String(300))  # name on disk
    size: Mapped[int | None] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(150))
    url: Mapped[str | None] = mapped_column(String(800))  # for links instead of files
    external_id: Mapped[str | None] = mapped_column(String(300))  # Drive / OneDrive file id (for de-duplication)
    source_kind: Mapped[str | None] = mapped_column(String(20))  # gdrive | onedrive
    modified_at: Mapped[datetime | None] = mapped_column(DateTime)  # when its content last changed
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # the file itself is kept in the database (DocumentFile); for links it's a copy, re-fetched daily
    copy_at: Mapped[datetime | None] = mapped_column(DateTime)  # last time the file was saved / confirmed current
    copy_tried_at: Mapped[datetime | None] = mapped_column(DateTime)
    copy_note: Mapped[str | None] = mapped_column(String(300))  # why a link has no saved copy

    project: Mapped[Project] = relationship(back_populates="documents")
    uploaded_by: Mapped[User | None] = relationship()

    @property
    def has_file(self) -> bool:
        return bool(self.copy_at or self.stored_name)


class DocumentFile(Base):
    """A document's bytes. Separate from Document so lists of documents never load the files themselves."""
    __tablename__ = "document_files"
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    sha1: Mapped[str] = mapped_column(String(40))
    saved_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    industry: Mapped[str | None] = mapped_column(String(200))
    event_type: Mapped[str | None] = mapped_column(String(60))
    start_date: Mapped[date | None] = mapped_column(Date, index=True)
    end_date: Mapped[date | None] = mapped_column(Date)
    date_text: Mapped[str | None] = mapped_column(String(120))
    venue: Mapped[str | None] = mapped_column(String(400))
    city: Mapped[str | None] = mapped_column(String(100), index=True)
    state: Mapped[str | None] = mapped_column(String(60))
    country: Mapped[str | None] = mapped_column(String(60), default="India")
    description: Mapped[str | None] = mapped_column(Text)
    # sectors the expo is for (sectors.EVENT_SECTORS), stored as "|Auto|Auto ancillary|" so a filter is one LIKE.
    # A leading "~" marks the portal's own guess, which may be refined later; without it someone picked them.
    sectors: Mapped[str | None] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(800))  # the event's own website
    source_url: Mapped[str | None] = mapped_column(String(800))  # listing page it was found on (fallback link)
    website_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    register_url: Mapped[str | None] = mapped_column(String(800))
    exhibitor_url: Mapped[str | None] = mapped_column(String(800))
    organiser: Mapped[str | None] = mapped_column(String(250))
    source: Mapped[str | None] = mapped_column(String(120))
    source_key: Mapped[str | None] = mapped_column(String(300), index=True)
    status: Mapped[str] = mapped_column(String(30), default="To review", index=True)
    shortlisted_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    hidden_reason: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    badge_number: Mapped[str | None] = mapped_column(String(300))
    outlook_json: Mapped[str | None] = mapped_column(Text)  # {user_id: outlook_event_id}
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    attendees: Mapped[list[User]] = relationship(secondary=event_attendees, order_by="User.full_name")
    shortlisted_by: Mapped[User | None] = relationship(foreign_keys=[shortlisted_by_id])

    @property
    def outlook_ids(self) -> dict:
        try:
            return json.loads(self.outlook_json or "{}")
        except ValueError:
            return {}

    @property
    def is_past(self) -> bool:
        d = self.end_date or self.start_date
        return bool(d and d < date.today())

    @property
    def sector_list(self) -> list[str]:
        return [s for s in (self.sectors or "").lstrip("~").split("|") if s]

    @property
    def link(self) -> str | None:
        """Where 'Website' points: the event's own site, else the listing it was found on."""
        return self.url or self.source_url


def guess_sectors(e: "Event") -> str | None:
    from .sectors import classify, pack
    guess = pack(classify(e.industry, e.name, e.description))
    return "~" + guess if guess else None


@event.listens_for(Event, "before_insert")
def _event_defaults(mapper, connection, e: Event):
    """Every way an event arrives (fetch, WhatsApp, Excel, by hand): a listing-site link is kept as the
    fallback link, not as the website, and the sectors get a first guess."""
    from .utils import is_listing_url
    if e.url and is_listing_url(e.url):
        e.source_url = e.source_url or e.url
        e.url = None
    if e.sectors is None:
        e.sectors = guess_sectors(e)


class EventSource(Base):
    __tablename__ = "event_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(150))
    url: Mapped[str] = mapped_column(String(600))
    parser: Mapped[str] = mapped_column(String(30), default="jsonld")  # jsonld | tradeindia
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_status: Mapped[str | None] = mapped_column(String(300))


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class GeocodeCache(Base):
    __tablename__ = "geocode_cache"
    query: Mapped[str] = mapped_column(String(600), primary_key=True)
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(60))
    pincode: Mapped[str | None] = mapped_column(String(10))
    found: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Task(Base):
    """A follow-up: 'Diya, make a deck for Acme by tomorrow evening'. From WhatsApp or added in the portal."""
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(500))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    assigned_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    due_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # India time
    status: Mapped[str] = mapped_column(String(20), default="Open", index=True)  # Open | Done | Cancelled
    source: Mapped[str | None] = mapped_column(String(40))  # WhatsApp group | WhatsApp message | Portal
    source_msg_id: Mapped[str | None] = mapped_column(String(100), index=True)
    raw_text: Mapped[str | None] = mapped_column(Text)
    # "remind me at 11 and 4pm every day till I say done": times of day, from which day, daily until done
    remind_times: Mapped[str | None] = mapped_column(String(60))  # "11:00,16:00"
    remind_from: Mapped[date | None] = mapped_column(Date)
    repeat_daily: Mapped[bool | None] = mapped_column(Boolean, default=False)
    private: Mapped[bool | None] = mapped_column(Boolean, default=False)  # own reminder: sent to them, not the group
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime)
    overdue_noted_at: Mapped[datetime | None] = mapped_column(DateTime)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)
    done_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    assignee: Mapped[User | None] = relationship(foreign_keys=[assignee_id])
    assigned_by: Mapped[User | None] = relationship(foreign_keys=[assigned_by_id])
    done_by: Mapped[User | None] = relationship(foreign_keys=[done_by_id])
    project: Mapped["Project | None"] = relationship()

    @property
    def is_overdue(self) -> bool:
        return bool(self.status == "Open" and self.due_at and self.due_at < now())

    @property
    def times(self) -> list:
        from datetime import time as _t
        out = []
        for x in (self.remind_times or "").split(","):
            if ":" in x:
                h, m = x.split(":")
                out.append(_t(int(h), int(m)))
        return out

    @property
    def schedule_text(self) -> str:
        """'11 am and 4 pm, every working day until done'"""
        if not self.remind_times:
            return ""
        ts = clock_list(self.times)
        return f"{ts}, every working day until done" if self.repeat_daily else ts


def clock_list(times) -> str:
    """[11:00, 13:00, 15:00] -> '11 am, 1 pm and 3 pm'"""
    parts = [t.strftime("%I:%M %p").lstrip("0").replace(":00", "").lower() for t in times]
    return " and ".join(parts) if len(parts) < 3 else ", ".join(parts[:-1]) + " and " + parts[-1]


class WaMessage(Base):
    """Every message the portal sends on WhatsApp. `ref` makes each one go out once (no double reminders)."""
    __tablename__ = "wa_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(120), index=True)  # e.g. task:12:remind, digest:2026-11-17
    kind: Mapped[str] = mapped_column(String(30))
    to_jid: Mapped[str | None] = mapped_column(String(80))  # empty = the updates group
    text: Mapped[str] = mapped_column(Text)
    mentions: Mapped[str | None] = mapped_column(String(300))  # comma-separated numbers to tag
    quoted_id: Mapped[str | None] = mapped_column(String(100))  # reply to this WhatsApp message
    send_after: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)  # pending|sent|failed|skipped
    tries: Mapped[int] = mapped_column(Integer, default=0)
    wa_id: Mapped[str | None] = mapped_column(String(100), index=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class NewsItem(Base):
    """A news headline about a tracked company, its brands, a peer, or its sector."""
    __tablename__ = "news_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    subject: Mapped[str] = mapped_column(String(200))  # the name searched (company, brand, peer or sector)
    kind: Mapped[str] = mapped_column(String(20))  # company | brand | peer | sector
    title: Mapped[str] = mapped_column(String(500))
    title_key: Mapped[str] = mapped_column(String(200), index=True)  # same story from two searches = one item
    url: Mapped[str] = mapped_column(String(1000))
    source: Mapped[str | None] = mapped_column(String(150))
    published_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    score: Mapped[int] = mapped_column(Integer, default=0)
    tags: Mapped[str | None] = mapped_column(String(200))  # launch, results, management, policy...
    # the AI brain's read (agent.review_news): really about the company and worth knowing? and why, in one line
    ai_keep: Mapped[bool | None] = mapped_column(Boolean)
    ai_note: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    company: Mapped[Company | None] = relationship()


class SalesUpload(Base):
    """One uploaded Amazon (or other marketplace) sales file."""
    __tablename__ = "sales_uploads"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(300))
    platform: Mapped[str] = mapped_column(String(40), default="Amazon")
    rows: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(String(300))
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    uploaded_by: Mapped[User | None] = relationship()


class SalesRow(Base):
    """Monthly sales of one product on a marketplace. A re-upload of the same product + month replaces it."""
    __tablename__ = "sales_rows"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    platform: Mapped[str] = mapped_column(String(40), default="Amazon")
    brand: Mapped[str | None] = mapped_column(String(150), index=True)
    product: Mapped[str] = mapped_column(String(400))
    product_key: Mapped[str] = mapped_column(String(200), index=True)  # ASIN, or the normalised product name
    asin: Mapped[str | None] = mapped_column(String(20))
    category: Mapped[str | None] = mapped_column(String(150))
    month: Mapped[date] = mapped_column(Date, index=True)  # first day of the month
    units: Mapped[float | None] = mapped_column(Float)
    revenue: Mapped[float | None] = mapped_column(Float)  # rupees
    price: Mapped[float | None] = mapped_column(Float)
    rating: Mapped[float | None] = mapped_column(Float)
    reviews: Mapped[int | None] = mapped_column(Integer)
    rank: Mapped[int | None] = mapped_column(Integer)  # best-seller rank
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("sales_uploads.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    company: Mapped[Company | None] = relationship()


class TrendPoint(Base):
    """Google Trends search interest (0-100) for one search term, compared with the others in its set."""
    __tablename__ = "trend_points"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    term: Mapped[str] = mapped_column(String(150))
    week: Mapped[date] = mapped_column(Date, index=True)
    value: Mapped[int] = mapped_column(Integer)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ReviewSnapshot(Base):
    """Google reviews across a company's stores at month end: the review count growing = footfall."""
    __tablename__ = "review_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    month: Mapped[date] = mapped_column(Date, index=True)
    stores: Mapped[int] = mapped_column(Integer, default=0)  # stores with a Google rating
    reviews: Mapped[int] = mapped_column(Integer, default=0)  # total reviews across them
    rating: Mapped[float | None] = mapped_column(Float)  # review-weighted average
    taken_at: Mapped[datetime] = mapped_column(DateTime, default=now)


# ---------------------------------------------------------------- listed companies: prices, results, filings

class PriceBar(Base):
    """One trading day of a listed company's share price. NSE prices come with open / high / low; a company only
    on BSE has the close and volume."""
    __tablename__ = "price_bars"
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)


class PriceAlert(Base):
    """A move worth a look: a big day, a day far bigger than the stock usually moves, heavy volume, a 52-week
    high or low. One per company, day and kind."""
    __tablename__ = "price_alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(20))  # move | unusual | week | volume | high52 | low52
    text: Mapped[str] = mapped_column(String(300))
    value: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)

    company: Mapped[Company] = relationship()


class QuarterResult(Base):
    """A listed company's quarterly numbers (Rs crore), as Screener shows them."""
    __tablename__ = "quarter_results"
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True)
    period: Mapped[date] = mapped_column(Date, primary_key=True)  # quarter end
    sales: Mapped[float | None] = mapped_column(Float)
    op_profit: Mapped[float | None] = mapped_column(Float)
    opm: Mapped[float | None] = mapped_column(Float)  # operating margin %
    net_profit: Mapped[float | None] = mapped_column(Float)
    eps: Mapped[float | None] = mapped_column(Float)
    pdf_url: Mapped[str | None] = mapped_column(String(800))  # the results filing
    basis: Mapped[str | None] = mapped_column(String(15))  # consolidated | standalone
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Filing(Base):
    """An earnings call (transcript / presentation / recording) or an exchange announcement with its summary."""
    __tablename__ = "filings"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # concall | announcement
    day: Mapped[date | None] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(400))
    summary: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(String(800))  # transcript / announcement PDF
    ppt_url: Mapped[str | None] = mapped_column(String(800))
    rec_url: Mapped[str | None] = mapped_column(String(800))
    key: Mapped[str] = mapped_column(String(200), index=True)  # same filing read twice = one row
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    company: Mapped[Company] = relationship()


# ---------------------------------------------------------------- trips & spend

trip_people = Table(
    "trip_people", Base.metadata,
    Column("trip_id", ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


class Trip(Base):
    """A field trip. Its shared costs (flights, hotel, food...) are split across the ideas it covered."""
    __tablename__ = "trips"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str | None] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(150))
    start_date: Mapped[date | None] = mapped_column(Date, index=True)
    end_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    source_msg_id: Mapped[str | None] = mapped_column(String(100), index=True)  # logged from a WhatsApp message
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    people: Mapped[list[User]] = relationship(secondary=trip_people, order_by="User.full_name")
    ideas: Mapped[list["TripIdea"]] = relationship(back_populates="trip", cascade="all, delete-orphan")
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="trip", cascade="all, delete-orphan",
        order_by=lambda: (Expense.spent_on.nulls_last(), Expense.id))

    @property
    def total(self) -> float:
        return sum(e.amount or 0 for e in self.expenses)

    @property
    def label(self) -> str:
        return self.title or " + ".join(t.project.title for t in self.ideas if t.project) or "Trip"


class TripIdea(Base):
    """An idea a trip covered, and its share of the shared costs (1 each = split equally; days spent works too)."""
    __tablename__ = "trip_ideas"
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    weight: Mapped[float] = mapped_column(Float, default=1)

    trip: Mapped[Trip] = relationship(back_populates="ideas")
    project: Mapped[Project] = relationship()


class Expense(Base):
    """What a trip cost under one heading (Travel, Stay, Food, Local travel, Other), shared across the trip's ideas.
    Marked for one idea, all of it goes to that idea."""
    __tablename__ = "expenses"
    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int | None] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), index=True)
    spent_on: Mapped[date | None] = mapped_column(Date, index=True)
    category: Mapped[str] = mapped_column(String(30))
    amount: Mapped[float] = mapped_column(Float)  # rupees
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    trip: Mapped[Trip | None] = relationship(back_populates="expenses")
    project: Mapped[Project | None] = relationship()


# ---------------------------------------------------------------- vehicle registrations (Vahan)

class VahanMonth(Base):
    """A maker's vehicle registrations in a month, all India, from the Vahan dashboard. segment: all | 2w | 3w | pv |
    cv | tractor; ev = electric only. The current month fills up day by day."""
    __tablename__ = "vahan_months"
    month: Mapped[date] = mapped_column(Date, primary_key=True)  # first of the month
    segment: Mapped[str] = mapped_column(String(10), primary_key=True)
    ev: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    maker: Mapped[str] = mapped_column(String(200), primary_key=True)
    count: Mapped[int] = mapped_column(Integer)


class VahanDay(Base):
    """The morning reading: each maker's registrations this month so far (mtd) and last month's (prev), the segment
    total as maker '*'. One reading minus the one before = the registrations in between, so days and weeks come
    from these. at = when it was read (on the '*' row); prev empty = the first reading, which kept makers past 50."""
    __tablename__ = "vahan_days"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    segment: Mapped[str] = mapped_column(String(10), primary_key=True)
    ev: Mapped[bool] = mapped_column(Boolean, primary_key=True)
    maker: Mapped[str] = mapped_column(String(200), primary_key=True)
    mtd: Mapped[int] = mapped_column(Integer)
    prev: Mapped[int | None] = mapped_column(Integer)
    at: Mapped[datetime | None] = mapped_column(DateTime)


class LlmCall(Base):
    """One request to the AI brain (OpenRouter): the job, the level and model that answered, tokens, cost."""
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    job: Mapped[str] = mapped_column(String(40))
    level: Mapped[str] = mapped_column(String(12))  # fast | balanced | deep
    model: Mapped[str | None] = mapped_column(String(100))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    cost: Mapped[float | None] = mapped_column(Float)  # US dollars, as OpenRouter charged
    ms: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(300))  # error, or why it went up a level


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(40))
    entity: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    summary: Mapped[str | None] = mapped_column(String(500))

    user: Mapped[User | None] = relationship()
