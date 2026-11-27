"""A complete snapshot of the portal's data as one SQLite file, from SQLite or Postgres alike.

The file opens with the portal itself (SB_DATA_DIR pointing at a folder holding it as sbportal.db), and
tools/copy_to_postgres.py can load it back into an empty Postgres schema.
"""
import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, func, select

from . import config
from .db import Base, engine


def snapshot(dest: Path) -> dict[str, int]:
    """Write every table to dest (a new SQLite file). Returns row counts per table."""
    dest = Path(dest)
    dest.unlink(missing_ok=True)
    from . import models  # noqa: F401  (registers tables)
    if engine.url.get_backend_name() == "sqlite":
        src, dst = sqlite3.connect(str(config.DB_PATH)), sqlite3.connect(str(dest))
        src.backup(dst)
        src.close()
        dst.close()
        counts = {}
        with sqlite3.connect(str(dest)) as c:
            for t in Base.metadata.sorted_tables:
                try:
                    counts[t.name] = c.execute(f'select count(*) from "{t.name}"').fetchone()[0]
                except sqlite3.Error:
                    pass
        return counts
    out = create_engine(f"sqlite:///{dest.as_posix()}")
    Base.metadata.create_all(out)
    counts = {}
    with engine.connect() as s, out.begin() as d:
        for t in Base.metadata.sorted_tables:
            pk = list(t.primary_key.columns)
            if t.name == "document_files":  # big rows: a few at a time
                ids = list(s.scalars(select(pk[0]).order_by(pk[0])))
                for i in range(0, len(ids), 20):
                    rows = [dict(r._mapping) for r in s.execute(select(t).where(pk[0].in_(ids[i:i + 20])))]
                    d.execute(t.insert(), rows)
                counts[t.name] = len(ids)
                continue
            rows = [dict(r._mapping) for r in s.execute(select(t))]
            for i in range(0, len(rows), 500):
                d.execute(t.insert(), rows[i:i + 500])
            counts[t.name] = len(rows)
    with out.connect() as d:
        bad = {t.name for t in Base.metadata.sorted_tables
               if d.scalar(select(func.count()).select_from(t)) != counts[t.name]}
    out.dispose()
    if bad:
        raise RuntimeError(f"snapshot incomplete for {sorted(bad)}")
    return counts
