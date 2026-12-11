"""Media mount and availability checks used when building lists."""

from functools import cache, partial
import os
import re
import stat
from urllib.parse import unquote

from starlette.staticfiles import StaticFiles

from .catalog import media_dir


UNSAFE_KEY = re.compile(r"[?#\\\x00-\x1f\x7f]| $")


def media_files():
    return StaticFiles(directory=media_dir(), check_dir=False)


def media_available(key, *, files=None):
    # List items append the key verbatim to /media/. Reject keys a client
    # would turn into a different path or resolve outside that mount.
    if unquote(key) != key or UNSAFE_KEY.search(key):
        return False
    relative = os.path.normpath(key)
    if os.path.isabs(relative) or relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return False
    if files is None:
        files = media_files()
    try:
        path, info = files.lookup_path(relative)
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return False
        with open(path, "rb", buffering=0) as stream:
            return bool(stream.read(1))
    except (OSError, ValueError):
        return False


def cached_media_check():
    """Use one lookup per media key while evaluating a new list."""
    return cache(partial(media_available, files=media_files()))
