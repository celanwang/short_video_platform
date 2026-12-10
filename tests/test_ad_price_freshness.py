"""Paired slate replay on real HTTP, PostgreSQL and Vespa inputs."""

from copy import deepcopy
from datetime import datetime, timedelta
import json

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.decisions import Candidate
from short_video_platform.mixing import compare_pages, mixing_inputs
from short_video_platform.replay import replay
from test_ad_ledger import click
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


def record_watch(client, item, *, start=2000, stop=15000, overlap=1, watch_time=None):
    seen = event(item, "impression", occurred_at=database_now())
    watched = [event(item, "watch", from_ms=start, to_ms=stop,
                     occurred_at=watch_time or database_now()) for _ in range(overlap)]
    assert send(client, seen, *watched).status_code == 204
    return {row["event_id"] for row in watched}


@pytest.mark.parametrize("case", [
    "plain", "binding", "title", "watched", "named_action", "other_variant",
    "query_cutoff", "future_watch", "changed_version",
])
def test_price_watch_evidence_for_product_chapters(page_client, case):
    client = page_client
    show_kit(False)
    origin = start_on_a(client)
    add_price_followups(same_product=False)
    product_clip = {"id": "kit", "start_ms": 0, "end_ms": 2000, "text": "山径营地装备包售价199元"}
    if case == "named_action":
        del product_clip["text"]
        product_clip["action"] = "展示山径营地装备包"
    if case == "other_variant":
        product_clip["text"] = "山径营地装备包加大款售价199元"
    tarp_clip = {"id": "fold", "start_ms": 2000, "end_ms": 15000, "action": "擦干篷布 折叠收纳"}
    with connect() as conn:
        version = conn.execute("""
            UPDATE videos SET segments = %s, title = %s WHERE id = 'fold1'
            RETURNING content_version
            """, (Jsonb([product_clip, tarp_clip]),
                  "山径营地装备包与雨布折叠收纳" if case == "title" else "雨布折叠收纳1")
        ).fetchone()["content_version"]
        if case == "binding":
            conn.execute("INSERT INTO ad_product_media VALUES ('camp-kit', 'fold1')")
    reindex()
    source = search(client, PRICE, origin)
    asked_at = replay(source["request_id"])["created_at"]
    test_watch_time = {
        "query_cutoff": asked_at.isoformat(),
        "future_watch": (asked_at + timedelta(hours=1)).isoformat(),
    }
    same_product = case in {"watched", "named_action"}
    watch_product_chapter = same_product or case in {"other_variant", "changed_version", *test_watch_time}
    previous = feed(client, "price-return", source_request_id=source["request_id"])
    watched, product_events = set(), set()
    for n in range(5):
        assert previous["items"]
        for item in previous["items"]:
            vid = item["video_id"]
            if not vid.startswith("fold"):
                continue
            assert vid not in watched
            watched.add(vid)
            record_watch(client, item)
            if vid == "fold1" and watch_product_chapter:
                product_events = record_watch(client, item, start=500, stop=2000, overlap=3,
                                              watch_time=test_watch_time.get(case))
        minimum_watches = 11 if case == "changed_version" else 10
        if len(watched) >= minimum_watches and "fold1" in watched:
            break
        previous = continuation(client, previous, f"fold-next-{n}")
    assert len(watched) >= minimum_watches and "fold1" in watched
    if case == "changed_version":
        with connect() as conn:
            replacement = conn.execute("""
                UPDATE videos SET segments = %s WHERE id = 'fold1' RETURNING content_version
                """, (Jsonb([tarp_clip, dict(product_clip, start_ms=2000, end_ms=15000)]),)).fetchone()
        assert replacement["content_version"] != version

    before = account_for(client)
    assert before == {"available": 300, "held": 0, "settled": 0, "pending": 0, "exposures": 0}
    show_kit(True)
    reindex()
    returned = continuation(client, previous, "result")
    trace = replay_page(returned, source, previous)
    history = trace["decision"]["advertising"]["price_watch_history"]
    assert history["policy"]["version"] == "tarp-storage-v2"
    chapter_watch = next((video for video in history["videos"] if video["video_id"] == "fold1"), None)
    if case == "changed_version":
        assert chapter_watch is None
        assert any(entry["video_id"] == "fold1" and entry["content_version"] == version
                   for entry in trace["decision"]["feedback"]["ignored_entries"])
    else:
        assert chapter_watch["content_version"] == version
        clips = {clip["segment_id"]: clip for clip in chapter_watch["clips"]}
        assert set(clips) == ({"fold", "kit"} if same_product or case == "other_variant" else {"fold"})
        assert clips["fold"]["intervals"] == [[2000, 15000]]
        if "kit" in clips:
            assert clips["kit"]["intervals"] == [[500, 2000]]
            assert set(clips["kit"]["event_ids"]) == product_events
    if case in test_watch_time or case == "changed_version":
        assert product_events.isdisjoint(event["id"] for event in history["events"])

    freshness = campaign_for(trace)["price_freshness"]
    mix = trace["decision"]["mixing"]
    after = account_for(client)
    assert after["available"] + after["held"] + after["settled"] == 300
    if same_product:
        assert freshness["reason"] == "same_product_watch" and freshness["weight"] == 1
        assert freshness["related_video_ids"] == ["fold1"]
        assert freshness["related_watches"] == [{
            "video_id": "fold1", "content_version": version, "covered_ms": 1500, "intervals": [[500, 2000]],
            "clips": [{**clips["kit"], "matched_subject": "山径营地装备包"}],
        }]
        assert {event["id"] for event in history["events"] if (
            event["video_id"], event["content_version"], event["from_ms"], event["to_ms"]
        ) == ("fold1", version, 500, 2000)} == product_events
        assert mix["selected"]["position"] == 1 and returned["items"][0]["ad"]["campaign_id"] == "camp-kit-cpc"
        assert returned["items"][0]["video_id"] == "B"
        [hold] = trace["ledger"]
        assert (hold["state"], hold["amount_cents"], after["available"], after["pending"]) == ("reserved", 100, 200, 1)
    else:
        assert freshness["reason"] == "sustained_tarp_storage" and freshness["weight"] == 0.55
        assert freshness["related_video_ids"] == freshness["related_watches"] == []
        assert len(freshness["tarp_storage"]) >= 10
        assert mix["selected"] == mix["natural"]
        assert all("ad" not in item for item in returned["items"])
        assert trace["ledger"] == [] and after == before
    assert continuation(client, previous, "result") == returned
    if case == "watched":
        assert_frozen_legacy_price_watch(trace)
    print("AD_PRICE_CHAPTER " + json.dumps({
        "case": case, "request_id": returned["request_id"], "source_request_id": source["request_id"],
        "chapter_watch": chapter_watch, "freshness": freshness, "before": before, "after": after,
        "natural": mix["natural"], "selected": mix["selected"], "ledger": trace["ledger"], "options": mix["options"],
    }, ensure_ascii=False, default=lambda stamp: stamp.isoformat()))


