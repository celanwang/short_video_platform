"""Cross-entry playback availability checks through the real HTTP service."""

from contextlib import contextmanager
import json
from uuid import uuid4

import pytest

from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.replay import replay
from test_advertising_pages import PRICE, account_for, campaign_for, page_client, reindex
from test_lists import post_list
from test_search_media import get_range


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

    key = f"{tag}?clip=1" if case == "query_delimiter" else f"../{tag}"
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


@pytest.mark.parametrize("case,status", [("empty", 416), ("query_delimiter", 404), ("outside_alias", 404)])
def test_media_eligibility_across_entries(page_client, tmp_path, case, status):
    client = page_client
    requests = (("feed", "organic-feed", {}), ("search", "organic-search", ORGANIC),
                ("search", "paid-search", {"query": PRICE}))
    with unavailable_kit(case, tmp_path) as key:
        response = get_range(client, f"/media/{key}")
        assert response.status_code == status
        replies = [get_list(client, *request) for request in requests]
        feed, organic, paid = (replay(reply["request_id"]) for reply in replies)
        assert "B" in feed["decision"]["natural_order"]
        assert "B" not in organic["decision"]["natural_order"]
        assert organic["decision"]["unplayable_video_ids"] == ["B"]
        assert campaign_for(paid)["filter"] is None
        [hold] = paid["ledger"]
        assert (hold["state"], hold["amount_cents"]) == ("reserved", 100)
        assert get_range(client, paid["items"][0]["play_url"]).status_code == status
        print("MEDIA_SEAM " + json.dumps({
            "case": case, "range": status, "natural_feed": feed["decision"]["natural_order"],
            "natural_search": organic["decision"]["natural_order"], "paid": paid["items"][0]["video_id"],
            "requests": [reply["request_id"] for reply in replies], "account": account_for(client),
        }))
