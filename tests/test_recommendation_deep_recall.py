import json
from time import perf_counter
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform import recommendation
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.lexical import terms
from short_video_platform.search.vespa_client import IndexUnavailable, Vespa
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


def test_deep_pages_use_all_relevant_available_videos_before_general_fallback(client, deep_catalog):
    pages = list(topic_pages(client, count=10))
    assert len(pages) == 10
    displayed = set()
    for depth, ids, _, snapshot, http_ms in pages:
        decision = snapshot["decision"]
        lane = decision["retrieval"]["original"]
        remaining = deep_catalog - displayed
        scored = {video_id for video_id, candidate in decision["candidates"].items() if "scores" in candidate}
        windows = lane["windows"]
        assert windows[0]["offset"] == 0 and windows[0]["limit"] == 16
        assert lane["request_count"] <= 4 and lane["raw_hits"] <= 128
        assert decision["candidate_limit"] == 8
        assert lane["raw_hits"] == lane["eligible_videos"] + sum(lane["filters"].values())
        if depth <= 3:
            assert lane["request_count"] == 1 and lane["stop"] == "target_met"
        if depth == 5:
            assert windows[0]["filters"] == {"already_exposed": 16}
            assert windows[1]["offset"] == 16 and windows[1]["eligible_added"] >= 4
            assert lane["request_count"] == 2
        if depth == 8:
            assert lane["request_count"] >= 2 and remaining <= scored
        print("DEEP_RECALL " + json.dumps({
            "page": depth, "request_id": snapshot["request_id"],
            "previous_feed_request_id": snapshot.get("previous_feed_request_id"),
            "source_request_id": snapshot["source_request_id"], "videos": ids,
            "topic_remaining": len(remaining), "topic_in_pool": len(remaining & scored),
            "feed_ms": http_ms, **lane,
        }, ensure_ascii=False))
        if depth <= 8:
            assert len(ids) == 4 and set(ids) <= deep_catalog
            displayed.update(ids)
        else:
            assert len(displayed) == len(deep_catalog)
            assert ids and not set(ids).intersection(deep_catalog)
    assert any(video_id.startswith("deep-coffee-") for video_id in pages[-1][1])