def assert_frozen_legacy_price_watch(trace):
    """A stored v1 decision relied on binding and had no product clip proof."""
    decision = deepcopy(trace["decision"])
    ads = decision["advertising"]
    ads["version"] = "local-campaigns-v5"
    history = ads["price_watch_history"]
    history["policy"]["version"] = "tarp-storage-v1"
    for video in history["videos"]:
        bound = video["video_id"] == "fold1"
        video.update(title=video["video_id"], product_ids=["camp-kit"] if bound else [])
        video["clips"] = [
            {key: val for key, val in clip.items() if key not in {"start_ms", "end_ms"}}
            for clip in video["clips"] if clip["segment_id"] != "kit"
        ]
    for receipt in history["events"]:
        for field in ("video_id", "content_version", "from_ms", "to_ms"):
            del receipt[field]
    [candidate] = ads["candidates"]
    del candidate["price_freshness"]["related_watches"]
    for actions in (decision["feedback"]["actions"], ads["watched_actions"]):
        actions[:] = [action for action in actions if action["segment_id"] != "kit"]
    with connect() as conn:
        # Change the current catalogue after restoring the old decision shape.
        conn.execute("UPDATE videos SET segments = '[]' WHERE id = 'fold1'")
        conn.execute("UPDATE result_lists SET decision = %s WHERE id = %s",
                     (Jsonb(decision), trace["request_id"]))
    restored = replay(trace["request_id"], compare=True)
    assert restored["decision"] == decision
    assert restored["items"] == trace["items"] and restored["ledger"] == trace["ledger"]
    assert restored["strategy_comparison"] == trace["strategy_comparison"]


