from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import NullPool

from .config import DATABASE_URL, DB_CA_FILE, DB_SCHEMA

_is_sqlite = DATABASE_URL.startswith("sqlite")


def _connect_args() -> dict:
    if _is_sqlite:
        return {"check_same_thread": False, "timeout": 30}
    if DATABASE_URL.startswith("postgresql+pg8000"):
        import ssl
        # timeout = longest wait on the socket: a 50 MB document takes a while to send from an office connection
        return {"ssl_context": ssl.create_default_context(cafile=DB_CA_FILE), "timeout": 300}
    return {}


engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args(),
    pool_pre_ping=True,
    **({} if _is_sqlite else {"pool_size": 5, "max_overflow": 5, "pool_recycle": 1800}),
)

if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()
elif engine.url.get_backend_name() == "postgresql":
    _ping = engine.dialect.do_ping

    def _do_ping(dbapi_conn) -> bool:
        """pg8000 lets a dropped socket through as a plain OSError, which the pool doesn't take for a lost connection
        (after a network drop it handed the dead one out again and again): count it as one, so the pool reconnects."""
        try:
            return _ping(dbapi_conn)
        except OSError:
            return False
    engine.dialect.do_ping = _do_ping

    # insert=True: runs before SQLAlchemy reads the default schema, so tables are created and found in DB_SCHEMA
    @event.listens_for(engine, "connect", insert=True)
    def _pg_search_path(dbapi_conn, _):
        autocommit = dbapi_conn.autocommit
        dbapi_conn.autocommit = True
        cur = dbapi_conn.cursor()
        cur.execute(f'SET search_path TO "{DB_SCHEMA}"')
        cur.close()
        dbapi_conn.autocommit = autocommit


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# Columns added after the first release: (table, column, SQL type). create_all() doesn't alter existing tables.
_ADDED_COLUMNS = [
    ("projects", "quarter", "VARCHAR(10)"),
    ("projects", "section", "VARCHAR(20)"),
    ("projects", "about", "VARCHAR(300)"),
    ("projects", "idea_by_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ("projects", "recurring_since", "DATE"),
    ("projects", "recurring_until", "DATE"),
    ("projects", "frequency", "VARCHAR(20)"),
    ("projects", "owner_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ("projects", "last_round_on", "DATE"),
    ("projects", "round_working", "BOOLEAN DEFAULT FALSE"),
    ("events", "country", "VARCHAR(60)"),
    ("events", "description", "TEXT"),
    ("events", "register_url", "VARCHAR(800)"),
    ("users", "google_token_json", "TEXT"),
    ("users", "google_account", "VARCHAR(200)"),
    ("projects", "cloud_folder_url", "VARCHAR(800)"),
    ("projects", "cloud_synced_at", "TIMESTAMP"),
    ("projects", "cloud_sync_note", "VARCHAR(300)"),
    ("documents", "external_id", "VARCHAR(300)"),
    ("documents", "source_kind", "VARCHAR(20)"),
    ("documents", "modified_at", "TIMESTAMP"),
    ("events", "shortlisted_by_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ("companies", "competitors", "TEXT"),
    ("events", "sectors", "VARCHAR(300)"),
    ("events", "source_url", "VARCHAR(800)"),
    ("events", "website_checked_at", "TIMESTAMP"),
    ("users", "whatsapp", "VARCHAR(30)"),
    ("companies", "news_keywords", "TEXT"),
    ("companies", "store_url", "VARCHAR(800)"),
    ("companies", "last_store_refresh_at", "TIMESTAMP"),
    ("companies", "last_store_refresh_note", "VARCHAR(300)"),
    ("locations", "first_seen_at", "TIMESTAMP"),
    ("locations", "last_seen_at", "TIMESTAMP"),
    ("locations", "missed_count", "INTEGER DEFAULT 0"),
    ("locations", "closed_at", "TIMESTAMP"),
    ("companies", "trend_terms", "TEXT"),
    ("tasks", "remind_times", "VARCHAR(60)"),
    ("tasks", "remind_from", "DATE"),
    ("tasks", "repeat_daily", "BOOLEAN DEFAULT FALSE"),
    ("tasks", "private", "BOOLEAN DEFAULT FALSE"),
    ("documents", "copy_at", "TIMESTAMP"),
    ("documents", "copy_tried_at", "TIMESTAMP"),
    ("documents", "copy_note", "VARCHAR(300)"),
    ("companies", "news_names", "TEXT"),
    ("users", "passcode_hash", "VARCHAR(300)"),
    ("companies", "tracked", "BOOLEAN DEFAULT FALSE"),
    ("companies", "listed_name", "VARCHAR(200)"),
    ("companies", "exchange", "VARCHAR(10)"),
    ("companies", "screener_url", "VARCHAR(300)"),
    ("companies", "screener_id", "INTEGER"),
    ("companies", "market_checked_at", "TIMESTAMP"),
    ("companies", "market_note", "VARCHAR(300)"),
    ("news_items", "ai_keep", "BOOLEAN"),
    ("news_items", "ai_note", "VARCHAR(300)"),
    ("trips", "source_msg_id", "VARCHAR(100)"),
    ("companies", "vahan_makers", "TEXT"),
    ("vahan_days", "prev", "INTEGER"),
    ("vahan_days", "at", "TIMESTAMP"),
    ("users", "team", "BOOLEAN DEFAULT TRUE"),
    ("login_codes", "purpose", "VARCHAR(20)"),
    ("login_codes", "ref", "INTEGER"),
    ("access_requests", "email", "VARCHAR(200)"),
    ("access_requests", "email_verified_at", "TIMESTAMP"),
    ("access_requests", "phone_verified_at", "TIMESTAMP"),
]


def ensure_database():
    """Postgres: create the portal's database and its DB_SCHEMA if they aren't there yet.
    Uses separate throwaway connections, so the main engine first connects once the schema exists."""
    if _is_sqlite:
        return
    from sqlalchemy import text

    def ensure_schema(c):
        if not c.scalar(text("select 1 from pg_namespace where nspname = :n"), {"n": DB_SCHEMA}):
            c.execute(text(f'CREATE SCHEMA "{DB_SCHEMA}"'))

    plain = create_engine(engine.url, connect_args=_connect_args(), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        try:
            with plain.connect() as c:
                ensure_schema(c)
            return
        except Exception as e:
            if "3D000" not in str(e) and "does not exist" not in str(e):  # 3D000 = database doesn't exist
                raise
        name = engine.url.database
        admin = create_engine(engine.url.set(database="postgres"), connect_args=_connect_args(),
                              isolation_level="AUTOCOMMIT", poolclass=NullPool)
        try:
            with admin.connect() as c:
                if not c.scalar(text("select 1 from pg_database where datname = :n"), {"n": name}):
                    c.execute(text(f'CREATE DATABASE "{name}"'))
        finally:
            admin.dispose()
        with plain.connect() as c:
            ensure_schema(c)
    finally:
        plain.dispose()


def init_db():
    from sqlalchemy import inspect, text
    from . import models  # noqa: F401  (register tables)
    ensure_database()
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, col, sqltype in _ADDED_COLUMNS:
            if col not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {sqltype}"))