def test_watch_backfill_counts_distinct_videos_and_keeps_pending_items_out(client, deep_catalog):
    anchor_id, repeated_id, missing_id = "deep-watch-anchor", "deep-a-segment-flood", "deep-missing-media"
    background_id = "deep-segment-background"
    extras = [anchor_id, repeated_id, missing_id, background_id]
    try:
        segments = [{"id": f"clip-{i:02}", "start_ms": 0, "end_ms": 9000, "text": TOPIC} for i in range(24)]
        background = [{"id": f"coffee-{i:02}", "start_ms": 0, "end_ms": 9000, "text": "午后咖啡手冲"}
                      for i in range(80)]
        with connect() as conn, conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO videos (id, title, duration_ms, media_key, segments) VALUES (%s, %s, 18000, %s, %s)
                """, [(anchor_id, "行走路线起点", "D.mp4", Jsonb(segments[:1])),
                      (repeated_id, TOPIC, "D.mp4", Jsonb(segments)),
                      (missing_id, TOPIC, "missing-deep-video.mp4", Jsonb(segments[:1])),
                      (background_id, "咖啡笔记", "D.mp4", Jsonb(background))])
        with connect() as conn:
            index_catalog(conn)
        source = submit(client, "search", "anchor", query="行走路线起点")
        anchor = next(item for item in source["items"] if item["video_id"] == anchor_id)
        now = database_now()
        watched = event(anchor, "watch", from_ms=0, to_ms=9000, occurred_at=now)
        assert send(client, watched, event(anchor, "impression", occurred_at=now)).status_code == 204

        initial = submit(client, "feed", "watch-only")
        decision = replay(initial["request_id"])["decision"]
        lane = decision["retrieval"]["recent_watch"]
        assert set(decision["retrieval"]) == {"recent_watch"}
        assert lane["windows"][0]["eligible_added"] == 1
        assert lane["filters"]["duplicate_video"] >= 16
        assert lane["filters"]["media_unavailable"] >= 1
        assert lane["request_count"] > 1 and lane["eligible_videos"] >= lane["target"]
        admitted = [hit["video_id"] for hit in decision["channels"]["watch"] if hit["filter"] is None]
        assert len(set(admitted)) == len(admitted)
        videos = {item["video_id"] for item in initial["items"]}
        assert len(videos) == 4 and videos <= deep_catalog | {repeated_id}
        assert repeated_id in videos

        following = submit(client, "feed", "watch-continuation", previous_feed_request_id=initial["request_id"])
        decision = replay(following["request_id"])["decision"]
        assert set(decision["feedback"]["pending_video_ids"]) == videos
        assert decision["feedback"]["visible_watch_event_ids"] == [watched["event_id"]]
        assert decision["retrieval"]["recent_watch"]["filters"]["already_queued"] >= len(videos)
        following_videos = {item["video_id"] for item in following["items"]}
        assert len(following_videos) == 4 and not following_videos.intersection(videos)
        assert following_videos <= deep_catalog

        new_topic = submit(client, "search", "recent-tarp", query="雨天怎么搭外帐")
        tarp = next(item for item in new_topic["items"] if item["video_id"] == "A")
        new_watch = event(tarp, "watch", from_ms=35000, to_ms=48000, occurred_at=database_now())
        assert send(client, new_watch).status_code == 204
        mixed = submit(client, "feed", "watch-with-history", previous_feed_request_id=following["request_id"])
        decision = replay(mixed["request_id"])["decision"]
        recent, history = (decision["retrieval"][name] for name in ("recent_watch", "history_watch"))
        assert recent["windows"][0]["limit"] == 12
        assert history["windows"][0]["limit"] == 4 and history["windows"][0]["eligible_added"] == 0
        assert history["request_count"] > 1 and history["eligible_videos"] >= 2
        assert any(hit["lane"] == "history" and hit["video_id"] in deep_catalog and hit["filter"] is None
                   for hit in decision["channels"]["watch"])
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", (extras,))


def test_backfill_error_keeps_initial_matches_and_records_degradation(client, deep_catalog, monkeypatch):
    pages = topic_pages(client, count=4)
    for _ in range(3):
        next(pages)

    search = Vespa.search

    def fail_backfill(self, *args, **kwargs):
        if kwargs.get("offset"):
            raise IndexUnavailable("test continuation outage")
        return search(self, *args, **kwargs)

    monkeypatch.setattr(Vespa, "search", fail_backfill)
    _, ids, seen, snapshot, _ = next(pages)
    assert len(ids) == 4 and set(ids) <= deep_catalog - seen
    decision = snapshot["decision"]
    assert decision["channel_failures"] == {"original": "test continuation outage"}
    lane = decision["retrieval"]["original"]
    assert lane["stop"] == "error" and lane["request_count"] == 2
    assert lane["eligible_videos"] == 4 and lane["raw_hits"] == 16


@pytest.mark.parametrize("bound", ["deadline", "window_budget"])
def test_backfill_stops_at_shared_deadline_or_window_budget(client, deep_catalog, monkeypatch, bound):
    pages = topic_pages(client, count=5)
    for _ in range(4):
        next(pages)

    search = Vespa.search
    simulated_time = [1.0]
    first_window = []

    def search_past_saturation(self, *args, **kwargs):
        offset = kwargs.get("offset")
        if not offset:
            first_window.extend(search(self, *args, **kwargs))
            if bound == "deadline":
                simulated_time[0] += 0.7
            return first_window
        return [first_window[0]] * kwargs["limit"]

    monkeypatch.setattr(recommendation, "monotonic", lambda: simulated_time[0])
    monkeypatch.setattr(Vespa, "search", search_past_saturation)
    _, ids, seen, snapshot, _ = next(pages)
    assert len(ids) == 4 and set(ids).isdisjoint(seen)
    decision = snapshot["decision"]
    lane = decision["retrieval"]["original"]
    assert lane["stop"] == bound and lane["eligible_videos"] == 0
    if bound == "deadline":
        assert lane["raw_hits"] == 16 and lane["request_count"] == 1
        assert "original" in decision["channel_failures"]
    else:
        assert lane["raw_hits"] == 128 and lane["request_count"] == 4
        assert lane["filters"] == {"already_exposed": 128}
        assert decision["channel_failures"] == {}
