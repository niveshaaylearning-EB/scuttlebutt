"""A one-time sign-in link, for when codes can't be sent (WhatsApp gateway down, no email set up).

Run it on the computer running the portal:  python tools/login_link.py rohit
The link works once, for 10 minutes. Only someone at that computer can make one.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from sbportal import config, otp  # noqa: E402
from sbportal.db import init_db, session_scope  # noqa: E402
from sbportal.models import User  # noqa: E402

if len(sys.argv) != 2:
    sys.exit("Usage: python tools/login_link.py <username>")
init_db()
with session_scope() as db:
    u = db.scalar(select(User).where(func.lower(User.username) == sys.argv[1].lower()))
    if not u or not u.can_login:
        sys.exit(f"No one called {sys.argv[1]!r} can sign in. Usernames are on Admin > Team.")
    path, name = otp.link_code(db, u.username), u.full_name
print(f"Sign-in link for {name} (works once, for 10 minutes):\n{config.BASE_URL}{path}")
