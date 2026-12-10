"""Multi-page advertising checks through Uvicorn, PostgreSQL and Vespa."""

import json
from uuid import uuid4

import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.ad_ledger import budget_available, campaign_usage
from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send, stored_events
from test_lists import post_list
from test_replay import database_now


KIT = "camp-kit-cpc"
PRICE = "山径营地装备包多少钱"


@pytest.fixture
def page_client(client, monkeypatch):
    namespace = "ad-pages-" + uuid4().hex
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_CONTEXT", "source")
        initialize()
        try:
            reindex()
            yield client
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def reindex():
    with connect() as conn:
        index_catalog(conn)


def add_tail():
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, description)
            SELECT 'tail-' || n, '沿湖步道片段' || n, 'C.mp4', 22000, '湖岸、灌木和碎石小路'
            FROM generate_series(1, 8) n
            """)
    reindex()


def show_kit(visible):
    with connect() as conn:
        conn.execute("UPDATE videos SET is_visible = %s WHERE id = 'B'", (visible,))


def feed(client, key, **body):
    return post_list(client, "feed", key, body).raise_for_status().json()


def start_on_a(client):
    initial = feed(client, "initial")
    origin = next(item for item in initial["items"] if item["video_id"] == "A")
    assert send(client, event(origin, "impression", occurred_at=database_now()),
                event(origin, "watch", from_ms=35000, to_ms=48000, occurred_at=database_now())).status_code == 204
    return origin


def search(client, query, origin):
    return post_list(client, "search", "search", {
        "query": query, "source_entry_id": origin["entry_id"],
    }).raise_for_status().json()


def continuation(client, previous, key):
    return feed(client, key, previous_feed_request_id=previous["request_id"])


def browser_prefetch(client, item):
    response = client.get(item["play_url"], headers={"Range": "bytes=0-15"}).raise_for_status()
    assert response.status_code == 206 and response.content[4:8] == b"ftyp"


def campaign_for(trace, campaign_id=KIT):
    return next(candidate for candidate in trace["decision"]["advertising"]["candidates"]
                if candidate["campaign"]["campaign_id"] == campaign_id)


def account_for(client, campaign_id=KIT):
    session = client.cookies[COOKIE].split(".")[0]
    with connect() as conn:
        at = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        account = campaign_usage(conn, session, at, campaign_id)[campaign_id]
        campaign = conn.execute("SELECT budget_cents FROM ad_campaigns WHERE campaign_id = %s",
                                (campaign_id,)).fetchone()
    return {
        "available": budget_available(campaign, account), "held": account["active_reserved_cents"],
        "settled": account["settled_cents"], "pending": account["pending_count"],
        "exposures": account["exposure_count"],
    }


def replay_page(page, source, previous):
    trace = replay(page["request_id"], compare=True)
    assert trace["previous_feed_request_id"] == previous["request_id"]
    assert trace["source_request_id"] == source["request_id"]
    comparison = trace["decision"]["mixing"]
    assert comparison["natural_snapshot"]
    assert trace["strategy_comparison"]["strategies"]["page_value"]["page"] == comparison["selected"]
    assert [(item["video_id"], item["start_ms"]) for item in comparison["selected"]["items"]] == [
        (item["video_id"], item["start_ms"]) for item in page["items"]
    ]
    return trace


def test_camping_search_return_and_rope_watch_continue_without_ads(page_client):
    client = page_client
    origin = start_on_a(client)
    add_tail()
    found = search(client, "地钉怎么固定", origin)
    assert any(item["video_id"] == "D" and "ad" not in item for item in found["items"])
    prior = feed(client, "return", source_request_id=found["request_id"])
    rope = next(item for item in prior["items"] if item["video_id"] == "D")
    assert send(client, event(rope, "impression", occurred_at=database_now()),
                event(rope, "watch", from_ms=4000, to_ms=14000, occurred_at=database_now())).status_code == 204

    page = continuation(client, prior, "next")
    trace = replay_page(page, found, prior)
    assert page["items"] and all("ad" not in item for item in page["items"])
    assert {item["video_id"] for item in page["items"]}.isdisjoint({"A", "D"})
    feedback = trace["decision"]["feedback"]
    assert {"A", "D"} <= set(feedback["seen_video_ids"])
    assert any(action["video_id"] == "D" and action["covered_ms"] == 10000 for action in feedback["actions"])
    assert all(replay(reply["request_id"])["ledger"] == [] for reply in (found, prior, page))


@pytest.mark.parametrize("exposed", [False, True], ids=["prefetch-only", "confirmed-organic-exposure"])
def test_queued_or_exposed_natural_kit_is_not_promoted_on_the_next_page(page_client, exposed):
    client = page_client
    with connect() as conn:
        conn.execute("UPDATE ad_campaigns SET enabled = false WHERE campaign_id = %s", (KIT,))
    origin = start_on_a(client)
    found = search(client, PRICE, origin)
    prior = feed(client, "return", source_request_id=found["request_id"])
    organic = next(item for item in prior["items"] if item["video_id"] == "B")
    assert "ad" not in organic
    browser_prefetch(client, organic)
    assert stored_events(prior["request_id"]) == []
    if exposed:
        assert send(client, event(organic, "impression", occurred_at=database_now())).status_code == 204
    before = account_for(client)
    with connect() as conn:
        conn.execute("UPDATE ad_campaigns SET enabled = true WHERE campaign_id = %s", (KIT,))
    add_tail()

    page = continuation(client, prior, "next")
    trace = replay_page(page, found, prior)
    feedback = trace["decision"]["feedback"]
    print("AD_PAGE_IDENTITY " + json.dumps({
        "exposed": exposed, "previous": prior["request_id"], "page": page["request_id"],
        "seen_b": "B" in feedback["seen_video_ids"], "queued_b": "B" in feedback["pending_video_ids"],
        "b_filter": campaign_for(trace)["filter"],
        "b_on_page": any(item["video_id"] == "B" for item in page["items"]),
        "reservations": len(trace["ledger"]),
    }))
    assert all(item["video_id"] != "B" and "ad" not in item for item in page["items"])
    assert ("B" in feedback["seen_video_ids"]) is exposed
    assert ("B" in feedback["pending_video_ids"]) is not exposed
    assert campaign_for(trace)["filter"] == ("already_exposed" if exposed else "already_queued")
    assert trace["ledger"] == [] and account_for(client) == before


@pytest.mark.parametrize("budget,cap,reason", [(100, 2, "insufficient_budget"), (300, 1, "frequency_cap")])
def test_next_page_rechecks_budget_and_pending_frequency_without_impression(page_client, budget, cap, reason):
    client = page_client
    origin = start_on_a(client)
    with connect() as conn:
        conn.execute("UPDATE ad_campaigns SET budget_cents = %s, frequency_cap = %s WHERE campaign_id = %s",
                     (budget, cap, KIT))
    found = search(client, PRICE, origin)
    [paid] = [item for item in found["items"] if item.get("ad")]
    assert paid["video_id"] == "B"
    browser_prefetch(client, paid)
    assert stored_events(found["request_id"]) == []
    show_kit(False)
    add_tail()
    prior = feed(client, "return", source_request_id=found["request_id"])
    assert all(item["video_id"] != "B" for item in prior["items"])
    show_kit(True)
    before = account_for(client)
    assert before == {"available": budget - 100, "held": 100, "settled": 0, "pending": 1, "exposures": 0}

    page = continuation(client, prior, "next")
    trace = replay_page(page, found, prior)
    assert all("ad" not in item for item in page["items"])
    assert "B" not in trace["decision"]["feedback"]["seen_video_ids"]
    assert campaign_for(trace)["filter"] == reason
    assert trace["ledger"] == [] and account_for(client) == before
