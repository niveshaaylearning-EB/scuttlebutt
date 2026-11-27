"""Snapshot the portal's database (SQLite or the server Postgres, from the usual settings) into the backups folder.

    python tools/backup.py [label]      -> <data dir>/backups/sbportal-YYYY-MM-DD-HHMM-<label>.db
"""
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SB_AUTO_FETCH_EVENTS", "0")
os.environ.setdefault("SB_BACKGROUND_GEOCODE", "0")

from sbportal import config  # noqa: E402
from sbportal.backup import snapshot  # noqa: E402
from sbportal.db import engine  # noqa: E402

label = sys.argv[1] if len(sys.argv) > 1 else "manual"
folder = config.DATA_DIR / "backups"
folder.mkdir(parents=True, exist_ok=True)
dest = folder / f"sbportal-{datetime.now():%Y-%m-%d-%H%M}-{label}.db"
counts = snapshot(dest)
print(f"From {engine.url.render_as_string(hide_password=True)}")
print(f"Backup: {dest} ({dest.stat().st_size // 1024} KB, {sum(counts.values())} rows in {len(counts)} tables)")
