from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event

from psycopg.types.json import Jsonb

from short_video_platform.db import connect
from short_video_platform.player import events
from short_video_platform.replay import replay
from test_ad_ledger import ad_entry, click
from test_events import event, send, stored_events
from test_recommendation_replay import submit
from test_replay import database_now


def at_database_time(offset=timedelta()):
    return (datetime.fromisoformat(database_now()) + offset).isoformat()


def origin(client):
    feed = submit(client, "feed", "origin")
    items = {item["video_id"]: item for item in feed["items"]}
    return feed["request_id"], items["D"], items["C"]


def follow_up(client, stake, key):
    return submit(client, "search", key, query="刚才那个怎么固定", source_entry_id=stake["entry_id"])


def context_of(search):
    return replay(search["request_id"])["decision"]["query_plan"]["context"]


def test_future_feedback_stays_out_of_the_real_search_and_feed(client):
    origin_id, stake, comparison = origin(client)
    future = at_database_time(timedelta(hours=1))
    watched = event(stake, "watch", from_ms=4000, to_ms=14000, occurred_at=future)
    seek = event(stake, "seek", from_ms=14000, to_ms=4000, occurred_at=future)
    impression = event(comparison, "impression", occurred_at=future)
    records = (watched, seek, impression)
    assert send(client, *records).status_code == 204

    search = follow_up(client, stake, "future-search")
    assert context_of(search)["status"] == "no_watched_evidence"
    assert context_of(search)["visible_watches"] == []
    feed = submit(client, "feed", "future-feed", source_request_id=search["request_id"])
    saved = replay(feed["request_id"])
    decision = saved["decision"]
    feedback = decision["feedback"]
    assert feedback["visible_watch_event_ids"] == []
    assert feedback["visible_event_ids"] == []
    assert feedback["actions"] == feedback["seen_video_ids"] == []
    assert decision["watch_recall"]["contributors"] == []
    assert decision["channels"]["watch"] == []
    assert decision["weights"]["watch"] == 0
    assert decision["advertising"]["watched_actions"] == []
    assert decision["candidates"]["C"]["filter"] != "already_exposed"
    assert saved["late_feedback_events"] == []
    assert {row["event_id"] for row in saved["clock_ahead_feedback_events"]} == {
        record["event_id"] for record in records
    }
    assert feedback["time_policy"]["client_ahead_ms"] == 250
    assert context_of(search)["time_policy"] == feedback["time_policy"]

    before_retry = stored_events(origin_id)
    assert {row["occurred_at"] for row in before_retry} == {datetime.fromisoformat(future)}
    assert send(client, *records).status_code == 204
    assert stored_events(origin_id) == before_retry
    assert submit(client, "feed", "future-feed", source_request_id=search["request_id"]) == feed
    assert replay(feed["request_id"]) == saved


def test_small_client_lead_applies_to_watch_seek_and_impression(client):
    origin_id, stake, comparison = origin(client)
    normal = event(stake, "watch", from_ms=4000, to_ms=14000,
                   occurred_at=at_database_time(timedelta(seconds=-1)))
    assert send(client, normal).status_code == 204
    base = datetime.fromisoformat(database_now())
    seek = event(stake, "seek", from_ms=14000, to_ms=4000,
                 occurred_at=(base + timedelta(milliseconds=180)).isoformat())
    watched = event(stake, "watch", from_ms=4000, to_ms=10000,
                    occurred_at=(base + timedelta(milliseconds=210)).isoformat())
    impression = event(comparison, "impression",
                       occurred_at=(base + timedelta(milliseconds=230)).isoformat())
    assert send(client, seek, watched, impression).status_code == 204
    search = follow_up(client, stake, "small-lead-search")
    feed = submit(client, "feed", "small-lead-feed", source_request_id=search["request_id"])
    saved = replay(feed["request_id"])
    decision = saved["decision"]
    feedback = decision["feedback"]
    context = context_of(search)

    assert context["status"] == "used"
    assert [watch["event_id"] for watch in context["visible_watches"]] == [
        watched["event_id"], normal["event_id"],
    ]
    assert feedback["visible_event_ids"] == [
        record["event_id"] for record in (normal, seek, watched, impression)
    ]
    [action] = feedback["actions"]
    assert (action["covered_ms"], action["rewatch_ms"]) == (10_000, 6_000)
    assert watched["event_id"] in decision["advertising"]["watched_actions"][0]["event_ids"]
    assert decision["candidates"]["C"]["filter"] == "already_exposed"
    assert saved["late_feedback_events"] == saved["clock_ahead_feedback_events"] == []
    clock_rows = {row["id"]: row for row in stored_events(origin_id)}
    for record in (seek, watched, impression):
        row = clock_rows[record["event_id"]]
        assert timedelta() < row["occurred_at"] - row["received_at"] <= timedelta(milliseconds=250)
    assert clock_rows[watched["event_id"]]["occurred_at"] > datetime.fromisoformat(context["read_at"])
    assert clock_rows[impression["event_id"]]["occurred_at"] > datetime.fromisoformat(feedback["read_at"])


