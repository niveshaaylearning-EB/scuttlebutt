# Scuttlebutt Portal (Niveshaay)

An internal web portal for the scuttlebutt team: contact cards with a dated meeting log, a store/dealer finder with maps and sampling, a tracker for all scuttlebutt work with documents, and an events & expos calendar that fills itself.

## Start it

Double-click **run.bat** (first run sets everything up), or from a terminal in this folder:

```
.venv\Scripts\python.exe app.py
```

The browser opens at http://localhost:8000.

**Signing in**: type your email or WhatsApp number; a one-time code goes to both the email and the WhatsApp number on
your profile (email via Zoho, WhatsApp via DoubleTick) and the browser stays signed in for 30 days. The first admin is
set in `.env` (`SB_ADMIN_EMAIL`, `SB_ADMIN_WHATSAPP`); admins add people in Admin > Users. Anyone else clicks
**Ask for access**: their email and WhatsApp number are each verified with a code, then the request goes to the admins
by email and waits on Admin > Access requests. Each person can change their WhatsApp number (or email) in Settings,
with a code sent to the new one. If codes can't be sent, `python tools/login_link.py <username>` prints a one-time
sign-in link on the computer running the portal.

**Keys and data stay out of the repository.** All keys and passwords come from the environment (`.env` locally, the
host's settings on a server; names in `.env.example`). The team's own data (old sheets, WhatsApp exports, databases,
and `sbportal/migrations.py` with the research pipeline) is in `.gitignore`. If the old workbooks are in this folder,
the portal imports them once on first start.

**Docker / EasyPanel**: see `deploy/DEPLOY.md`. `docker build -t sbportal .` then run with the environment
variables from `.env.example` and a volume at `/data`.

### Let teammates in the office use it
Set `SB_HOST=0.0.0.0` in `.env`, restart, and teammates open `http://<your-PC-IP>:8000` on the same network.
(Windows may ask to allow Python through the firewall.)

## What's inside

| Section | What it does |
|---|---|
| **Dashboard** | Summary only: new ideas this quarter by stage, recurring rounds due, my open work, ideas without an analyst, follow-ups, upcoming events and team workload. |
| **Contact cards** | Name, phone, email, address, occupation, type (dealer, analyst, founder…), tags, background. Each card has a **dated meeting log**. Every meeting records who met them, where, notes, an optional "meet again on" date and a linked project or event. Warns about duplicate phone numbers and can merge duplicates. Excel import/export. |
| **Ideas tracker** | One database of ideas, viewed by quarter or month. **New ideas** tab: stage bar (Not assigned → Desk research → Field work → Note writing → Closed), analysts and "idea by" shown by full name, sector, latest comment, files and opened/closed dates in one row. **Move to recurring** when an idea is bought. **Recurring** tab: owner, frequency (quarterly / half-yearly / as needed), this cycle's status (Due / Working / Done). Export builds the quarter review for the co-founders. |
| **Sampling: stores & map** | Companies only. Industry-wide dealer lists sit under "Sector lists". On a company page, paste the brand's own store-locator link (or upload the saved page) to load every store in India. Map search, a state-wise random sample picker, and sampled / called / visited ticks are also there. |
| **Research library** | Older notes, reports and data work from the Live Docs sheet, with files and notes. |
| **Events & expos** | India only. Auto-fetched daily from India Expo Mart, TradeIndia and AllEvents, plus the PE team's WhatsApp group read live every 30 minutes through the Evolution API gateway (EVOLUTION_* in .env; read-only, never sends). Events already over and repeats posted under another name are skipped, and events a teammate edited keep their edits. Fun events are filtered out by an editable keyword list. The team shortlists; the admin selects which events the team attends and who goes. Month-wise view, calendar, .ics and Outlook. |
| **Admin** | Users (email + WhatsApp for sign-in codes), access requests, recent sign-ins, outside-website request counts, backup (.zip of database + documents), activity log |

## Optional integrations (`.env`)

Copy `.env.example` to `.env`, fill in what you have, restart.

### Google Maps (much better store search)
Without a key the store finder uses OpenStreetMap, which only knows a handful of Indian stores.
1. Google Cloud Console → create a project → enable **Places API (New)**.
2. Create an API key and restrict it to Places API.
3. Put it in `.env` as `GOOGLE_MAPS_API_KEY=...`

The cost is roughly one Text Search request per city searched. A normal search costs 1-3 requests, and a "deep search" across 42 cities costs about 45. That is well inside Google's monthly free credit for occasional use.

### Microsoft 365 (Outlook calendar + OneDrive / SharePoint documents)
1. portal.azure.com → **App registrations** → New registration (single tenant is fine).
2. Redirect URI (type *Web*): `http://localhost:8000/outlook/callback`
3. **Certificates & secrets** → new client secret.
4. **API permissions** → Microsoft Graph → Delegated → `Calendars.ReadWrite`, `User.Read`, `Files.Read.All` (ask IT to "grant admin consent" if your tenant requires it).
5. Put the values in `.env`: `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID` (your tenant ID).
6. Each person: **Account → Connect Microsoft 365**.

After that:
* Marking an event *Attending* adds it to your Outlook calendar.
* **Events → Import from my Outlook** pulls in expo, conference, AGM and broker-meet invites.
* On any idea, you can link a OneDrive / SharePoint folder or search your files (see *Cloud documents* below).

Until this is set up, every event has an **Add to calendar (.ics)** button that opens in Outlook.

### Google Drive
1. console.cloud.google.com → create (or pick) a project → **APIs & Services → Library** → enable **Google Drive API**.
2. **OAuth consent screen**: choose *Internal* if Niveshaay uses Google Workspace. Otherwise choose *External* and add each teammate's Gmail as a test user. Add the scope `.../auth/drive.readonly`.
3. **Credentials → Create credentials → OAuth client ID** → type *Web application*, authorised redirect URI `http://localhost:8000/google/callback`.
4. Put the client ID and secret in `.env` as `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`, then restart.
5. Each person: **Account → Connect Google Drive**. Access is read-only, and the portal never edits or copies files.

### Cloud documents on an idea
Open an idea (click its name in the tracker), then go to **Cloud documents**:
* **Link folder.** Paste the idea's Drive / OneDrive / SharePoint folder link. Every file in it, and one level of sub-folders, is listed under Documents as a link. The folder is re-checked every 6 hours, so new files appear without uploading.
* **Find files.** Searches your connected drives for the company name (file names and contents). Tick what belongs to the idea and link it.

When the server moves, change both redirect URIs to the server's address.

## Where data lives

* Database + uploaded documents: `%LOCALAPPDATA%\SBPortal` (kept out of OneDrive because syncing can corrupt a live database). The path is shown on the Admin page. Change it with `SB_DATA_DIR`.
* Admin → **Download backup** gives a zip of everything.

## Running on a server

See `deploy/DEPLOY.md` (EasyPanel with the Dockerfile, or a plain Ubuntu server behind Caddy).

## Code map

```
app.py                   start script
sbportal/main.py         FastAPI app, startup jobs
sbportal/models.py       database tables
sbportal/routes/         pages: contacts, companies (+map), projects, events, admin
sbportal/importers.py    Excel imports (your workbooks + uploads)
sbportal/events_fetch.py event scrapers, filters, daily fetch
sbportal/geo.py          geocoding + store finder (Google / OpenStreetMap)
sbportal/outlook.py      Microsoft Graph calendar sync + .ics
sbportal/templates/      HTML pages
```