@pytest.mark.parametrize("previous,count,expected", [(None, 4, None), ("parent", 3, None), ("parent", 4, 0.55)])
def test_price_freshness_only_affects_full_continuation_slates(previous, count, expected):
    natural = [Candidate(str(i)) for i in range(count)]
    campaign = {"campaign_id": "example", "bid_cents": 100}
    promoted = Candidate("B", search_evidence={"method": "product_price"}, campaign=campaign)
    decision = {
        "candidates": {candidate.video_id: {"total": 0.25} for candidate in natural},
        "pagination": {"previous_feed_request_id": previous},
        "advertising": {"candidates": [{"campaign": campaign, "price_freshness": {"weight": 0.55}}]},
    }
    [placement] = mixing_inputs("feed", natural, [promoted], decision)["paid"]
    assert placement.get("price_intent_weight") == expected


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
    history = decision["advertising"]["price_watch_history"]
    freshness = candidate["price_freshness"]
    assert history["source_request_id"] == source["request_id"]
    assert all(history["source_created_at"] < row["occurred_at"] <= history["read_at"]
               for row in history["events"])
    if case == "future":
        assert len(excluded_ids) >= 10
        assert excluded_ids <= set(decision["feedback"]["clock_ahead_event_ids"])
    if case in {"fresh", "prefetch", "future", "ask_again"}:
        assert history["events"] == []
    if case == "one_short":
        assert sum(end - start for start, end in history["videos"][0]["clips"][0]["intervals"]) == 1500
        assert freshness["tarp_storage"] == []
    if case == "repeat_one":
        assert len(history["events"]) == 6
        assert freshness["tarp_storage"] == [{"video_id": watched_folds[0]["video_id"], "covered_ms": 13_000}]
    if case == "same_product":
        assert freshness["reason"] == "same_product_watch"
        assert freshness["related_video_ids"] == ["same-kit"]
        assert len(freshness["tarp_storage"]) >= 10
    if case == "near_threshold":
        assert len(freshness["tarp_storage"]) == 9

    mix = decision["mixing"]
    legacy = deepcopy(mix["inputs"])
    [paid_input] = legacy["paid"]
    weight = paid_input.pop("price_intent_weight")
    previous = compare_pages(legacy)
    assert previous["selected"]["position"] == 1 and previous["selected"]["items"][0]["video_id"] == "B"
    assert previous["natural"] == mix["natural"]
    after = account_for(client)
    assert after["available"] + after["held"] + after["settled"] == 300
    if case == "deep_unrelated":
        assert freshness["reason"] == "sustained_tarp_storage"
        assert freshness["tarp_storage"] == [
            {"video_id": item["video_id"], "covered_ms": 13_000} for item in watched_folds
        ]
        assert weight == 0.55
        assert mix["selected"] == mix["natural"]
        assert trace["ledger"] == [] and after == before
        late = record_watch(client, next(item for item in result["items"] if item["video_id"].startswith("fold")))
        assert late.isdisjoint(row["id"] for row in history["events"])
    else:
        assert weight == 1.0 and mix["selected"] == previous["selected"]
        assert result["items"][0]["video_id"] == "B" and result["items"][0]["ad"]
        [hold] = trace["ledger"]
        assert (hold["state"], hold["amount_cents"]) == ("reserved", 100)
        assert after == {"available": 200, "held": 100, "settled": 0, "pending": 1, "exposures": 0}
    settled, settlement = None, None
    if case == "ask_again":
        ad = result["items"][0]
        exposure = event(ad, "impression", occurred_at=database_now())
        payment = click(ad, occurred_at=database_now())
        assert send(client, exposure, payment).status_code == 204
        assert send(client, exposure, payment).status_code == 204
        [settlement] = replay(result["request_id"])["ledger"]
        assert (settlement["state"], settlement["amount_cents"], settlement["billing_event_id"]) == (
            "settled", 100, payment["event_id"],
        )
        settled = account_for(client)
        assert settled == {"available": 200, "held": 0, "settled": 100, "pending": 0, "exposures": 1}
    assert replay(result["request_id"], compare=True)["decision"] == decision
    assert continuation(client, page, "test-tail") == result
    print("AD_PRICE_FRESHNESS " + json.dumps({
        "case": case, "request_id": result["request_id"], "source_request_id": source["request_id"],
        "reported_fold_watches": len(watched_folds), "first_natural": mix["natural"]["items"][0]["video_id"],
        "before": before, "after": after, "settled": settled, "freshness": freshness, "history": history,
        "price_intent": decision["advertising"]["price_intent"], "verified_offer": candidate["evidence"]["verified_offer"],
        "ledger_after_delivery": trace["ledger"], "settlement": settlement,
        "legacy": previous, "current": mix,
    }, ensure_ascii=False, default=lambda stamp: stamp.isoformat()))
