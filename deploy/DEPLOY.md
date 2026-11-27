# Putting the portal online

The portal is one Python process (web pages + background jobs). All data, documents included, lives in Postgres,
so a server only needs the code and its environment settings.

## EasyPanel (planned)

1. **New app from GitHub**: this repository, branch `main`, build with the **Dockerfile**.
2. **Environment**: copy the names from `.env.example` and fill in the values (never commit them):
   - `SB_SECRET_KEY` (a long random string, kept the same), `SB_HTTPS=1`, `SB_BASE_URL=https://your-domain`
   - `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASS`, `DB_NAME`, `DB_SCHEMA`
   - `SB_ADMIN_EMAIL`, `SB_ADMIN_WHATSAPP`, `SB_ADMIN_NAME` (the first admin)
   - `DOUBLETICK_API_KEY`, `DOUBLETICK_TEMPLATE` (WhatsApp codes); `ZOHO_MAIL_HOST`, `ZOHO_MAIL_KEY`,
     `ZOHO_MAIL_FROM` (email codes)
   - `EVOLUTION_*` (NiaTech, the WhatsApp group bot), `OPENROUTER_API_KEY` (AI brain), others as needed
3. **Volume**: mount a small volume at `/data` (session key, uploads, outside-site counts).
4. **Domain**: point it at port 8000; EasyPanel adds HTTPS.
5. **Only one copy runs the WhatsApp bot**: when the server is live, set `WHATSAPP_UPDATES=0` (and
   `SB_AUTO_FETCH_EVENTS=0`) on any other copy, e.g. a laptop, or every group message goes out twice.

The image runs in India time (`TZ=Asia/Kolkata`), so deadlines, the 6 am Vahan read and market hours are right.

## Sign-in

Email or WhatsApp number, then a one-time code sent to both the email and the WhatsApp number on the person's
profile (Zoho for email, DoubleTick for WhatsApp). The first admin comes from `SB_ADMIN_*`; admins add people in
Admin > Users, and anyone else asks for access: their email and number are each verified with a code, then the
request goes to the admins by email (and WhatsApp) and waits on Admin > Access requests. If codes can't be sent,
`python tools/login_link.py <username>` (run where the portal runs) prints a one-time sign-in link.

## Private data

`sbportal/migrations.py` (the team's research pipeline: ideas, companies tracked, news names, team numbers) is
not in this repository. It was loaded into the database once; a new server using the same database doesn't need it.

## Plain Ubuntu server (alternative)

`deploy/setup_server.sh` installs the portal behind Caddy (HTTPS) as a systemd service:
`sudo bash deploy/setup_server.sh your-domain` then fill in `/opt/sbportal/.env` (from `deploy/server.env.example`)
and run it again with `--start`.

## Backups

Run `python tools/backup.py <label>` (a complete SQLite snapshot, documents included) or use Admin > Backup.
Private OneDrive / SharePoint documents can be fetched through a Power Automate flow: see `POWER_AUTOMATE.md`.
