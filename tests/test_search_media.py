from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.fixtures import generate_video
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_lists import post_list
from test_search_api import ACTION, WIND


def search(client, key, query=ACTION):
    return post_list(client, "search", key, {"query": query}).raise_for_status().json()


def get_range(client, url):
    return client.get(url, headers={"Range": "bytes=0-15"})


def assert_playable(client, item):
    response = get_range(client, item["play_url"])
    assert response.status_code == 206
    assert response.headers["content-range"].startswith("bytes 0-15/")
    assert response.content[4:8] == b"ftyp"


@pytest.fixture
def missing_tutorial(client, tmp_path):
    path = media_dir() / "A.mp4"
    held = tmp_path / path.name
    path.rename(held)
    try:
        yield held, path
    finally:
        if held.exists():
            held.rename(path)


def test_missing_media_is_replayed_separately_and_restored_without_reindex(client, monkeypatch, tmp_path):
    original = search(client, "media-before-loss")
    first, = original["items"]
    assert (first["video_id"], first["start_ms"]) == ("A", 35_000)
    assert_playable(client, first)
    original_trace = replay(original["request_id"])
    path = media_dir() / "A.mp4"
    held = tmp_path / path.name
    path.rename(held)
    try:
        assert get_range(client, first["play_url"]).status_code == 404
        assert search(client, "media-before-loss") == original
        assert replay(original["request_id"])["decision"] == original_trace["decision"]

        missing = search(client, "media-after-loss")
        decision = replay(missing["request_id"])["decision"]
        assert missing["items"] == []
        assert decision["status"] == "no_playable_candidates"
        assert decision["unplayable_video_ids"] == ["A"]
        assert decision["index"] == original_trace["decision"]["index"]

        no_answer = search(client, "missing-media-no-answer", WIND)
        assert replay(no_answer["request_id"])["decision"]["status"] == "no_answer"
        with monkeypatch.context() as patch:
            patch.setenv("VESPA_URL", "http://127.0.0.1:1")
            failed = post_list(client, "search", "missing-media-index-failure", {"query": ACTION})
            assert failed.status_code == 503
            failure_id = failed.json()["detail"]["request_id"]
            assert replay(failure_id)["decision"]["status"] == "index_unavailable"
    finally:
        held.rename(path)

    restored = search(client, "media-restored")
    assert [(item["video_id"], item["start_ms"]) for item in restored["items"]] == [("A", 35_000)]
    assert_playable(client, restored["items"][0])
    assert search(client, "media-after-loss") == missing


@pytest.fixture
def alternate_tutorial(client, monkeypatch):
    namespace = "test-search-media-" + uuid4().hex
    # Exercise nested keys and an in-root symlink using the same route as normal playback.
    directory = media_dir() / namespace
    directory.mkdir()
    asset = directory / "fallback.mp4"
    alias = directory / "alternate.mp4"
    try:
        generate_video("A", f"{namespace}/{asset.name}", 18_000, action_start_ms=4_000)
        alias.symlink_to(asset.name)
        with database_schema():
            monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
            initialize()
            with connect() as conn:
                conn.execute("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES ('alternate', '另一种在雨中扎营的方法', %s, 18000, %s)
                    """, (f"{namespace}/{alias.name}", Jsonb([
                        {"id": "outer-first", "start_ms": 4000, "end_ms": 12000,
                         "text": "雨天先搭外帐", "action": "撑起外帐，再扣内帐"},
                    ])))
                index_catalog(conn)
            yield
    finally:
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(namespace, None)
        alias.unlink(missing_ok=True)
        asset.unlink(missing_ok=True)
        directory.rmdir()


def test_search_preserves_the_next_playable_segments_start(client, alternate_tutorial, missing_tutorial):
    result = search(client, "media-fallback")
    assert [(item["video_id"], item["start_ms"]) for item in result["items"]] == [("alternate", 4000)]
    assert_playable(client, result["items"][0])
    saved = replay(result["request_id"])
    assert saved["decision"]["status"] == "ok"
    assert saved["decision"]["unplayable_video_ids"] == ["A"]
    assert saved["items"][0]["evidence"]["end_ms"] == 12_000


@pytest.mark.parametrize(("replacement", "range_status"), [("directory", 404), ("outside_link", 404), ("empty", 416)])
def test_search_does_not_offer_nonservable_paths(client, missing_tutorial, replacement, range_status):
    held, path = missing_tutorial
    if replacement == "directory":
        path.mkdir()
    elif replacement == "outside_link":
        path.symlink_to(held)
    else:
        path.touch()
    try:
        assert get_range(client, "/media/A.mp4").status_code == range_status
        result = search(client, f"media-{replacement}")
        assert result["items"] == []
        assert replay(result["request_id"])["decision"]["unplayable_video_ids"] == ["A"]
    finally:
        if replacement == "directory":
            path.rmdir()
        else:
            path.unlink()


def test_media_key_cannot_point_outside_the_mount_even_when_link_returns_inside(client, alternate_tutorial):
    root = media_dir()
    link = root.parent / f"{uuid4().hex}.mp4"
    link.symlink_to(root / "A.mp4")
    try:
        key = f"../{link.name}"
        with connect() as conn:
            conn.execute("UPDATE videos SET media_key = %s WHERE id = 'A'", (key,))
            index_catalog(conn)
        assert get_range(client, f"/media/{key}").status_code == 404
        result = search(client, "media-key-outside-mount")
        assert [(item["video_id"], item["start_ms"]) for item in result["items"]] == [("alternate", 4000)]
        assert replay(result["request_id"])["decision"]["unplayable_video_ids"] == ["A"]
    finally:
        link.unlink()
