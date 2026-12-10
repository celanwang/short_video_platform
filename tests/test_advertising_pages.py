"""Multi-page advertising checks through Uvicorn, PostgreSQL and Vespa."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.ad_ledger import budget_available, campaign_usage
from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_ad_ledger import click
from test_events import event, send, stored_events
from test_lists import post_list
from test_replay import database_now


KIT = "camp-kit-cpc"
EARLIER_CAMPAIGN = "camp-kit-earlier-page"
EARLIER_VIDEO = "kit-earlier-page"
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


def seed_earlier_campaign():
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, '山径营地装备包同款报价', 'C.mp4', 22000, %s)
            """, (EARLIER_VIDEO, Jsonb([
                {"id": "price", "start_ms": 4000, "end_ms": 16000, "text": "山径营地装备包售价 199 元"},
            ])))
        conn.execute("INSERT INTO ad_product_media (product_id, video_id) VALUES ('camp-kit', %s)",
                     (EARLIER_VIDEO,))
        conn.execute("""
            INSERT INTO ad_campaigns (
                campaign_id, creative_id, video_id, product_name, creative_text, product_aliases, keywords,
                landing_url, price_cents, price_source, scenes, bid_cents, budget_cents,
                frequency_cap, frequency_window_seconds, product_id, advertiser_id
            )
            SELECT %s, 'kit-earlier-creative', %s, product_name, creative_text, product_aliases, keywords,
                   landing_url, price_cents, price_source, ARRAY['feed'], 130, 300,
                   frequency_cap, frequency_window_seconds, product_id, advertiser_id
            FROM ad_campaigns WHERE campaign_id = %s
            """, (EARLIER_CAMPAIGN, EARLIER_VIDEO, KIT))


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
    print("AD_FEED_NO_AD " + json.dumps({
        "source": found["request_id"], "previous": prior["request_id"], "continued": page["request_id"],
        "seen": feedback["seen_video_ids"], "following_videos": [item["video_id"] for item in page["items"]],
        "ledger": trace["ledger"],
    }))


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
    print("AD_PAGE_CAPACITY " + json.dumps({
        "page": page["request_id"], "b_filter": reason, "account": before, "ledger": trace["ledger"],
    }))


def read_committed_continuation(session, key):
    with connect() as conn:
        return conn.execute("""
            SELECT l.id, l.previous_feed_request_id, l.items,
                   ARRAY(SELECT a.position FROM ad_ledger a WHERE a.request_id = l.id ORDER BY a.position)
                       AS reservation_positions
            FROM result_lists l
            WHERE l.session_id = %s AND l.scene = 'feed' AND l.idempotency_key = %s
            """, (session, key)).fetchone()


