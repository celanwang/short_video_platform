from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


REFERENCE = "刚才那个多少钱"
KIT = "山径营地装备包"
WIDE = KIT + "加宽款"


@pytest.fixture
def material(client, monkeypatch):
    namespace = "search-cross-segment-" + uuid4().hex
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_CONTEXT", "source")
        initialize()

        def build(*, same_product=False, reverse=False, unidentified=False):
            segments = [
                {"id": "standard", "start_ms": 8000, "end_ms": 12000, "text": "商品：营地装备包"},
                {"id": "later", "start_ms": 12000, "end_ms": 15000,
                 "text": ("营地装备包售价199元" if same_product else
                          "镜头切到新的展示台" if unidentified else f"这是{WIDE}")},
            ]
            with connect() as conn:
                conn.execute("UPDATE videos SET segments = %s WHERE id = 'B'",
                             (Jsonb(segments[::-1] if reverse else segments),))
            with connect() as conn:
                index_catalog(conn)

        try:
            yield build
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def request(client, scene, **body):
    result = post_list(client, scene, uuid4().hex, body).raise_for_status().json()
    return result, replay(result["request_id"])


def from_feed(client, video_id):
    result, _ = request(client, "feed")
    return next(item for item in result["items"] if item["video_id"] == video_id
                and "ad" not in item)


def from_search_after_feed(client):
    origin = from_feed(client, "A")
    result, _ = request(client, "search", query=f"{KIT}，不要带货",
                        source_entry_id=origin["entry_id"])
    return next(item for item in result["items"] if item["video_id"] == "B"
                and "ad" not in item)


def watch(client, entry, start, end):
    watched = event(entry, "watch", from_ms=start, to_ms=end, occurred_at=database_now())
    assert send(client, watched).status_code == 204
    return watched["event_id"]


def assert_unresolved(search, returned):
    for body, trace in (search, returned):
        ads = trace["decision"]["advertising"]
        assert ads["price_intent"]["subject"] is None
        assert all("ad" not in item for item in body["items"])
        assert trace["ledger"] == []


@pytest.mark.parametrize(("reverse", "start", "covered"), [
    (False, 10000, [2000, 2000]), (True, 10000, [2000, 2000]), (False, 9000, [3000, 2000]),
])
def test_real_cross_product_reference_stays_unresolved_in_search_and_feed(
    client, material, reverse, start, covered,
):
    material(reverse=reverse)
    entry = from_search_after_feed(client)
    watched = watch(client, entry, start, 14000)
    search = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    returned = request(client, "feed", source_request_id=search[0]["request_id"])
    diagnostic = [
        (record["decision"]["advertising"]["price_intent"]["subject"],
         [row["state"] for row in record["ledger"]]) for _, record in (search, returned)
    ]
    print("cross reference", reverse, start, diagnostic)
    plan = search[1]["decision"]["query_plan"]
    assert plan["price_subject"] is None, diagnostic
    assert search[0]["items"] == []
    assert_unresolved(search, returned)
    assert returned[1]["decision"]["source"]["price_subject"] is None
    context = plan["context"]
    assert context["watch"]["event_id"] == watched
    assert context["status"] == "ambiguous_product_reference"
    assert context["product_reference"] == {"subject": None, "reason": "different_subjects"}
    assert plan["rewrite"] is None
    assert [(row["covered_from_ms"], row["covered_to_ms"]) for row in context["covered_segments"]] == [
        (start, 12000), (12000, 14000),
    ]
    assert [(row["segment_id"], row["product_subject"], row["covered_ms"])
            for row in context["covered_segments"]] == [
        ("standard", "营地装备包", covered[0]), ("later", WIDE, covered[1]),
    ]


@pytest.mark.parametrize(("same_product", "reverse", "end", "chosen"), [
    (True, False, 14000, "later"),
    (True, True, 14000, "later"),
    (False, False, 12000, "standard"),
])
def test_resolved_products_keep_same_subject_across_segments_or_a_single_clip(
    client, material, same_product, reverse, end, chosen,
):
    material(same_product=same_product, reverse=reverse)
    entry = from_feed(client, "B")
    watched = watch(client, entry, 10000, end)
    result, trace = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    plan = trace["decision"]["query_plan"]
    assert plan["price_subject"] == "营地装备包" and plan["price_subject_source"] == "watch"
    assert plan["context"]["status"] == "used"
    assert plan["context"]["watch"]["event_id"] == watched
    assert plan["context"]["evidence"]["segment_id"] == chosen
    assert len(plan["context"]["covered_segments"]) == (2 if same_product else 1)
    assert result["items"] and any(item["video_id"] == "B" for item in result["items"])


def test_unidentified_covered_clip_cannot_confirm_price_but_named_question_can(client, material):
    material(unidentified=True)
    entry = from_search_after_feed(client)
    watch(client, entry, 10000, 14000)
    search = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    plan = search[1]["decision"]["query_plan"]
    assert plan["context"]["product_reference"] == {"subject": None, "reason": "unidentified_segment"}
    assert plan["price_subject"] is None

    explicit = request(client, "search", query=f"{KIT}多少钱", source_entry_id=entry["entry_id"])
    plan = explicit[1]["decision"]["query_plan"]
    assert plan["price_subject"] == KIT and plan["price_subject_source"] == "query"
    assert any(item["video_id"] == "B" for item in explicit[0]["items"])


def test_later_watch_does_not_rebind_the_frozen_ambiguous_search(client, material):
    material()
    entry = from_search_after_feed(client)
    ambiguous_watch = watch(client, entry, 10000, 14000)
    search = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    single_watch = watch(client, entry, 10000, 11500)
    returned = request(client, "feed", source_request_id=search[0]["request_id"])
    assert_unresolved(search, returned)
    assert returned[1]["decision"]["source"]["price_subject"] is None
    original = replay(search[0]["request_id"])["decision"]["query_plan"]["context"]
    assert original["watch"]["event_id"] == ambiguous_watch
    fresh = request(client, "search", query=REFERENCE, source_entry_id=entry["entry_id"])
    plan = fresh[1]["decision"]["query_plan"]
    assert plan["price_subject"] == "营地装备包"
    assert plan["context"]["watch"]["event_id"] == single_watch
