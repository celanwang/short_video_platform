"""Paired slate replay on real HTTP, PostgreSQL and Vespa inputs."""

from datetime import datetime, timedelta
import json

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from test_advertising_pages import (
    PRICE, account_for, browser_prefetch, campaign_for, continuation, feed, page_client,
    reindex, replay_page, search, show_kit, start_on_a,
)
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


def add_price_followups(*, same_product):
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, description, duration_ms, media_key, segments)
            SELECT 'fold' || n, '雨布折叠收纳' || n, '擦干篷布，折叠收纳', 18000, 'D.mp4', %s
            FROM generate_series(1, 22) n
            """, (Jsonb([{"id": "fold", "start_ms": 2000, "end_ms": 15000, "action": "擦干篷布 折叠收纳"}]),))
        if same_product:
            conn.execute("""
                INSERT INTO videos (id, title, description, duration_ms, media_key, segments)
                VALUES ('same-kit', '山径营地装备包同款实拍', '山径营地装备包售价199元', 18000, 'C.mp4', %s)
                """, (Jsonb([{"id": "kit", "start_ms": 2000, "end_ms": 15000,
                              "text": "山径营地装备包售价199元"}]),))
            conn.execute("INSERT INTO ad_product_media VALUES ('camp-kit', 'same-kit')")
    reindex()


def record_watch(client, item, *, stop=15000, overlap=1, watch_time=None):
    seen = event(item, "impression", occurred_at=database_now())
    watched = [event(item, "watch", from_ms=2000, to_ms=stop,
                     occurred_at=watch_time or database_now()) for _ in range(overlap)]
    assert send(client, seen, *watched).status_code == 204
    return {row["event_id"] for row in watched}


@pytest.mark.parametrize("case", [
    "fresh", "same_product", "deep_unrelated", "near_threshold", "prefetch", "one_short", "repeat_one",
    "future", "ask_again",
])
def test_price_continuation_histories(page_client, case):
    client = page_client
    show_kit(False)
    origin = start_on_a(client)
    add_price_followups(same_product=case == "same_product")
    source = search(client, PRICE, origin)
    assert all(not item.get("ad") for item in source["items"])
    page = feed(client, "price-return", source_request_id=source["request_id"])
    watched_folds, excluded_ids = [], set()
    same_product_seen = False
    future = (datetime.fromisoformat(database_now()) + timedelta(hours=1)).isoformat()
    pages = {"fresh": 0, "same_product": 4}.get(case, 3)
    for n in range(pages):
        for item in page["items"]:
            video_id = item["video_id"]
            if video_id == "same-kit":
                record_watch(client, item)
                same_product_seen = True
            if not video_id.startswith("fold"):
                continue
            if case in {"deep_unrelated", "same_product", "ask_again"} or (
                case == "near_threshold" and len(watched_folds) < 9
            ):
                record_watch(client, item)
                watched_folds.append(item)
            elif case == "future":
                excluded_ids |= record_watch(client, item, watch_time=future)
            elif case == "one_short" and not watched_folds:
                record_watch(client, item, stop=3500)
                watched_folds.append(item)
            elif case == "repeat_one" and not watched_folds:
                record_watch(client, item, overlap=6)
                watched_folds.append(item)
            else:
                browser_prefetch(client, item)
        if n + 1 < pages:
            page = continuation(client, page, f"intermediate-{n}")

    if case in {"deep_unrelated", "same_product", "ask_again"}:
        assert len(watched_folds) >= 10
    if case == "near_threshold":
        assert len(watched_folds) == 9
    assert same_product_seen == (case == "same_product")
    if case == "ask_again":
        previous_source = source
        source = post_list(client, "search", "ask-again", {
            "query": PRICE, "source_entry_id": watched_folds[-1]["entry_id"],
        }).raise_for_status().json()
        page = feed(client, "new-return", source_request_id=source["request_id"])
        assert source["request_id"] != previous_source["request_id"]
    before = account_for(client)
    assert before == {"available": 300, "held": 0, "settled": 0, "pending": 0, "exposures": 0}
    show_kit(True)
    reindex()
    result = continuation(client, page, "test-tail")
    trace = replay_page(result, source, page)
    decision = trace["decision"]
    assert decision["advertising"]["price_intent"] == {"source": "query", "subject": "山径营地装备包"}
    candidate = campaign_for(trace)
    assert candidate["filter"] is None
    assert candidate["evidence"]["verified_offer"]["amount_cents"] == 19900
    if case == "future":
        assert len(excluded_ids) >= 10
        assert excluded_ids <= set(decision["feedback"]["clock_ahead_event_ids"])
    mix = decision["mixing"]
    assert mix["selected"]["position"] == 1
    assert result["items"][0]["video_id"] == "B" and result["items"][0]["ad"]
    [hold] = trace["ledger"]
    assert (hold["state"], hold["amount_cents"]) == ("reserved", 100)
    after = account_for(client)
    assert after == {"available": 200, "held": 100, "settled": 0, "pending": 1, "exposures": 0}
    assert replay(result["request_id"], compare=True)["decision"] == decision
    print("AD_PRICE_FRESHNESS " + json.dumps({
        "case": case, "request_id": result["request_id"], "source_request_id": source["request_id"],
        "reported_fold_watches": len(watched_folds), "first_natural": mix["natural"]["items"][0]["video_id"],
        "position": mix["selected"]["position"], "natural_score": mix["natural"]["score"],
        "selected_score": mix["selected"]["score"], "before": before, "after": after,
    }))
