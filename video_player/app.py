from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .catalog import media_dir

app = FastAPI(title="video_player", description="Short video playback and event tracking")
app.mount("/media", StaticFiles(directory=media_dir(), check_dir=False), name="media")
