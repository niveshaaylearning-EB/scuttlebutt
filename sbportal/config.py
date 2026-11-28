import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
PKG_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _flag(name: str, default: str = "1") -> bool:
    return str(os.environ.get(name, default)).strip().lower() in ("1", "true", "yes", "on")


def _default_data_dir() -> Path:
    # Keep the live database out of OneDrive: sync locks can corrupt SQLite files.
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "SBPortal"
    return BASE_DIR / "data"


DATA_DIR = Path(os.environ.get("SB_DATA_DIR") or _default_data_dir())
UPLOAD_DIR = DATA_DIR / "uploads"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "sbportal.db"


def _database_url() -> str:
    """SB_DATABASE_URL wins; else DB_HOST/DB_USER/DB_PASS/DB_NAME (server Postgres); else the local SQLite file."""
    if os.environ.get("SB_DATABASE_URL"):
        return os.environ["SB_DATABASE_URL"]
    if os.environ.get("DB_HOST"):
        from sqlalchemy.engine import URL
        return URL.create("postgresql+pg8000", username=os.environ.get("DB_USER"), password=os.environ.get("DB_PASS"),
                          host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", "5432")),
                          database=os.environ.get("DB_NAME") or "scutlebutt").render_as_string(hide_password=False)
    return f"sqlite:///{DB_PATH.as_posix()}"


DATABASE_URL = _database_url()
# Postgres schema for the portal's tables. The portal's database user may not create tables in "public" (Postgres 15+ default),
# but may create its own schema in the database.
DB_SCHEMA = os.environ.get("DB_SCHEMA") or "scuttlebutt"
if not DB_SCHEMA.replace("_", "").isalnum() or not DB_SCHEMA.isascii():
    raise SystemExit(f"DB_SCHEMA must be letters, digits and _ only, got {DB_SCHEMA!r}")
# Amazon's CA bundle: the Postgres connection is encrypted and the server's certificate is checked
DB_CA_FILE = os.environ.get("DB_CA_FILE") or str(PKG_DIR / "certs" / "rds-global-bundle.pem")
# Set SB_HTTPS=1 on the server (behind HTTPS) so login cookies are only sent over HTTPS
HTTPS = _flag("SB_HTTPS", "0")


def _secret_key() -> str:
    env = os.environ.get("SB_SECRET_KEY")
    if env:
        return env
    p = DATA_DIR / "secret.key"
    if p.exists():
        return p.read_text().strip()
    key = secrets.token_urlsafe(48)
    p.write_text(key)
    return key


SECRET_KEY = _secret_key()

HOST = os.environ.get("SB_HOST", "127.0.0.1")
PORT = int(os.environ.get("SB_PORT", "8000"))
MAX_UPLOAD_MB = int(os.environ.get("SB_MAX_UPLOAD_MB", "100"))

GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()

MS_CLIENT_ID = os.environ.get("MS_CLIENT_ID", "").strip()
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET", "").strip()
MS_TENANT_ID = os.environ.get("MS_TENANT_ID", "organizations").strip() or "organizations"
MS_REDIRECT_URI = os.environ.get("MS_REDIRECT_URI", f"http://localhost:{PORT}/outlook/callback")
# Microsoft sign-in only accepts work accounts on these domains, and only emails on the team list
ALLOWED_EMAIL_DOMAINS = [d.strip().lower().lstrip("@") for d in
                         os.environ.get("SB_ALLOWED_EMAIL_DOMAINS", "niveshaay.com").split(",") if d.strip()]
# Sign-in: an email or WhatsApp number on the user list, then a one-time code sent to both (sbportal/otp.py).
# SB_LOGIN=microsoft = Sign in with Microsoft instead (needs the Azure app).
LOGIN_MODE = os.environ.get("SB_LOGIN", "otp").strip().lower()
LOGIN_DAYS = int(os.environ.get("SB_LOGIN_DAYS", "30"))  # a browser stays signed in this long
# The first admin, created / kept on startup (seed.ensure_admin). Never written in the code.
ADMIN_EMAIL = os.environ.get("SB_ADMIN_EMAIL", "").strip().lower()
ADMIN_WHATSAPP = "".join(ch for ch in os.environ.get("SB_ADMIN_WHATSAPP", "") if ch.isdigit())
ADMIN_NAME = os.environ.get("SB_ADMIN_NAME", "").strip() or "Admin"
# Encrypts the owner's private files (sbportal/vault.py). Only ever in the environment, never in the database.
VAULT_KEY = os.environ.get("SB_VAULT_KEY", "").strip()
# The portal's own address, for links in WhatsApp messages and emails (the server's domain once it has one)
BASE_URL = os.environ.get("SB_BASE_URL", f"http://localhost:{PORT}").strip().rstrip("/")

