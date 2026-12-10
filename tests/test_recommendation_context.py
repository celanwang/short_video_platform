from datetime import datetime, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.lexical import terms
from test_events import event, send
from test_recommendation_replay import feed_catalog, submit
from test_replay import database_now


def test_long_session_keeps_the_recent_topic_and_bounded_history(client, feed_catalog, monkeypatch):
    monkeypatch.setenv("SEARCH_CONTEXT", "off")
    old_id = "observatory-" + uuid4().hex
    examples = [old_id, *(f"{old_id}-{i}" for i in range(18))]
    history_text = "远郊观星记录 " + " ".join(f"observatory{i:03}" for i in range(160))
    with connect() as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO videos (id, title, media_key, duration_ms, description, segments)
            VALUES (%s, %s, 'D.mp4', 18000, %s, %s)
            """, [(vid, "远郊观星记录", history_text,
                    Jsonb([{"id": "history-action", "start_ms": 0, "end_ms": 14_000, "text": history_text}])
                    if vid == old_id else Jsonb([])) for vid in examples])
    try:
        with connect() as conn:
            index_catalog(conn)
        old = submit(client, "search", "old-topic", query="远郊观星记录 observatory159")
        former = next(item for item in old["items"] if item["video_id"] == old_id)
        query = submit(client, "search", "recent-clip", query="地钉怎么固定帐篷")
        stake = next(item for item in query["items"] if item["video_id"] == "D")
        clock = datetime.fromisoformat(database_now()) - timedelta(minutes=3)

        def action(entry, kind, start, end, seconds):
            return event(entry, kind, from_ms=start, to_ms=end,
                         occurred_at=(clock + timedelta(seconds=seconds)).isoformat())

        first = action(former, "watch", 0, 14_000, 10)
        last = action(stake, "watch", 4_000, 14_000, 35)
        seek = action(stake, "seek", 14_000, 4_000, 36)
        assert send(client, first, last, seek, last).status_code == 204
        most_recent = submit(client, "search", "changed-topic", query="怎么做才牢靠",
                             source_entry_id=stake["entry_id"])
        body = {"source_request_id": most_recent["request_id"]}
        before = submit(client, "feed", "after-seek", **body)
        decision = replay(before["request_id"])["decision"]

        assert any(hit["video_id"] == feed_catalog["rope"] and hit["filter"] is None
                   for hit in decision["channels"]["watch"])
        assert any(hit["video_id"] in examples and hit["filter"] is None
                   for hit in decision["channels"]["watch"])
        assert decision["natural_order"][0] == feed_catalog["rope"]
        assert decision["source"]["original"] == "怎么做才牢靠"
        assert decision["candidate_limit"] == 8
        recall = decision["watch_recall"]
        assert recall["term_limit"] == 96
        assert sum(len(tokens) for tokens in recall["terms"].values()) == 96
        assert len(decision["channels"]["watch"]) <= 16
        assert set(terms("固定")).issubset(recall["terms"]["recent"])
        assert recall["terms"]["history"]
        assert recall["contributors"][0]["event_id"] == last["event_id"]
        [stake_action] = [row for row in decision["feedback"]["actions"] if row["video_id"] == "D"]
        assert (stake_action["covered_ms"], stake_action["rewatch_ms"]) == (10_000, 0)
        assert decision["feedback"]["visible_watch_event_ids"] == [first["event_id"], last["event_id"]]

        repeat = action(stake, "watch", 4_000, 10_000, 43)
        assert send(client, repeat, repeat).status_code == 204
        assert submit(client, "feed", "after-seek", **body) == before
        refreshed = submit(client, "feed", "after-playing", **body)
        updated = replay(refreshed["request_id"])["decision"]
        assert updated["watch_recall"]["terms"] == recall["terms"]
        assert updated["watch_recall"]["contributors"][0]["event_id"] == repeat["event_id"]
        [stake_action] = [row for row in updated["feedback"]["actions"] if row["video_id"] == "D"]
        assert (stake_action["covered_ms"], stake_action["rewatch_ms"]) == (10_000, 6_000)
        assert stake_action["event_ids"] == [last["event_id"], repeat["event_id"]]
        assert updated["candidates"][feed_catalog["rope"]]["scores"]["watch"] > (
            decision["candidates"][feed_catalog["rope"]]["scores"]["watch"]
        )
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (examples,))
