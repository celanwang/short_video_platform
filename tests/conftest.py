from contextlib import contextmanager
import os
import socket
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
import uvicorn
from playwright.sync_api import sync_playwright
from psycopg import sql
from psycopg.conninfo import make_conninfo

from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa


@contextmanager
def database_schema():
    schema = "test_" + uuid4().hex
    with connect() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        with pytest.MonkeyPatch.context() as patch:
            default = "postgresql://player:player@127.0.0.1:55432/video_player"
            patch.setenv(
                "DATABASE_URL",
                make_conninfo(os.environ.get("DATABASE_URL", default),
                              options=f"-c search_path={schema}"),
            )
            yield
    finally:
        with connect() as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture(scope="session")
def isolated_database():
    with database_schema():
        yield


@pytest.fixture
def isolated_index_database():
    with database_schema():
        yield


@pytest.fixture(scope="session")
def search_namespace():
    with pytest.MonkeyPatch.context() as patch:
        namespace = "test-" + uuid4().hex
        patch.setenv("SEARCH_NAMESPACE", namespace)
        yield namespace
        with Vespa(timeout=30) as vespa:
            vespa.remove_inactive(namespace, None)


@pytest.fixture(scope="session")
def shared_base_url(isolated_database, search_namespace, tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch, socket.socket() as listener:
        patch.setenv("PLAYER_DATA_DIR", str(tmp_path_factory.mktemp("player")))
        initialize()
        with connect() as conn:
            index_catalog(conn)
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config("short_video_platform.app:app", log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while thread.is_alive() and not server.started and monotonic() < deadline:
                sleep(0.02)
            assert server.started, "Uvicorn failed to start"
            yield url
        finally:
            server.should_exit = True
            thread.join(10)


@pytest.fixture
def base_url(shared_base_url):
    # The HTTP server and index can be shared while each case starts with its own ad budget.
    with connect() as conn:
        conn.execute("DELETE FROM ad_ledger")
    return shared_base_url


@pytest.fixture
def client(base_url):
    with httpx.Client(base_url=base_url, timeout=5) as http:
        yield http


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        channel = os.environ.get("PLAYWRIGHT_CHANNEL")
        browser = playwright.chromium.launch(channel=channel)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1180, "height": 860})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    yield page
    context.close()
    assert not errors, errors
