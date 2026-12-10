from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event

from test_events import event, send
from test_lists import QUERY, post_list
from short_video_platform import lists
from short_video_platform.player import events
from short_video_platform.db import connect
from short_video_platform.replay import replay


def database_now():
    # Replay compares client timestamps against PostgreSQL's clock. Keep the
    # synthetic timestamps on that clock even when Docker and the host drift.
    with connect() as conn:
        return conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].isoformat()


def test_replay_uses_the_feedback_visible_during_recommendation(client, monkeypatch):
    search = post_list(client, "search", "search", {"query": QUERY}).raise_for_status().json()
    feed_body = {"source_request_id": search["request_id"]}
    entry = search["items"][0]
    occurred_at = database_now()
    pending = event(entry, "watch", from_ms=35_000, to_ms=43_000, occurred_at=occurred_at)
    between_read_and_save = event(entry, "watch", from_ms=43_000, to_ms=48_000,
                                  occurred_at=occurred_at)
    inserted = Event()
    allow_commit = Event()
    read = Event()
    allow_save = Event()
    record_event, recommend = events.record_event, lists.recommend

    def pause_before_event_commit(conn, event_id, fields, version):
        record_event(conn, event_id, fields, version)
        if event_id == pending["event_id"]:
            inserted.set()
            assert allow_commit.wait(5)

    def pause_after_feedback_read(*args):
        result = recommend(*args)
        read.set()
        assert allow_save.wait(5)
        return result

    monkeypatch.setattr(events, "record_event", pause_before_event_commit)
    monkeypatch.setattr(lists, "recommend", pause_after_feedback_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        committing = pool.submit(send, client, pending)
        try:
            assert inserted.wait(5)
            returning = pool.submit(post_list, client, "feed", "before", feed_body)
            assert read.wait(5)
            allow_commit.set()
            assert committing.result().status_code == 204
            assert send(client, between_read_and_save).status_code == 204
            subsequent_action = event(entry, "watch", from_ms=48_000, to_ms=50_000,
                                      occurred_at=database_now())
            assert send(client, subsequent_action).status_code == 204
        finally:
            allow_commit.set()
            allow_save.set()
        first = returning.result().raise_for_status().json()

    first_replay = replay(first["request_id"])
    assert first_replay["decision"]["rule"] == "session_content"
    feedback = first_replay["decision"]["feedback"]
    assert feedback["visible_watch_event_ids"] == []
    assert first_replay["decision"]["weights"]["watch"] == 0
    first_read = datetime.fromisoformat(feedback["read_at"])
    late_pending, late_between = first_replay["late_feedback_events"]
    assert late_pending["event_id"] == pending["event_id"]
    assert late_between["event_id"] == between_read_and_save["event_id"]
    assert late_pending["received_at"] < first_read < late_between["received_at"]
    assert late_between["received_at"] < first_replay["created_at"]

    second = post_list(client, "feed", "after", feed_body).raise_for_status().json()
    second_replay = replay(second["request_id"])
    decision = second_replay["decision"]
    assert decision["feedback"]["visible_watch_event_ids"] == [
        pending["event_id"], between_read_and_save["event_id"], subsequent_action["event_id"],
    ]
    assert decision["feedback"]["actions"][0]["covered_ms"] == 13_000
    assert decision["weights"]["watch"] == 0.30
    assert second_replay["late_feedback_events"] == []
    assert post_list(client, "feed", "before", feed_body).raise_for_status().json() == first
    assert replay(first["request_id"]) == first_replay


def test_replay_still_reads_legacy_search_return(client):
    search = post_list(client, "search", "search", {"query": QUERY}).raise_for_status().json()
    feed = post_list(client, "feed", "legacy", {
        "source_request_id": search["request_id"],
    }).raise_for_status().json()
    request_id = feed["request_id"]
    with connect() as conn:
        conn.execute("""
            UPDATE result_lists SET decision = '{"rule":"search_return_default"}' WHERE id = %s
            """, (request_id,))
    seek = event(search["items"][0], "seek", from_ms=48_000, to_ms=35_000)
    assert send(client, seek).status_code == 204

    saved = replay(request_id)
    assert saved["decision"]["rule"] == "search_return_default"
    assert [item["entry_id"] for item in saved["items"]] == [item["entry_id"] for item in feed["items"]]
    assert [row["event_id"] for row in saved["late_rewatch_events"]] == [seek["event_id"]]