# WhatsApp sign-in codes: DoubleTick template messages (an approved template with one body placeholder = the code)
DOUBLETICK_API_KEY = os.environ.get("DOUBLETICK_API_KEY", "").strip()
DOUBLETICK_FROM = "".join(ch for ch in os.environ.get("DOUBLETICK_FROM", "") if ch.isdigit())  # the business number
DOUBLETICK_TEMPLATE = os.environ.get("DOUBLETICK_TEMPLATE", "").strip()
DOUBLETICK_LANGUAGE = os.environ.get("DOUBLETICK_LANGUAGE", "en").strip()
DOUBLETICK_URL = os.environ.get("DOUBLETICK_URL", "https://public.doubletick.io/whatsapp/message/template").strip()

# Email: Zoho (ZeptoMail-style API: ZOHO_MAIL_KEY = the "Zoho-enczapikey …" token), sbportal/mail.py
ZOHO_MAIL_HOST = os.environ.get("ZOHO_MAIL_HOST", "").strip()
ZOHO_MAIL_KEY = os.environ.get("ZOHO_MAIL_KEY", "").strip()
ZOHO_MAIL_FROM = os.environ.get("ZOHO_MAIL_FROM", "").strip()
ZOHO_MAIL_FROM_NAME = os.environ.get("ZOHO_MAIL_FROM_NAME", "Scuttlebutt Portal").strip()
ZOHO_MAIL_AGENT = os.environ.get("ZOHO_MAIL_AGENT", "").strip()  # agent alias, if the account uses one

# Other ways to send email, used only when Zoho isn't set: an Outlook mailbox over SMTP (the mailbox needs
# "Authenticated SMTP" on), or Microsoft Graph through the Azure app (application permission Mail.Send) as MAIL_FROM.
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").strip()
MAIL_FROM = os.environ.get("MAIL_FROM", "").strip() or SMTP_USER

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", f"http://localhost:{PORT}/google/callback")

# A Power Automate flow ("When an HTTP request is received" -> get the file -> Response) that hands back OneDrive /
# SharePoint files the portal can't download on its own (private ones). Runs under the flow owner's Microsoft login,
# so no Azure app is needed. See deploy/POWER_AUTOMATE.md.
POWER_AUTOMATE_URL = os.environ.get("POWER_AUTOMATE_URL", "").strip()

# WhatsApp via an Evolution API gateway: read-only, used to pull the PE team's events group
EVOLUTION_API_URL = os.environ.get("EVOLUTION_API_URL", "").strip().rstrip("/")
EVOLUTION_API_KEY = os.environ.get("EVOLUTION_API_KEY", "").strip()
EVOLUTION_INSTANCE = os.environ.get("EVOLUTION_INSTANCE", "").strip()
WHATSAPP_EVENTS_GROUP = os.environ.get("WHATSAPP_EVENTS_GROUP", "PE").strip()  # group name or ...@g.us id
WHATSAPP_SYNC_MINUTES = int(os.environ.get("WHATSAPP_SYNC_MINUTES", "30"))
# The team group NiaTech posts follow-ups, assignments and news to (and reads tasks from). Only ONE running copy of
# the portal may have this on, or every message goes out twice: turn it off on the laptop once the server is live.
WHATSAPP_UPDATES = _flag("WHATSAPP_UPDATES", "1")
WHATSAPP_UPDATES_GROUP = os.environ.get("WHATSAPP_UPDATES_GROUP", "Scuttlebutt Updates").strip()
# Defaults for the times on Admin > WhatsApp updates (editable there)
UPDATES_DEFAULTS = {"office_end": "18:30", "remind_before_min": "60", "followups_at": "11:00", "news_at": "08:00",
                    "workdays": "Mon,Tue,Wed,Thu,Fri", "news_days": "Mon,Tue,Wed,Thu,Fri,Sat,Sun"}

# The AI brain (sbportal/llm.py): every AI job goes through OpenRouter, one key for all models. The .env line may be
# called OPENROUTER_API_KEY or Open_Router_API. SB_AI=0 switches it off (the plain rules then do everything).
OPENROUTER_API_KEY = (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("Open_Router_API") or "").strip()
AI_ENABLED = _flag("SB_AI", "1")

