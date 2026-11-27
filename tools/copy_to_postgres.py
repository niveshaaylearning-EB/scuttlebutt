"""One-time copy of the portal's data from the laptop's SQLite file into the server Postgres.

    python tools/copy_to_postgres.py <path to sbportal.db>              # check only, writes nothing
    python tools/copy_to_postgres.py <path to sbportal.db> --write      # copy

The target comes from the usual settings (DB_HOST / DB_USER / DB_PASS / DB_NAME or SB_DATABASE_URL).
Safety: it refuses to write into a database whose portal tables already hold any rows, so it can never
overwrite live data. The SQLite file is only read. Uploaded files are not in the database: copy the
uploads/ folder next to it separately (see deploy/DEPLOY.md).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SB_AUTO_FETCH_EVENTS", "0")
os.environ.setdefault("SB_BACKGROUND_GEOCODE", "0")

from sqlalchemy import Integer, String, create_engine, func, inspect, select, text  # noqa: E402

from sbportal import models  # noqa: E402,F401  (registers tables)
from sbportal.db import Base, engine as target, init_db  # noqa: E402


def main():
    if len(sys.argv) < 2 or not Path(sys.argv[1]).exists():
        sys.exit(__doc__)
    write = "--write" in sys.argv
    if target.url.get_backend_name() != "postgresql":
        sys.exit(f"Target is {target.url.get_backend_name()}, not Postgres. Set DB_HOST etc. first.")
    source = create_engine(f"sqlite:///{Path(sys.argv[1]).resolve().as_posix()}")
    print(f"From: {sys.argv[1]}\nTo:   {target.url.render_as_string(hide_password=True)}")

    src_cols = {t: {c["name"] for c in inspect(source).get_columns(t)} for t in inspect(source).get_table_names()}
    tables = [t for t in Base.metadata.sorted_tables if t.name in src_cols]

    # 1. Check the data fits (Postgres enforces VARCHAR lengths; SQLite doesn't)
    problems = []
    with source.connect() as s:
        counts = {t.name: s.scalar(select(func.count()).select_from(t)) for t in tables}
        for t in tables:
            for col in t.columns:
                if isinstance(col.type, String) and col.type.length and col.name in src_cols[t.name]:
                    n = s.scalar(text(f'select count(*) from "{t.name}" where length("{col.name}") > :n'),
                                 {"n": col.type.length})
                    if n:
                        problems.append(f"{t.name}.{col.name}: {n} values longer than {col.type.length}")
    for t in tables:
        print(f"  {t.name:24} {counts[t.name]:>7} rows")
    if problems:
        sys.exit("Won't copy, these values don't fit:\n  " + "\n  ".join(problems))

    # 2. Target must be empty
    init_db()  # creates the tables in Postgres if they don't exist yet
    with target.connect() as c:
        filled = {t.name: n for t in tables if (n := c.scalar(select(func.count()).select_from(t)))}
    if filled:
        sys.exit(f"Target already has data ({filled}). Nothing written.")
    if not write:
        print("Check passed. Run again with --write to copy.")
        return

    # 3. Copy, parents before children, in one transaction
    with source.connect() as s, target.begin() as c:
        for t in tables:
            cols = [col for col in t.columns if col.name in src_cols[t.name]]
            rows = [dict(r._mapping) for r in s.execute(select(*cols))]
            for i in range(0, len(rows), 300):  # one multi-row INSERT per batch: a row at a time is slow over the network
                c.execute(t.insert().values(rows[i:i + 300]))
            pk = list(t.primary_key.columns)
            if len(pk) == 1 and isinstance(pk[0].type, Integer) and pk[0].autoincrement in (True, "auto") and rows:
                c.execute(text(f"select setval(pg_get_serial_sequence('\"{t.name}\"', '{pk[0].name}'), "
                               f"(select max(\"{pk[0].name}\") from \"{t.name}\"))"))
            print(f"  copied {t.name}: {len(rows)}")

    # 4. Verify
    with target.connect() as c:
        bad = {t.name: (counts[t.name], n) for t in tables
               if (n := c.scalar(select(func.count()).select_from(t))) != counts[t.name]}
    print("Verified: every table has the same row count." if not bad else f"COUNT MISMATCH: {bad}")


if __name__ == "__main__":
    main()
