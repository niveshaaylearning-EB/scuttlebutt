import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import config
from .auth import AdminRequired, LoginRequired
from .web import flash

log = logging.getLogger("sbportal")
logging.getLogger("httpx").setLevel(logging.WARNING)  # background jobs call out every minute; keep the log readable


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .seed import setup
    for msg in setup():
        log.info(msg)
    if config.BACKGROUND_GEOCODE:
        from .geo import start_background_geocoder
        start_background_geocoder()
    if config.AUTO_FETCH_EVENTS:
        from .events_fetch import start_daily_fetcher
        start_daily_fetcher()
    from .cloud import start_background_sync
    start_background_sync()
    from .automap import start_pending
    start_pending()
    if config.AUTO_FETCH_EVENTS:
        from .whatsapp import start_background_sync as start_whatsapp
        start_whatsapp()
        from . import events_enrich
        events_enrich.start(delay=90)  # events not checked yet: own website, description, sectors
    from . import wa_updates
    wa_updates.start()  # Scuttlebutt Updates group: tasks, reminders, idea updates, news
    if config.AUTO_FETCH_EVENTS:
        from . import brands, store_watch
        store_watch.start_background()  # store pages of grouped companies, every 15 days
        brands.start_background()  # Google Trends monthly + Google review snapshots
        from . import doc_copies
        doc_copies.start_background()  # linked documents saved into the database, re-fetched daily
        from . import markets, news
        markets.start_background()  # share prices + alerts in market hours, results / calls / filings each evening
        news.start_background()  # news on companies we worked on before, daily; private companies' financials, monthly
        from . import vahan
        vahan.start_background()  # vehicle registrations by maker from Vahan, every morning
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="Scuttlebutt Portal", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, session_cookie="sb_session",
                       max_age=365 * 24 * 3600, same_site="lax", https_only=config.HTTPS)  # remembered for a year
    app.mount("/static", StaticFiles(directory=str(config.PKG_DIR / "static")), name="static")

    @app.exception_handler(LoginRequired)
    async def _login(request: Request, exc):
        nxt = request.url.path if request.method == "GET" else "/"
        return RedirectResponse(f"/login?next={nxt}", status_code=303)

    @app.exception_handler(AdminRequired)
    async def _admin(request: Request, exc):
        flash(request, "Only an admin can do that.", "error")
        return RedirectResponse("/", status_code=303)

    from .routes import (admin, auth_routes, brands, cloud_routes, companies, contacts, coverage, dashboard, events,
                         followups, groups, projects, spend, tracker, vahan, vault)
    for r in (auth_routes, dashboard, tracker, cloud_routes, contacts, companies, groups, projects, events, followups,
              brands, coverage, spend, vahan, admin, vault):
        app.include_router(r.router)
    app.include_router(contacts.meetings_router)
    app.include_router(projects.docs_router)
    return app


app = create_app()