AUTO_FETCH_EVENTS = _flag("SB_AUTO_FETCH_EVENTS")
BACKGROUND_GEOCODE = _flag("SB_BACKGROUND_GEOCODE")

HTTP_USER_AGENT = "Niveshaay-SB-Portal/1.0 (research team tool)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

CONTACT_TYPES = [
    "Dealer", "Distributor", "Retailer", "Customer", "Supplier", "Competitor",
    "Company Representative", "Ex-employee", "Industry Expert", "Research Analyst",
    "Founder / Promoter", "Consultant", "Broker", "Investor", "Other",
]
MEETING_MODES = ["In person", "Phone call", "Video call", "Expo / Event", "Store visit", "WhatsApp", "Email"]

PROJECT_STATUSES = ["Idea", "Planned", "In Field", "Analysis", "Concluded", "On Hold"]

# Ideas tracker
IDEA_STAGES = ["Not assigned", "Desk research", "Planning", "Field work", "Discussion", "Closed"]  # no "Note writing" (Rohit, 2026-11-16)
RECURRING_FREQUENCIES = ["Quarterly", "Half-yearly", "As needed"]
RESEARCH_TYPES = [
    "Scuttlebutt", "Industry Study", "Company Study", "Plant Visit / AGM", "Event / Expo",
    "1-Page Report", "Research Report", "Product Note", "Data / Tracking", "Theme",
]
SB_APPROACHES = [
    "Dealers", "Distributors", "Retail / Stores", "Wholesale", "Customers", "Suppliers",
    "Ex-employees", "Competitors", "Industry experts", "Holistic", "Online / Desk",
]
IDEA_ORIGINS = ["New", "Recurring"]
PRIORITIES = ["High", "Medium", "Low"]

LOCATION_KINDS = [
    "Store", "Dealer", "Distributor", "Retailer", "Customer", "Supplier",
    "Office", "Plant", "Site", "Contact point", "Other",
]

# Trips & spend: one amount per heading per trip (Rohit, 17 Nov 2026: "I don't need so many inputs")
EXPENSE_CATEGORIES = ["Travel", "Stay", "Food", "Local travel", "Other"]

EVENT_STATUSES = ["To review", "Shortlisted", "Attending", "Attended", "Not relevant", "Auto-hidden"]
EVENT_TYPES = ["Expo / Trade fair", "Conference / Summit", "Broker conference", "Investor meet", "AGM", "Webinar", "Other"]

# Checklists from the team's "Pre-Scuttlebutt" and "Note-making" sheets
CHECKLIST = {
    "Pre-scuttlebutt": [
        "Homework / research done",
        "Questions prepared",
        "Database / sample size ready",
        "Approach decided",
        "Plan & budget approved",
    ],
    "Events": [
        "Note on industry / company",
        "Exhibitor list downloaded",
        "Questionnaire ready",
        "Floor layout planned",
    ],
    "Note-making": [
        "Fact check: no extrapolation",
        "Fact check: sunk cost considered",
        "Fact check: age of sample noted",
        "Secondary data cross-checked",
        "Spelling checked",
        "Sentences 15-20 words",
        "Qualitative points insightful",
        "Quantitative data included",
        "Graphs and charts clean",
    ],
}

# Matched as whole words/phrases against the event name (editable from the Events > Sources page)
DEFAULT_EXCLUDE_KEYWORDS = [
    "concert", "comedy", "comedian", "stand-up", "standup", "open mic", "live music", "music festival",
    "live band", "dj", "dj night", "party", "garba", "dandiya", "navratri", "diwali", "holi",
    "christmas", "new year eve", "bazaar", "baazar", "flea market", "wedding", "yoga", "dance",
    "zumba", "movie", "film screening", "brunch", "wine tasting", "pub crawl", "meditation",
    "retreat", "marathon", "cyclothon", "cricket", "gaming", "esports", "trek", "karaoke",
    "speed dating", "singles", "theatre", "drama", "poetry", "painting", "pottery",
    "photography walk", "carnival", "tambola", "astrology", "tarot", "kids workshop", "playdate",
]

OUTLOOK_IMPORT_KEYWORDS = [
    "expo", "exhibition", "conference", "summit", "meet", "agm", "investor", "broker", "roadshow",
    "analyst", "plant visit", "site visit", "trade fair", "con call", "concall", "earnings",
]
