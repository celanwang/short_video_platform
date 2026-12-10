from concurrent.futures import ThreadPoolExecutor
import json
import os
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_ad_ledger import click
from test_advertising import fetch
from test_browser import (
    drag_to, initial_feed, open_search, return_to_feed, wait_position, wait_rows,
)
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


REFERENCE = "刚才那个多少钱"
OWN_NAME = "山径营地装备包"
OTHER_MODEL = "山径营地装备包加宽款"
UNBOUND_VIDEO = "ad-reference-unbound"


@pytest.fixture(scope="module")
def reference_material(shared_base_url):
    namespace = "ad-ref-" + uuid4().hex
    with database_schema(), pytest.MonkeyPatch.context() as patch:
        patch.setenv("SEARCH_NAMESPACE", namespace)
        patch.setenv("SEARCH_CONTEXT", "source")
        initialize()
        try:
            with connect() as conn:
                conn.execute("UPDATE videos SET segments = %s WHERE id = 'B'", (Jsonb([
                    {"id": "two-products", "start_ms": 0, "end_ms": 8000,
                     "text": "镜头左边是山径营地装备包，右边是蓝色水壶。", "action": "对比两件商品"},
                    {"id": "one-product", "start_ms": 8000, "end_ms": 12000, "text": "商品：营地装备包"},
                    {"id": "other-model", "start_ms": 12000, "end_ms": 15000, "text": f"这是{OTHER_MODEL}"},
                ]),))
                conn.execute("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES (%s, '陈列台单品', 'C.mp4', 22000, %s)
                    """, (UNBOUND_VIDEO, Jsonb([{"id": "solo", "start_ms": 0, "end_ms": 8000,
                                                 "text": f"商品：{OWN_NAME}"}])))
                index_catalog(conn)
            yield
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def test_chromium_watched_ambiguous_clip_does_not_serve_or_reserve_ad(reference_material, base_url):
    # Keep this probe's synchronous Playwright loop off the shared browser fixture's thread.
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(probe_ambiguous_reference, base_url).result()


def probe_ambiguous_reference(base_url):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
        page = browser.new_page(viewport={"width": 1180, "height": 860})
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        initial = initial_feed(page, base_url)
        origin = initial["items"][0]
        watchable = open_search(page, f"{OWN_NAME}，不要带货")
        [entry] = [item for item in watchable["items"] if item["video_id"] == "B"]
        assert "ad" not in entry
        pos = int(entry["entry_id"].split(":")[1])
        page.locator("#results li").nth(pos - 1).get_by_role("button").click()
        expect(page.locator("#stage")).to_have_attribute("data-entry-id", entry["entry_id"])
        page.get_by_role("button", name="暂停").click()
        drag_to(page, 1)
        wait_position(page, 0.8, 1.2)
        page.get_by_role("button", name="播放").click()
        wait_position(page, 5, 5.5)
        page.get_by_role("button", name="暂停").click()
        rows = wait_rows(page, watchable["request_id"], lambda rows: any(
            row["position"] == pos and row["type"] == "watch" and 800 <= row["from_ms"] <= 1300
            and 4900 <= row["to_ms"] <= 5800 for row in rows
        ))
        watch = next(row for row in rows if row["type"] == "watch" and row["to_ms"] >= 4900)

        reply = open_search(page, REFERENCE)
        trace = replay(reply["request_id"])
        plan = trace["decision"]["query_plan"]
        assert plan["context"]["watch"]["event_id"] == watch["id"]
        assert plan["context"]["evidence"]["segment_id"] == "two-products"
        assert plan["price_subject"] is None
        assert trace["decision"]["natural_order"] == []
        print("AD_REFERENCE_CHROMIUM " + json.dumps({
            "search_request": reply["request_id"], "watch_event": watch["id"],
            "range_ms": [watch["from_ms"], watch["to_ms"]], "natural_subject": plan["price_subject"],
            "ads": [item["video_id"] for item in reply["items"] if item.get("ad")],
            "ledger_states": [row["state"] for row in trace["ledger"]],
        }))
        assert reply["items"] == []
        assert trace["ledger"] == []
        ads = trace["decision"]["advertising"]
        assert ads["price_intent"]["subject"] is None
        assert ads["price_intent"]["watch_event_id"] == watch["id"]
        [candidate] = ads["candidates"]
        assert candidate["watched_video_bound"] and candidate["filter"] == "price_subject_unresolved"
        feed = return_to_feed(page, reply)
        expect(page.locator("#stage")).to_have_attribute("data-entry-id", origin["entry_id"])
        assert feed["items"] and all("ad" not in item for item in feed["items"])
        returned = replay(feed["request_id"])
        assert returned["ledger"] == []
        assert returned["decision"]["advertising"]["price_intent"] == ads["price_intent"]

        browser.close()
        assert not errors, errors


def watchable_entry(client, video="B", title=OWN_NAME):
    initial = post_list(client, "feed", "initial", {}).raise_for_status().json()
    source = fetch(client, "source", f"{title}，不要带货", source_entry_id=initial["items"][0]["entry_id"])
    [entry] = [item for item in source["items"] if item["video_id"] == video]
    assert "ad" not in entry
    return entry


def watch_clip(client, entry, start_ms, end_ms):
    watched = event(entry, "watch", from_ms=start_ms, to_ms=end_ms, occurred_at=database_now())
    assert send(client, watched).status_code == 204
    return watched["event_id"]


def return_via_api(client, key, search_reply):
    return post_list(client, "feed", key, {"source_request_id": search_reply["request_id"]}).raise_for_status().json()


def rejection(reply, reason):
    assert all("ad" not in item for item in reply["items"])
    trace = replay(reply["request_id"])
    assert trace["ledger"] == []
    [candidate] = trace["decision"]["advertising"]["candidates"]
    assert candidate["filter"] == reason
    return trace["decision"]["advertising"]["price_intent"]


def test_feed_uses_the_search_clip_even_after_the_viewer_watches_another_clip(reference_material, client):
    entry = watchable_entry(client)
    ambiguous_watch = watch_clip(client, entry, 1000, 5000)
    ambiguous = fetch(client, "ambiguous", REFERENCE, source_entry_id=entry["entry_id"])
    old_intent = rejection(ambiguous, "price_subject_unresolved")
    assert old_intent["watch_event_id"] == ambiguous_watch
    assert old_intent["segment_id"] == "two-products"

    single_watch = watch_clip(client, entry, 8500, 11000)
    prior_return = return_via_api(client, "prior-return", ambiguous)
    assert prior_return["items"]
    assert rejection(prior_return, "price_subject_unresolved") == old_intent

    resolved = fetch(client, "confirmed", REFERENCE, source_entry_id=entry["entry_id"])
    [paid] = resolved["items"]
    assert paid["video_id"] == "B" and paid["ad"]["campaign_id"] == "camp-kit-cpc"
    decision = replay(resolved["request_id"])["decision"]
    assert decision["natural_order"] == []
    ads = decision["advertising"]
    assert ads["price_intent"] == {
        "subject": "营地装备包", "source": "watch", "source_entry_id": entry["entry_id"],
        "watch_event_id": single_watch, "segment_id": "one-product",
    }
    [candidate] = ads["candidates"]
    assert candidate["evidence"]["matched_subject"] == "营地装备包"
    assert candidate["evidence"]["verified_offer"]["amount_cents"] == 19900

    returned = return_via_api(client, "confirmed-return", resolved)
    [paid_in_feed] = [item for item in returned["items"] if item.get("ad")]
    assert paid_in_feed["video_id"] == "B"
    payment = click(paid_in_feed)
    assert send(client, event(paid_in_feed, "impression"), payment).status_code == 204
    returned_trace = replay(returned["request_id"], compare=True)
    assert returned_trace["decision"]["advertising"]["price_intent"] == ads["price_intent"]
    [settled] = returned_trace["ledger"]
    assert settled["state"] == "settled" and settled["amount_cents"] == 100
    assert settled["billing_event_id"] == payment["event_id"]
    assert fetch(client, "ambiguous", REFERENCE, source_entry_id=entry["entry_id"]) == ambiguous
    assert rejection(ambiguous, "price_subject_unresolved") == old_intent
    print("AD_REFERENCE_SETTLED " + json.dumps({
        "search_request": resolved["request_id"], "feed_request": returned["request_id"],
        "subject": ads["price_intent"]["subject"], "ledger_state": settled["state"],
        "settled_cents": settled["amount_cents"],
    }, ensure_ascii=False))


def test_whole_video_binding_does_not_replace_another_model_or_an_explicit_new_topic(reference_material, client):
    entry = watchable_entry(client)
    watch_clip(client, entry, 12500, 14500)
    wrong_variant = fetch(client, "wrong-model", REFERENCE, source_entry_id=entry["entry_id"])
    assert rejection(wrong_variant, "unverified_product")["subject"] == OTHER_MODEL
    assert rejection(return_via_api(client, "wrong-model-return", wrong_variant), "unverified_product")[
        "subject"] == OTHER_MODEL

    explicit = fetch(client, "explicit", f"{OWN_NAME}多少钱", source_entry_id=entry["entry_id"])
    [paid] = explicit["items"]
    assert paid["video_id"] == "B" and paid["ad"]["campaign_id"] == "camp-kit-cpc"
    assert replay(explicit["request_id"])["decision"]["advertising"]["price_intent"] == {
        "subject": OWN_NAME, "source": "query",
    }

    watch_clip(client, entry, 8500, 11000)
    switched = fetch(client, "changed-topic", "改问，蓝色水壶多少钱", source_entry_id=entry["entry_id"])
    assert rejection(switched, "unverified_product") == {"subject": "蓝色水壶", "source": "query"}
    reset = fetch(client, "reset-reference", "换个话题，刚才那个多少钱", source_entry_id=entry["entry_id"])
    assert rejection(reset, "price_subject_unresolved") == {"subject": None, "source": None}


def test_shared_alias_read_from_a_bound_clip_cannot_select_a_variant(reference_material, client):
    with connect() as conn:
        conn.execute("""
            INSERT INTO ad_products (product_id, name, aliases, landing_copy)
            VALUES ('ref-wide', %s, ARRAY['营地装备包'], '加宽款')
            """, (OTHER_MODEL,))
    try:
        entry = watchable_entry(client)
        watch_clip(client, entry, 8500, 11000)
        result = fetch(client, "shared-alias", REFERENCE, source_entry_id=entry["entry_id"])
        assert rejection(result, "unverified_product")["subject"] == "营地装备包"
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM ad_products WHERE product_id = 'ref-wide'")


def test_single_product_statement_in_unbound_video_can_recall_an_independent_offer(reference_material, client):
    entry = watchable_entry(client, UNBOUND_VIDEO, "陈列台单品")
    watch_clip(client, entry, 1000, 5000)
    result = fetch(client, "unbound", REFERENCE, source_entry_id=entry["entry_id"])
    [paid] = result["items"]
    assert paid["video_id"] == "B" and paid["ad"]["campaign_id"] == "camp-kit-cpc"
    decision = replay(result["request_id"])["decision"]
    assert decision["natural_order"] == []
    [candidate] = decision["advertising"]["candidates"]
    assert not candidate["watched_video_bound"]
    assert candidate["evidence"]["matched_subject"] == OWN_NAME
    assert candidate["evidence"]["verified_offer"]["source_kind"] == "landing"


def test_old_search_snapshot_replays_even_if_a_new_feed_cannot_confirm_its_reference(reference_material, client):
    entry = watchable_entry(client)
    watch_clip(client, entry, 8500, 11000)
    body = {"query": REFERENCE, "source_entry_id": entry["entry_id"]}
    old_reply = post_list(client, "search", "old", body).raise_for_status().json()
    request_id = old_reply["request_id"]
    with connect() as conn:
        conn.execute("""
            UPDATE result_lists
            SET decision = decision #- '{query_plan,price_subject}' #- '{query_plan,price_subject_source}'
                                    #- '{advertising,price_intent}'
            WHERE id = %s
            """, (request_id,))
    old_trace = replay(request_id, compare=True)
    assert old_trace["items"][0]["ad"]["campaign_id"] == "camp-kit-cpc"
    assert post_list(client, "search", "old", body).json() == old_reply
    assert "price_subject" not in old_trace["decision"]["query_plan"]

    new_feed = return_via_api(client, "old-source-return", old_reply)
    assert rejection(new_feed, "price_subject_unresolved")["subject"] is None
    assert replay(request_id, compare=True) == old_trace
