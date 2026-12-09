from functools import lru_cache
import hmac
import json
import os
import re
import secrets
from tempfile import NamedTemporaryFile
from uuid import uuid4

from fastapi import HTTPException, Request, Response

from .settings import data_dir


COOKIE = "video_player_session"
SESSION_COOKIE = re.compile(r"([a-f0-9]{32})\.([a-f0-9]{64})")


@lru_cache
def local_secret(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Link the complete key into place once, even if multiple workers start together.
        with NamedTemporaryFile(dir=path.parent, delete=False) as staging:
            staging.write(secrets.token_bytes(32))
        try:
            os.link(staging.name, path)
        except FileExistsError:
            pass
        finally:
            os.unlink(staging.name)
        return path.read_bytes()


def sign(purpose, *parts):
    configured = os.environ.get("PLAYER_SECRET")
    key = configured.encode() if configured else local_secret(data_dir() / "secret")
    message = json.dumps([purpose, *parts], separators=(",", ":")).encode()
    return hmac.digest(key, message, "sha256").hex()


def session_id(request: Request, response: Response | None = None):
    match = SESSION_COOKIE.fullmatch(request.cookies.get(COOKIE, ""))
    if match and hmac.compare_digest(match[2], sign("session", match[1])):
        return match[1]
    if response is None:
        raise HTTPException(401, "Missing or invalid session cookie")
    sid = uuid4().hex
    response.set_cookie(COOKIE, f"{sid}.{sign('session', sid)}", httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")
    return sid
