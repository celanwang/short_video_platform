from contextlib import contextmanager
import os

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from test_events import event, send
from test_lists import post_list


@contextmanager
def campaign_change(update, restore):
    with connect() as conn:
        conn.execute(f"UPDATE ad_campaigns SET {update} WHERE campaign_id = 'camp-kit-cpc'")
    try:
        yield
    finally:
        with connect() as conn:
            conn.execute(f"UPDATE ad_campaigns SET {restore} WHERE campaign_id = 'camp-kit-cpc'")


def fetch(client, key, query, **body):
    return post_list(client, "search", key, {"query": query, **body}).raise_for_status().json()


@pytest.mark.parametrize("enabled,query,natural,paid", [
    (False, "装备包", True, False),
    (True, "装备包多少钱", False, True),
    (True, "装备包", True, True),
    (False, "装备包多少钱", False, False),
])
def test_organic_and_paid_eligibility_independently(client, enabled, query, natural, paid):
    with campaign_change(f"enabled = {str(enabled).lower()}", "enabled = true"):
        reply = fetch(client, "eligibility", query)

    decision = replay(reply["request_id"])["decision"]
    assert ("B" in decision["natural_order"]) is natural
    [campaign] = decision["advertising"]["candidates"]
    assert (campaign["filter"] is None) is paid
    entries = [item for item in reply["items"] if item["video_id"] == "B"]
    assert len(entries) == int(natural or paid)
    if paid and not natural:
        assert entries[0]["ad"]["campaign_id"] == "camp-kit-cpc"
    if entries and "ad" in entries[0]:
        assert entries[0]["ad"]["creative_id"] == "camp-kit"
        assert send(client, event(entries[0], "ad_click", ad_token=entries[0]["ad"]["token"])).status_code == 204
    elif entries:
        assert send(client, event(entries[0], "ad_click", ad_token="invalid")).status_code == 403


@pytest.mark.parametrize("update,restore,reason", [
    ("scenes = ARRAY['feed']", "scenes = ARRAY['search','feed']", "wrong_scene"),
    ("starts_at = now() + interval '1 day'", "starts_at = NULL", "outside_schedule"),
    ("ends_at = now() - interval '1 day'", "ends_at = NULL", "outside_schedule"),
    ("budget_cents = 0", "budget_cents = 300", "insufficient_budget"),
    ("price_cents = 12345", "price_cents = 19900", "unverified_price"),
])
def test_campaign_conditions(client, update, restore, reason):
    with campaign_change(update, restore):
        reply = fetch(client, "ineligible", "装备包多少钱")
    assert reply["items"] == []
    [candidate] = replay(reply["request_id"])["decision"]["advertising"]["candidates"]
    assert candidate["filter"] == reason


@pytest.mark.parametrize("query,reason", [
    ("海风装备包多少钱", "unverified_product"),
    ("装备包多少钱，不要带货", "ad_refused"),
    ("地钉怎么固定", "unverified_action"),
    ("装备包多少钱，十秒以内", "duration_limit"),
])
def test_explicit_intent_cannot_be_replaced_by_campaign_keywords(client, query, reason):
    reply = fetch(client, "wrong-intent", query)
    assert not any(item.get("ad") for item in reply["items"])
    [candidate] = replay(reply["request_id"])["decision"]["advertising"]["candidates"]
    assert candidate["filter"] == reason


def test_ad_recall_timeout_leaves_natural_search_available(client):
    with connect() as conn:
        conn.execute("LOCK TABLE ad_campaigns IN ACCESS EXCLUSIVE MODE")
        reply = fetch(client, "recall-timeout", "雨天怎么搭外帐")
    assert [(item["video_id"], item["start_ms"]) for item in reply["items"]] == [("A", 35000)]
    assert replay(reply["request_id"])["decision"]["advertising"]["degradation"] == "recall_timeout"


@pytest.mark.parametrize("live", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(os.environ.get("SEARCH_TEST_BAILIAN") != "1",
                                                reason="optional live Bailian service")),
], ids=["stub", "bailian"])
def test_grounded_rewrite_adds_paid_candidate_and_watch_counts_once(client, monkeypatch, live):
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    if live:
        assert os.environ.get("DASHSCOPE_API_KEY")
        monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
    else:
        monkeypatch.setenv("SEARCH_REWRITE_URL", "http://stub.invalid")
        monkeypatch.setattr("short_video_platform.search.context.model_request", lambda *a, **kw: {
            "query": "装备包", "version": "qwen-test",
        })
    feed = post_list(client, "feed", "origin", {}).raise_for_status().json()
    origin = next(item for item in feed["items"] if item["video_id"] == "B")
    watch = event(origin, "watch", from_ms=0, to_ms=8000)
    assert send(client, watch, watch, event(origin, "watch", from_ms=4000, to_ms=10000)).status_code == 204
    search = fetch(client, "follow-up", "刚才那个怎么打包", source_entry_id=origin["entry_id"])
    snapshot = replay(search["request_id"])["decision"]["advertising"]
    assert snapshot["query_plan"]["rewrite"]["status"] == "used"
    [candidate] = snapshot["candidates"]
    assert candidate["channels"]["original"] == candidate["channels"]["watch"] == []
    assert candidate["channels"]["rewrite"]
    assert candidate["filter"] is None
    if live:
        assert snapshot["query_plan"]["rewrite"]["provider"] == "dashscope"
        print("Paid recall from Bailian", candidate["channels"]["rewrite"])
    assert candidate["evidence"]["method"] == "documented_action"
    assert candidate["evidence"]["segment_id"] == "pack"
    follow = post_list(client, "feed", "resume", {"source_request_id": search["request_id"]}).raise_for_status().json()
    fresh = replay(follow["request_id"])["decision"]["advertising"]
    assert fresh["source"]["request_id"] == search["request_id"]
    [seen] = fresh["watched_actions"]
    assert seen["video_id"] == "B" and seen["covered_ms"] == 10000
    assert watch["event_id"] in seen["event_ids"]
    assert len(seen["event_ids"]) == 2


@pytest.mark.parametrize("visible,media,expected_filter", [
    (False, "B.mp4", "hidden"),
    (True, "does-not-exist.mp4", "media_unavailable"),
    (True, "B.mp4", None),
])
def test_paid_material_validates_action_and_preserves_verified_start(client, visible, media, expected_filter):
    video = "paid-action-fixture"
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, is_visible, segments)
            VALUES (%s, '山径营地装备包', %s, 15000, %s, %s)
            """, (video, media, visible, Jsonb([
                {"id": "attach-rope", "start_ms": 6000, "end_ms": 12000,
                 "text": "固定风绳", "action": "把风绳挂到地钉并拉紧"},
            ])))
        conn.execute("INSERT INTO ad_product_media VALUES ('camp-kit', %s)", (video,))
    try:
        with campaign_change("video_id = 'paid-action-fixture'", "video_id = 'B'"):
            reply = fetch(client, "action-proof", "营绳怎么固定")
        [candidate] = replay(reply["request_id"])["decision"]["advertising"]["candidates"]
        assert candidate["filter"] == expected_filter
        paid = [item for item in reply["items"] if item.get("ad")]
        if expected_filter is None:
            assert candidate["evidence"]["segment_id"] == "attach-rope"
            assert [(item["video_id"], item["start_ms"]) for item in paid] == [(video, 6000)]
        else:
            assert paid == []
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM ad_product_media WHERE video_id = %s", (video,))
            conn.execute("DELETE FROM videos WHERE id = %s", (video,))
