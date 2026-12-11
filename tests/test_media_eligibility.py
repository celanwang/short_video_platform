"""Cross-entry playback availability checks through the real HTTP service."""

from contextlib import contextmanager
import json
from uuid import uuid4

import pytest

from short_video_platform import lists, media
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.replay import replay
from test_advertising_pages import PRICE, account_for, campaign_for, page_client, reindex
from test_lists import post_list
from test_search_media import assert_playable, get_range


ORGANIC = {"query": "装备包，不要带货"}


@contextmanager
def unavailable_kit(case, tmp_path):
    root = media_dir()
    original = root / "B.mp4"
    tag = f"unavailable-{uuid4().hex}.mp4"
    if case == "empty":
        held = tmp_path / original.name
        original.rename(held)
        try:
            original.touch()
            yield original.name
        finally:
            held.replace(original)
        return

    key = {
        "query_delimiter": f"{tag}?clip=1",
        "percent_escape": f"{tag}%20clip",
        "outside_alias": f"../{tag}",
    }[case]
    alias = root / key
    alias.symlink_to(original)
    try:
        with connect() as conn:
            conn.execute("UPDATE videos SET media_key = %s WHERE id = 'B'", (key,))
        reindex()
        yield key
    finally:
        with connect() as conn:
            conn.execute("UPDATE videos SET media_key = 'B.mp4' WHERE id = 'B'")
        alias.unlink()
        reindex()


def get_list(client, scene, key, body):
    return post_list(client, scene, key, body).raise_for_status().json()


@pytest.mark.parametrize("case,status", [
    ("empty", 416), ("query_delimiter", 404), ("percent_escape", 404), ("outside_alias", 404),
])
def test_media_eligibility_across_entries(page_client, tmp_path, case, status):
    client = page_client
    requests = (("feed", "organic-feed", {}), ("search", "organic-search", ORGANIC),
                ("search", "paid-search", {"query": PRICE}))
    earlier = get_list(client, "feed", "before-loss", {})
    assert_playable(client, next(item for item in earlier["items"] if item["video_id"] == "B"))
    earlier_trace = replay(earlier["request_id"])
    before = account_for(client)
    assert before == {"available": 300, "held": 0, "settled": 0, "pending": 0, "exposures": 0}
    with unavailable_kit(case, tmp_path) as key:
        response = get_range(client, f"/media/{key}")
        assert response.status_code == status
        assert get_list(client, "feed", "before-loss", {}) == earlier
        assert replay(earlier["request_id"]) == earlier_trace
        replies = [get_list(client, *request) for request in requests]
        frozen = [replay(reply["request_id"]) for reply in replies]
        feed, organic, paid = frozen
        for reply in replies:
            assert all(item["video_id"] != "B" and "ad" not in item for item in reply["items"])
        assert feed["decision"]["candidates"]["B"]["filter"] == "media_unavailable"
        assert organic["decision"]["status"] == "no_playable_candidates"
        assert organic["decision"]["unplayable_video_ids"] == ["B"]
        assert campaign_for(paid)["filter"] == "media_unavailable"
        assert all(row["ledger"] == [] for row in frozen)
        assert account_for(client) == before

    for request, reply, trace in zip(requests, replies, frozen):
        assert get_list(client, *request) == reply
        assert replay(reply["request_id"]) == trace
    restored = [get_list(client, scene, f"{label}-restored", body) for scene, label, body in requests]
    for index, reply in enumerate(restored):
        item = next(row for row in reply["items"] if row["video_id"] == "B")
        assert bool(item.get("ad")) == (index == 2)
        assert_playable(client, item)
    [hold] = replay(restored[-1]["request_id"])["ledger"]
    assert (hold["state"], hold["amount_cents"]) == ("reserved", 100)
    recovered = account_for(client)
    assert recovered == {"available": 200, "held": 100, "settled": 0, "pending": 1, "exposures": 0}
    print("MEDIA_SEAM " + json.dumps({
        "case": case, "range": status, "natural_feed": feed["decision"]["natural_order"],
        "natural_search": organic["decision"]["natural_order"], "paid_filter": campaign_for(paid)["filter"],
        "requests": [reply["request_id"] for reply in replies], "unavailable_account": before,
        "restored_requests": [reply["request_id"] for reply in restored], "restored_range": 206,
        "restored_account": recovered,
    }))


def test_media_removed_at_reservation_cannot_fall_back_to_the_organic_copy(page_client, tmp_path, monkeypatch):
    client = page_client
    path = media_dir() / "B.mp4"
    original = tmp_path / path.name
    authorize = lists.authorize_reservation

    def empty_before_reservation(*args):
        path.rename(original)
        path.touch()
        return authorize(*args)

    monkeypatch.setattr(lists, "authorize_reservation", empty_before_reservation)
    try:
        reply = get_list(client, "search", "changed-after-recall", {"query": "装备包"})
        assert get_range(client, "/media/B.mp4").status_code == 416
        trace = replay(reply["request_id"], compare=True)
        assert campaign_for(trace)["filter"] is None
        assert trace["decision"]["mixing"]["reservation_failures"] == {"camp-kit-cpc": "media_unavailable"}
        assert trace["decision"]["unplayable_video_ids"] == ["B"]
        assert reply["items"] == trace["decision"]["mixing"]["natural_snapshot"] == []
        assert trace["ledger"] == []
        account = account_for(client)
        assert (account["available"], account["held"], account["pending"]) == (300, 0, 0)
        print("MEDIA_RESERVATION_RECHECK " + json.dumps({
            "request_id": reply["request_id"], "range": 416, "account": account,
            "mixing": trace["decision"]["mixing"], "ledger": trace["ledger"],
        }))
    finally:
        if original.exists():
            original.replace(path)


def test_feed_and_ad_recall_check_each_shared_key_once(page_client, monkeypatch):
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, duration_ms, media_key)
            SELECT 'shared-' || n, '露营记录 ' || n, 15000, 'B.mp4'
            FROM generate_series(1, 32) n
            """)
    checked = []
    available = media.media_available

    def observe(key, *, files=None):
        checked.append(key)
        return available(key, files=files)

    monkeypatch.setattr(media, "media_available", observe)
    get_list(page_client, "feed", "shared-key-checks", {})
    assert sorted(checked) == ["A.mp4", "B.mp4", "C.mp4", "D.mp4"]
