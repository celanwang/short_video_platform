import asyncio
from contextlib import asynccontextmanager
from html import escape
import json
import logging
from pathlib import Path
from string import Template

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from psycopg import Error

from .ad_ledger import release_due
from .ad_catalog import DEFAULT_PRODUCT_ID
from .catalog import media_dir
from .db import connect
from .identity import session_id, sign
from .lists import router as lists
from .player.events import router as events
from .settings import EXPOSURE_POLICY


WEB = Path(__file__).parent / "player" / "web"
PAGE = (WEB / "index.html").read_text(encoding="utf-8")

async def release_reservations(stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(release_due)
        except Error:
            logging.getLogger(__name__).exception("Could not release expired ad reservations")
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()
    worker = asyncio.create_task(release_reservations(stop))
    try:
        yield
    finally:
        stop.set()
        await worker


app = FastAPI(title="short_video_platform", description="Short video playback, search, recommendations, and ads",
              lifespan=lifespan)
app.include_router(lists)
app.include_router(events)
app.mount("/media", StaticFiles(directory=media_dir(), check_dir=False), name="media")
app.mount("/assets", StaticFiles(directory=WEB), name="assets")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def player_page(request: Request):
    response = HTMLResponse("", headers={"Cache-Control": "no-store"})
    session = session_id(request, response)
    settings = json.dumps({"outbox_scope": sign("outbox", session), "exposure": EXPOSURE_POLICY})
    response.body = PAGE.replace("__PLAYER_SETTINGS__", settings).encode()
    response.headers["Content-Length"] = str(len(response.body))
    return response


@app.get("/sponsor", include_in_schema=False)
def sponsor():
    return sponsor_product(DEFAULT_PRODUCT_ID)


@app.get("/sponsor/{product_id}", include_in_schema=False)
def sponsor_product(product_id: str):
    with connect() as conn:
        product = conn.execute("SELECT * FROM ad_products WHERE product_id = %s", (product_id,)).fetchone()
    if product is None:
        raise HTTPException(404, "Unknown sponsored product")
    page = Template((WEB / "sponsor.html").read_text(encoding="utf-8"))
    quote = product["landing_quote"]
    price = f'<p id="sample-price">{escape(quote)}</p>' if quote else ""
    return HTMLResponse(page.substitute(name=escape(product["name"]),
                                        copy=escape(product["landing_copy"]), price=price))
