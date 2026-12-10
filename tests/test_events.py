from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest

from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay
from test_lists import QUERY, post_list


def event(entry, kind, **extras):
    return {
        "event_id": uuid4().hex, "entry_id": entry["entry_id"], "type": kind,
        "occurred_at": "2026-12-09T02:01:13Z", **extras,
    }


def send(client, *events):
    return client.post("/events", json={"events": events})


def stored_events(request_id):
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM player_events WHERE request_id = %s ORDER BY received_at, id",
            (request_id,),
        ).fetchall()


def test_intervals_retry_exposure_and_committed_recommendation(client):
    initial = post_list(client, "feed", "first", {}).raise_for_status().json()
    current = initial["items"][0]
    search = post_list(client, "search", "lookup", {
        "query": QUERY, "source_entry_id": current["entry_id"],
    }).raise_for_status().json()
    request_id = search["request_id"]
    entry = search["items"][0]
    impression = event(entry, "impression")
    duplicate_impression = event(entry, "impression")
    watch = event(entry, "watch", from_ms=35_000, to_ms=48_000)
    seek = event(entry, "seek", from_ms=48_000, to_ms=35_000)
    assert send(client, impression, watch, seek, duplicate_impression).status_code == 204
    original = stored_events(request_id)
    assert send(client, seek, watch, impression, duplicate_impression).status_code == 204
    assert stored_events(request_id) == original
    assert [(row["type"], row["from_ms"], row["to_ms"]) for row in original] == [
        ("impression", None, None), ("watch", 35_000, 48_000), ("seek", 48_000, 35_000),
    ]
    assert original[0]["exposure_version"] == "visible-v1"
    assert send(client, event(entry, "seek", from_ms=48_000, to_ms=35_000)).status_code == 204
    assert len(stored_events(request_id)) == 4

    refreshed = post_list(client, "feed", "after-search", {
        "source_request_id": request_id,
    }).raise_for_status().json()
    assert all(item["video_id"] != "A" for item in refreshed["items"])
    decision = replay(refreshed["request_id"])["decision"]
    assert decision["feedback"]["visible_watch_event_ids"] == [watch["event_id"]]
    [action] = decision["feedback"]["actions"]
    assert action["covered_ms"] == 13_000 and action["rewatch_ms"] == 0


@pytest.mark.parametrize("kind,extras,status", [
    ("watch", {"from_ms": 35_000, "to_ms": 60_001}, 422),
    ("watch", {"from_ms": 48_000, "to_ms": 35_000}, 422),
    ("watch", {"from_ms": 35_000, "to_ms": 35_000}, 422),
    ("watch", {"from_ms": -1, "to_ms": 35_000}, 422),
    ("watch", {"from_ms": 35_000, "to_ms": "48000"}, 422),
    ("seek", {"from_ms": 35_000}, 422),
    ("ended", {"from_ms": 35_000}, 422),
    ("impression", {"ad_token": "fake"}, 422),
    ("ad_click", {"ad_token": "fake"}, 403),
])
def test_invalid_event_rejects_entire_batch(client, kind, extras, status):
    initial = post_list(client, "feed", "first", {}).raise_for_status().json()
    entry = initial["items"][0]
    assert send(client, event(entry, "watch", from_ms=0, to_ms=60_000),
                event(entry, kind, **extras)).status_code == status
    assert stored_events(initial["request_id"]) == []


def test_ad_token_attribution_and_rejection_after_previous_insert(client):
    query = {"query": "装备包多少钱"}
    initial = post_list(client, "search", "first", query).raise_for_status().json()
    another_list = post_list(client, "search", "another", query).raise_for_status().json()
    organic = post_list(client, "feed", "organic", {}).raise_for_status().json()
    [ad] = initial["items"]
    natural = organic["items"][0]
    token = ad["ad"]["token"]
    wrong_entry = another_list["items"][0]
    natural_watch = event(natural, "watch", from_ms=0, to_ms=60_000)
    for invalid in (event(ad, "ad_click", ad_token="非有效令牌"),
                    event(wrong_entry, "ad_click", ad_token=token),
                    event(natural, "ad_click", ad_token=token)):
        assert send(client, natural_watch, invalid).status_code == 403
    click = event(ad, "ad_click", ad_token=token)
    assert send(client, click, click).status_code == 204
    assert send(client, natural_watch, {**click, "occurred_at": "2026-12-09T02:01:14Z"}
                ).status_code == 409
    assert [row["id"] for row in stored_events(initial["request_id"])] == [click["event_id"]]
    assert send(client, natural_watch, event(natural, "ended")).status_code == 204


def test_same_video_can_be_organic_or_sponsored_with_distinct_entries(client):
    query = {"query": "装备包多少钱"}
    first = post_list(client, "search", "kit-search", query).raise_for_status().json()
    second = post_list(client, "feed", "organic", {}).raise_for_status().json()
    [sponsored] = first["items"]
    organic = next(item for item in second["items"] if item["video_id"] == "B")
    assert sponsored["video_id"] == organic["video_id"] == "B"
    assert sponsored["play_url"] == organic["play_url"]
    assert sponsored["entry_id"] != organic["entry_id"]
    assert sponsored["ad"]["creative_id"] == "camp-kit"
    assert sponsored["ad"]["campaign_id"] == "camp-kit-cpc"
    assert "ad" not in organic
    assert post_list(client, "search", "kit-search", query).json() == first

    token = sponsored["ad"]["token"]
    assert send(client, event(organic, "ad_click", ad_token=token)).status_code == 403
    assert stored_events(first["request_id"]) == stored_events(second["request_id"]) == []

    watch = event(organic, "watch", from_ms=0, to_ms=1_000)
    click = event(sponsored, "ad_click", ad_token=token)
    assert send(client, watch, click).status_code == 204
    assert [row["type"] for row in stored_events(first["request_id"])] == ["ad_click"]
    assert [row["type"] for row in stored_events(second["request_id"])] == ["watch"]


def test_session_and_position_checks_reject_whole_batch(client):
    initial = post_list(client, "feed", "first", {}).raise_for_status().json()
    entry = initial["items"][0]
    with httpx.Client(base_url=str(client.base_url)) as other:
        assert send(other, event(entry, "impression")).status_code == 401
        other.get("/").raise_for_status()
        assert send(other, event(entry, "impression")).status_code == 404
    wrong_position = {**entry, "entry_id": initial["request_id"] + ":5"}
    assert send(client, event(entry, "impression"),
                event(wrong_position, "impression")).status_code == 404
    assert stored_events(initial["request_id"]) == []


def test_concurrent_retries_confirm_one_event(client):
    initial = post_list(client, "feed", "first", {}).raise_for_status().json()
    impression = event(initial["items"][0], "impression")
    cookie = client.cookies[COOKIE]

    def report(_):
        with httpx.Client(base_url=str(client.base_url), cookies={COOKIE: cookie}) as peer:
            return send(peer, impression).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(report, range(8))) == [204] * 8
    assert len(stored_events(initial["request_id"])) == 1