def discard_committed_response(client, previous, *, concurrent):
    key = "price-next"
    body = {"previous_feed_request_id": previous["request_id"]}
    headers = {"Idempotency-Key": key}
    cookie = client.cookies[COOKIE]
    session = cookie.split(".")[0]
    assert read_committed_continuation(session, key) is None

    def discard(peer):
        with peer.stream("POST", "/feed", headers=headers, json=body) as response:
            assert response.status_code == 200
            saved = read_committed_continuation(session, key)
            assert saved["previous_feed_request_id"] == previous["request_id"]
            assert len(saved["reservation_positions"]) == 1
            # Closing the stream discards the response body after the database commit.
            return saved

    if concurrent:
        barrier = Barrier(2)

        def submit(operation):
            with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}, timeout=6) as peer:
                barrier.wait(timeout=4)
                return operation(peer)

        def read(peer):
            return continuation(peer, previous, key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            lost = pool.submit(submit, discard)
            other = pool.submit(submit, read)
            saved = lost.result(timeout=8)
            raced_reply = other.result(timeout=8)
    else:
        saved = discard(client)
        raced_reply = None

    retry = continuation(client, previous, key)
    if raced_reply is not None:
        assert retry == raced_reply
    assert retry["request_id"] == saved["id"]
    [position] = saved["reservation_positions"]
    assert retry["items"][position - 1]["entry_id"] == saved["items"][position - 1]["entry_id"]
    assert retry["items"][position - 1]["ad"]["token"] == saved["items"][position - 1]["ad"]["token"]
    with connect() as conn:
        children = conn.execute("""
            SELECT id FROM result_lists WHERE previous_feed_request_id = %s
            """, (previous["request_id"],)).fetchall()
    assert children == [{"id": retry["request_id"]}]
    return retry


@pytest.mark.parametrize("concurrent", [False, True], ids=["dropped-response", "concurrent-first-delivery"])
def test_price_continuation_retries_keep_one_paid_entry_and_one_reservation(page_client, concurrent):
    client = page_client
    show_kit(False)
    origin = start_on_a(client)
    seed_earlier_campaign()
    add_tail()
    source = search(client, PRICE, origin)
    assert all("ad" not in item for item in source["items"])
    prior = feed(client, "price-return", source_request_id=source["request_id"])
    [earlier_ad] = [item for item in prior["items"] if item.get("ad")]
    assert earlier_ad["video_id"] == EARLIER_VIDEO
    assert all(item["video_id"] != "B" for item in prior["items"])
    browser_prefetch(client, earlier_ad)
    assert stored_events(prior["request_id"]) == []
    assert account_for(client, EARLIER_CAMPAIGN) == {
        "available": 170, "held": 130, "settled": 0, "pending": 1, "exposures": 0,
    }
    old_impression = event(earlier_ad, "impression", occurred_at=database_now())
    old_payment = click(earlier_ad, occurred_at=database_now())
    assert send(client, old_impression, old_payment).status_code == 204
    earlier_rows = replay(prior["request_id"])["ledger"]
    [earlier] = earlier_rows
    assert (earlier["campaign_id"], earlier["state"], earlier["amount_cents"]) == (EARLIER_CAMPAIGN, "settled", 130)

    show_kit(True)
    reindex()
    before = account_for(client)
    assert before == {"available": 300, "held": 0, "settled": 0, "pending": 0, "exposures": 0}
    page = discard_committed_response(client, prior, concurrent=concurrent)
    sent = replay_page(page, source, prior)
    [paid] = [item for item in page["items"] if item.get("ad")]
    assert paid["video_id"] == "B" and paid["ad"]["campaign_id"] == KIT
    assert {item["video_id"] for item in page["items"]}.isdisjoint(item["video_id"] for item in prior["items"])
    assert "B" not in sent["decision"]["feedback"]["seen_video_ids"]
    assert "B" not in sent["decision"]["feedback"]["pending_video_ids"]
    candidate = campaign_for(sent)
    assert candidate["filter"] is None and candidate["evidence"]["verified_offer"]["amount_cents"] == 19900
    [reservation] = sent["ledger"]
    assert (reservation["entry_id"], reservation["campaign_id"], reservation["state"],
            reservation["amount_cents"]) == (paid["entry_id"], KIT, "reserved", 100)
    assert reservation["exposure_event_id"] is None and reservation["billing_event_id"] is None
    browser_prefetch(client, paid)
    assert stored_events(page["request_id"]) == []
    held = account_for(client)
    assert held == {"available": 200, "held": 100, "settled": 0, "pending": 1, "exposures": 0}
    assert replay(prior["request_id"])["ledger"] == earlier_rows
    assert post_list(client, "feed", "price-next", {"previous_feed_request_id": page["request_id"]}).status_code == 409
    assert account_for(client) == held

    impression = event(paid, "impression", occurred_at=database_now())
    payment = click(paid, occurred_at=database_now())
    assert send(client, impression, payment).status_code == 204
    assert send(client, impression, payment).status_code == 204
    assert send(client, click(paid, occurred_at=database_now())).status_code == 204
    [settlement] = replay(page["request_id"])["ledger"]
    assert settlement["state"] == "settled" and settlement["billing_event_id"] == payment["event_id"]
    assert settlement["exposure_event_id"] == impression["event_id"]
    assert [row["type"] for row in stored_events(page["request_id"])].count("ad_click") == 2
    settled = account_for(client)
    assert settled == {"available": 200, "held": 0, "settled": 100, "pending": 0, "exposures": 1}

    following = continuation(client, page, "after-kit")
    following_trace = replay_page(following, source, page)
    assert following["items"] and all("ad" not in item for item in following["items"])
    assert {item["video_id"] for item in following["items"]}.isdisjoint({"B", EARLIER_VIDEO})
    assert {"B", EARLIER_VIDEO} <= set(following_trace["decision"]["feedback"]["seen_video_ids"])
    assert campaign_for(following_trace)["filter"] == "already_exposed"
    assert following_trace["ledger"] == [] and account_for(client) == settled
    assert continuation(client, prior, "price-next") == page
    assert replay(page["request_id"])["ledger"] == [settlement]
    assert replay(prior["request_id"])["ledger"] == earlier_rows
    assert account_for(client) == settled
    print("AD_FEED_PAGES " + json.dumps({
        "case": "concurrent-first-delivery" if concurrent else "dropped-response",
        "source": source["request_id"], "previous": prior["request_id"],
        "previous_ledger": earlier_rows, "continued": page["request_id"],
        "reserved_ledger": sent["ledger"], "settled_ledger": [settlement],
        "account": {"before": before, "held": held, "settled": settled},
        "mixing": sent["decision"]["mixing"], "following": following["request_id"],
        "following_ledger": following_trace["ledger"],
    }, ensure_ascii=False, default=lambda time: time.isoformat()))
