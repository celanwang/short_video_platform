from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest

from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay
from test_events import event, send
from test_lists import QUERY, post_list
from test_replay import database_now


@pytest.fixture
def extra_feed_videos(client):
    clips = {f"page-tent-{number}": f"松林营地搭帐篷记录 {number}" for number in range(7)}
    with connect() as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO videos (id, title, duration_ms, media_key) VALUES (%s, %s, 18000, 'D.mp4')
            """, clips.items())
    try:
        yield clips
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", (list(clips),))


def list_response(client, scene, key, **body):
    return post_list(client, scene, key, body).raise_for_status().json()


def video_ids(page):
    return [item["video_id"] for item in page["items"]]


def test_continuations_freeze_previous_page_source_and_feedback(client, extra_feed_videos):
    initial = list_response(client, "feed", "initial")
    assert initial["items"][0]["video_id"] == "A"
    origin = initial["items"][0]
    search = list_response(client, "search", "query", source_entry_id=origin["entry_id"], query=QUERY)
    root = list_response(client, "feed", "return", source_request_id=search["request_id"])
    served = list(dict.fromkeys([origin["video_id"], *video_ids(root)]))
    impression = event(root["items"][0], "impression", occurred_at=database_now())
    watch = event(origin, "watch", from_ms=35000, to_ms=44000, occurred_at=database_now())
    assert send(client, impression, watch).status_code == 204

    body = {"previous_feed_request_id": root["request_id"]}
    next_page = list_response(client, "feed", "next", **body)
    saved = replay(next_page["request_id"])
    assert saved["previous_feed_request_id"] == root["request_id"]
    assert saved["source_request_id"] == search["request_id"]
    decision = saved["decision"]
    assert decision["source"]["request_id"] == search["request_id"]
    assert decision["pagination"]["prior_video_ids"] == served
    feedback = decision["feedback"]
    assert feedback["visible_watch_event_ids"] == [watch["event_id"]]
    exposed = root["items"][0]["video_id"]
    assert feedback["seen_video_ids"] == [exposed]
    assert set(feedback["pending_video_ids"]) == set(served) - {exposed}
    assert decision["candidates"][exposed]["filter"] == "already_exposed"
    assert decision["candidates"][root["items"][1]["video_id"]]["filter"] == "already_queued"
    assert next_page["items"] and not set(video_ids(next_page)) & set(served)

    assert list_response(client, "feed", "next", **body) == next_page
    assert post_list(client, "feed", "next", {}).status_code == 409
    assert post_list(client, "feed", "new-key", body).status_code == 409
    assert post_list(client, "feed", "ambiguous", {**body, "source_request_id": search["request_id"]}).status_code == 422
    assert post_list(client, "feed", "wrong-scene", {"previous_feed_request_id": search["request_id"]}).status_code == 422
    with httpx.Client(base_url=str(client.base_url)) as other:
        assert post_list(other, "feed", "foreign", body).status_code == 404

    third = list_response(client, "feed", "third", previous_feed_request_id=next_page["request_id"])
    exhausted = list_response(client, "feed", "last", previous_feed_request_id=third["request_id"])
    assert exhausted["items"] == []
    assert list_response(client, "feed", "last", previous_feed_request_id=third["request_id"]) == exhausted
    assert post_list(client, "feed", "past-end", {"previous_feed_request_id": exhausted["request_id"]}).status_code == 422
    all_videos = [*served, *video_ids(next_page), *video_ids(third)]
    assert len(all_videos) == len(set(all_videos)) == 11


def test_concurrent_continuation_commits_one_snapshot(client, extra_feed_videos):
    initial = list_response(client, "feed", "initial")
    cookie = client.cookies[COOKIE]
    body = {"previous_feed_request_id": initial["request_id"]}
    barrier = Barrier(6)

    def request(key):
        with httpx.Client(base_url=str(client.base_url), cookies={COOKIE: cookie}) as same_session:
            barrier.wait(timeout=5)
            return post_list(same_session, "feed", key, body)

    keys = ["same"] * 3 + ["other"] * 3
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(request, keys))
    accepted = [reply.json() for reply in responses if reply.status_code == 200]
    assert sorted(reply.status_code for reply in responses) == [200] * 3 + [409] * 3
    assert accepted[0] == accepted[1] == accepted[2]
    with connect() as conn:
        rows = conn.execute("SELECT id FROM result_lists WHERE previous_feed_request_id = %s",
                            (initial["request_id"],)).fetchall()
    assert rows == [{"id": accepted[0]["request_id"]}]


def test_search_return_keeps_only_the_prefix_up_to_the_restored_entry(client, extra_feed_videos):
    initial = list_response(client, "feed", "initial")
    next_page = list_response(client, "feed", "next", previous_feed_request_id=initial["request_id"])
    kept = [*video_ids(initial), next_page["items"][0]["video_id"]]
    search = list_response(client, "search", "query", source_entry_id=next_page["items"][0]["entry_id"], query=QUERY)
    returned = list_response(client, "feed", "return", source_request_id=search["request_id"])
    saved = replay(returned["request_id"])
    assert saved["decision"]["pagination"]["prior_video_ids"] == kept
    assert not set(video_ids(returned)) & set(kept)
    assert set(video_ids(returned)) & set(video_ids(next_page)[1:])
    assert "previous_feed_request_id" not in saved


def test_legacy_feed_snapshot_can_anchor_a_continuation(client, extra_feed_videos):
    initial = list_response(client, "feed", "initial")
    request_id = initial["request_id"]
    with connect() as conn:
        conn.execute("UPDATE result_lists SET decision = decision - 'pagination' WHERE id = %s", (request_id,))

    assert list_response(client, "feed", "initial") == initial
    legacy = replay(request_id)
    assert "previous_feed_request_id" not in legacy and "pagination" not in legacy["decision"]
    next_page = list_response(client, "feed", "next", previous_feed_request_id=request_id)
    saved = replay(next_page["request_id"])
    assert saved["previous_feed_request_id"] == request_id
    assert saved["decision"]["pagination"]["prior_video_ids"] == video_ids(initial)
    assert next_page["items"] and not set(video_ids(next_page)) & set(video_ids(initial))