def test_replay_uses_frozen_time_policy_for_a_transaction_committed_later(client, monkeypatch):
    origin_id, stake, _ = origin(client)
    inserted = Event()
    release = Event()
    original_record = events.record_event
    pending = event(stake, "watch", from_ms=4000, to_ms=10_000,
                    occurred_at=at_database_time(timedelta(milliseconds=230)))

    def hold_commit(conn, event_id, fields, version):
        result = original_record(conn, event_id, fields, version)
        if event_id == pending["event_id"]:
            inserted.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(events, "record_event", hold_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        posting = pool.submit(send, client, pending)
        try:
            assert inserted.wait(5)
            search = follow_up(client, stake, "pending-search")
            feed = submit(client, "feed", "pending-feed", source_request_id=search["request_id"])
            saved = replay(feed["request_id"])
            assert context_of(search)["status"] == "no_watched_evidence"
            assert saved["decision"]["feedback"]["visible_event_ids"] == []
            assert saved["late_feedback_events"] == saved["clock_ahead_feedback_events"] == []
        finally:
            release.set()
        assert posting.result().status_code == 204

    cutoff = datetime.fromisoformat(saved["decision"]["feedback"]["read_at"])
    [committed] = stored_events(origin_id)
    assert committed["received_at"] < cutoff < committed["occurred_at"]
    after_cutoff = event(stake, "watch", from_ms=10_000, to_ms=14_000, occurred_at=at_database_time())
    assert datetime.fromisoformat(after_cutoff["occurred_at"]) > cutoff
    assert send(client, after_cutoff).status_code == 204

    unchanged = replay(feed["request_id"])
    assert unchanged["decision"] == saved["decision"]
    assert unchanged["items"] == saved["items"]
    assert [row["event_id"] for row in unchanged["late_feedback_events"]] == [pending["event_id"]]
    assert unchanged["clock_ahead_feedback_events"] == []
    assert submit(client, "feed", "pending-feed", source_request_id=search["request_id"]) == feed
    assert follow_up(client, stake, "pending-search") == search
    assert context_of(search)["status"] == "no_watched_evidence"
    fresh_search = follow_up(client, stake, "confirmed-search")
    fresh_feed = submit(client, "feed", "confirmed-feed", source_request_id=fresh_search["request_id"])
    assert context_of(fresh_search)["status"] == "used"
    visible = replay(fresh_feed["request_id"])["decision"]["feedback"]["visible_watch_event_ids"]
    assert set(visible) == {pending["event_id"], after_cutoff["event_id"]}


def test_legacy_feedback_membership_is_kept_and_only_then_elapsed_actions_are_late(client):
    _, stake, _ = origin(client)
    future = event(stake, "watch", from_ms=4000, to_ms=10_000,
                   occurred_at=at_database_time(timedelta(hours=1)))
    assert send(client, future).status_code == 204
    search = follow_up(client, stake, "legacy-search")
    feed = submit(client, "feed", "legacy-feed", source_request_id=search["request_id"])
    request_id = feed["request_id"]
    original = replay(request_id)
    cutoff = datetime.fromisoformat(original["decision"]["feedback"]["read_at"])
    # Freeze the v4 shape, which could have adopted a future-dated row.
    legacy = {"read_at": cutoff.isoformat(), "visible_event_ids": [future["event_id"]],
              "visible_watch_event_ids": [future["event_id"]]}
    with connect() as conn:
        conn.execute("UPDATE result_lists SET decision = jsonb_set(decision, '{feedback}', %s) WHERE id = %s",
                     (Jsonb(legacy), request_id))
    late = event(stake, "watch", from_ms=10_000, to_ms=14_000,
                 occurred_at=(cutoff - timedelta(seconds=1)).isoformat())
    newer = event(stake, "watch", from_ms=10_000, to_ms=14_000, occurred_at=at_database_time())
    assert send(client, late, newer).status_code == 204

    saved = replay(request_id)
    assert saved["items"] == original["items"]
    assert saved["decision"]["feedback"] == legacy
    assert "clock_ahead_feedback_events" not in saved
    assert [row["event_id"] for row in saved["late_feedback_events"]] == [late["event_id"]]


def test_feedback_time_does_not_replace_the_paid_receipt_window(client):
    search, paid = ad_entry(client)
    future = at_database_time(timedelta(hours=1))
    impression = event(paid, "impression", occurred_at=future)
    payment = click(paid, occurred_at=future)
    assert send(client, impression, payment).status_code == 204
    trace = replay(search["request_id"])
    [billing] = trace["ledger"]
    assert billing["state"] == "settled"
    assert billing["exposure_event_id"] == impression["event_id"]
    assert billing["billing_event_id"] == payment["event_id"]
    assert billing["reserved_at"] <= billing["click_received_at"] < billing["expires_at"]
    assert billing["click_occurred_at"] > billing["expires_at"]

    feed = submit(client, "feed", "paid-impression-time", source_request_id=search["request_id"])
    saved = replay(feed["request_id"])
    assert saved["decision"]["feedback"]["seen_video_ids"] == []
    assert [row["event_id"] for row in saved["clock_ahead_feedback_events"]] == [impression["event_id"]]
