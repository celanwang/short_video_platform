from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from .catalog import media_dir
from .events import router as events
from .identity import session_id
from .lists import router as lists

app = FastAPI(title="video_player", description="Short video playback and event tracking")
app.include_router(lists)
app.include_router(events)
app.mount("/media", StaticFiles(directory=media_dir(), check_dir=False), name="media")


@app.get("/", include_in_schema=False)
def player_page(request: Request, response: Response):
    session_id(request, response)
    return "video_player"
