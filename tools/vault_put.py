"""Store files in the owner's private files (the portal's /vault page), encrypted with SB_VAULT_KEY.

    python tools/vault_put.py [--prefix folder/] [--note "what it is"] FILE [FILE ...]

Runs against the database in .env. A file with the same name replaces the stored one (unchanged files are skipped).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sbportal import vault  # noqa: E402
from sbportal.db import init_db, session_scope  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("files", nargs="+")
ap.add_argument("--prefix", default="")
ap.add_argument("--note", default=None)
args = ap.parse_args()
if not vault.enabled():
    sys.exit("SB_VAULT_KEY isn't set in .env")
init_db()
with session_scope() as db:
    for f in args.files:
        p = Path(f)
        row, changed = vault.put(db, args.prefix + p.name, p.read_bytes(), args.note)
        print(f"{'saved    ' if changed else 'unchanged'} {row.name} ({row.size:,} bytes)")
