import pytest

from short_video_platform.replay import replay
from short_video_platform.search import context as search_context
from test_events import event, send
from test_replay import database_now
from test_search_cross_segment_context import (
    KIT, REFERENCE, assert_unresolved, from_search_after_feed, material, request, watch,
)


def seek(client, entry, start, end):
    moved = event(entry, "seek", from_ms=start, to_ms=end, occurred_at=database_now())
    assert send(client, moved).status_code == 204
    return moved["event_id"]


def test_unannotated_watch_after_seek_cannot_inherit_product_or_call_model(client, material, monkeypatch):
    material()
    entry = from_search_after_feed(client)
    old = watch(client, entry, 8500, 11500)
    moved = seek(client, entry, 11500, 1000)
    last = watch(client, entry, 1000, 6000)
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    calls = []

    def rewrite(payload, **kwargs):
        calls.append(payload)
        return {"version": "dashscope/qwen3.8-flash", "query": "营地装备包"}

    monkeypatch.setattr(search_context, "bailian_rewrite", rewrite)
    searched = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    continued = request(client, "feed", source_request_id=searched[0]["request_id"])
    plan = searched[1]["decision"]["query_plan"]
    context = plan["context"]
    assert searched[0]["items"] == []
    assert_unresolved(searched, continued)
    assert continued[1]["decision"]["source"]["price_subject"] is None
    assert plan["price_subject"] is None and plan["rewrite"] is None and calls == []
    assert context["status"] == "no_watched_evidence"
    assert [row["event_id"] for row in context["visible_watches"]] == [last, old]
    assert context["latest_seek"]["event_id"] == moved
    assert context["watch"]["event_id"] == last
    assert context["watch_span"] == {"from_ms": 1000, "to_ms": 6000, "event_ids": [last]}

    seek_back = seek(client, entry, 6000, 8500)
    unwatched, trace = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    assert unwatched["items"] == [] and calls == []
    after_seek = trace["decision"]["query_plan"]["context"]
    assert after_seek["status"] == "no_watched_evidence" and "watch" not in after_seek
    assert after_seek["latest_seek"]["event_id"] == seek_back

    rewatched = watch(client, entry, 8500, 11500)
    recovered, trace = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    plan = trace["decision"]["query_plan"]
    assert [item["video_id"] for item in recovered["items"] if "ad" in item] == ["B"]
    assert [row["state"] for row in trace["ledger"]] == ["reserved"]
    assert plan["context"]["watch"]["event_id"] == rewatched
    assert plan["price_subject"] == "营地装备包" and plan["rewrite"]["status"] == "used"
    assert len(calls) == 1

    _, trace = request(client, "search", query=f"{KIT}多少钱", source_entry_id=entry["entry_id"])
    plan = trace["decision"]["query_plan"]
    assert plan["price_subject"] == KIT and plan["price_subject_source"] == "query"
    assert plan["context"]["status"] == "standalone_query" and len(calls) == 1
    assert replay(searched[0]["request_id"])["decision"]["query_plan"]["context"] == context


@pytest.mark.parametrize("split", [False, True])
def test_seek_back_inside_latest_confirmed_clip_keeps_product_evidence(client, material, split):
    material()
    entry = from_search_after_feed(client)
    if split:
        first = watch(client, entry, 8500, 10000)
    watched = watch(client, entry, 10000 if split else 8500, 11500)
    moved = seek(client, entry, 11500, 9000)
    _, trace = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    plan = trace["decision"]["query_plan"]
    assert plan["price_subject"] == "营地装备包"
    assert plan["context"]["watch"]["event_id"] == watched
    assert plan["context"]["latest_seek"]["event_id"] == moved
    assert plan["context"]["watch_span"]["event_ids"] == ([first, watched] if split else [watched])


@pytest.mark.parametrize("same_product", [False, True])
def test_contiguous_watch_fragments_keep_the_same_product_evidence_as_one_interval(client, material, same_product):
    material(same_product=same_product)
    entry = from_search_after_feed(client)
    watch(client, entry, 9000, 14000)
    _, whole = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])

    seek(client, entry, 14000, 9000)
    first = watch(client, entry, 9000, 12000)
    last = watch(client, entry, 12000, 14000)
    _, split = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    whole = whole["decision"]["query_plan"]
    split = split["decision"]["query_plan"]
    assert split["price_subject"] == whole["price_subject"] == ("营地装备包" if same_product else None)
    assert split["context"]["product_reference"] == whole["context"]["product_reference"]
    assert split["context"]["covered_segments"] == whole["context"]["covered_segments"]
    assert split["context"]["watch_span"] == {"from_ms": 9000, "to_ms": 14000, "event_ids": [first, last]}
    assert split["context"]["watch"]["event_id"] == (first if same_product else last)
