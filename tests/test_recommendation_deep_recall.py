from collections import Counter
from time import perf_counter
from uuid import uuid4

import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.lexical import terms
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_recommendation_replay import submit
from test_replay import database_now


TOPIC = "星形营绳张紧器"


@pytest.fixture
def deep_catalog(client, monkeypatch):
    name = "feed-deep-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    fixtures = [(f"deep-rope-{i:02}", TOPIC) for i in range(32)] + [
        (f"deep-coffee-{i:02}", "午后咖啡手冲") for i in range(28)
    ]
    try:
        with connect() as conn, conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO videos (id, title, duration_ms, media_key) VALUES (%s, %s, 18000, 'D.mp4')
                """, fixtures)
        with connect() as conn:
            index_catalog(conn)
        yield {video_id for video_id, title in fixtures if title == TOPIC}
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", ([row[0] for row in fixtures],))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (name,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(name, None)


def topic_pages(client, *, count):
    source = submit(client, "search", "deep-topic", query=TOPIC)
    body = {"source_request_id": source["request_id"]}
    seen = set()
    for depth in range(1, count + 1):
        clock = perf_counter()
        page = submit(client, "feed", f"deep-page-{depth}", **body)
        http_ms = round((perf_counter() - clock) * 1000, 2)
        snapshot = replay(page["request_id"])
        ids = [item["video_id"] for item in page["items"]]
        assert not (seen & set(ids)) and len(set(ids)) == len(ids)
        yield depth, ids, seen.copy(), snapshot, http_ms
        if not ids:
            break
        now = database_now()
        assert send(client, *(event(item, "impression", occurred_at=now) for item in page["items"])).status_code == 204
        seen.update(ids)
        body = {"previous_feed_request_id": page["request_id"]}


def test_fixed_vespa_window_has_no_eligible_hit_on_page_five(client, deep_catalog):
    pages = list(topic_pages(client, count=5))
    assert len(pages) == 5
    for _, ids, _, _, _ in pages[:4]:
        assert len(ids) == 4 and set(ids) <= deep_catalog
    _, _, seen, snapshot, _ = pages[4]
    assert len(seen) == len(deep_catalog - seen) == 16
    generation = snapshot["decision"]["index"]["generation"]
    with Vespa() as vespa:
        fixed = vespa.search(generation, tuple(terms(TOPIC)), limit=16)
    assert len(fixed) == 16 and {row["video_id"] for row in fixed} == seen


@pytest.mark.xfail(strict=True, reason="fixed pre-filter hit window starves deep feed pages")
def test_deep_pages_use_all_relevant_available_videos_before_general_fallback(client, deep_catalog):
    pages = list(topic_pages(client, count=9))
    assert len(pages) == 9
    displayed = set()
    for depth, ids, _, snapshot, http_ms in pages:
        raw = snapshot["decision"]["channels"]["original"]
        print(f"page={depth} videos={ids} topic_remaining={len(deep_catalog - displayed)} "
              f"hits={len(raw)} reasons={dict(Counter(hit['filter'] for hit in raw))} feed_ms={http_ms}")
        if depth <= 8:
            assert len(ids) == 4 and set(ids) <= deep_catalog
            displayed.update(ids)
        else:
            assert len(displayed) == len(deep_catalog)
            assert any(video_id.startswith("deep-coffee-") for video_id in ids)
