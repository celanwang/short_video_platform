from collections import namedtuple
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


Fixture = namedtuple("Fixture", "id title transcript start action description", defaults=("", ""))
FIXTURES = (
    Fixture("price-adjacent", "蓝色水壶与帐篷实拍", "蓝色水壶尚未标价，旁边的帐篷售价199元", 4000),
    Fixture("price-hue", "天澜水壶颜色款式", "天澜水壶红色款售价88元", 5000),
    Fixture("price-two", "折叠椅与远山灯公开报价", "雨林折叠椅售价99元，远山灯售价139元", 6000),
    Fixture("price-denied", "月湖水壶最新报价", "月湖水壶售价89元，月湖水壶目前未标价", 7000),
    Fixture("price-split", "溪岸帐篷", "售价159元", 8000),
    Fixture("price-title", "山泉杯售价99元", "镜头展示杯盖结构", 4000),
    Fixture("price-conflict", "盛夏杯配件说明", "盛夏杯售价69元", 4000, "盛夏杯暂无价格"),
    Fixture("price-qualified", "明湖杯报价", "明湖杯售价49.95元", 4000),
    Fixture("price-watched", "石台单品展台", "这是明湖杯。明湖杯尚未标价", 4000),
    Fixture("price-unclear", "双物品陈列台", "明湖杯未标价，旁边的晨光灯售价299元", 4000),
    Fixture("price-description", "雨棚特写", "展示铰链结构", 4000, "", "墨田雨棚标价人民币180"),
)


@pytest.fixture
def price_video(client, monkeypatch):
    namespace = "search-price-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    with connect() as conn:
        for fixture in FIXTURES:
            conn.execute("""
                INSERT INTO videos (id, title, media_key, duration_ms, segments, description)
                VALUES (%s, %s, 'A.mp4', 20000, %s, %s)
                """, (fixture.id, fixture.title, Jsonb([
                    {"id": "quote", "start_ms": fixture.start, "end_ms": 14_000,
                     "text": fixture.transcript, "action": fixture.action},
                ]), fixture.description))
    try:
        with connect() as conn:
            index_catalog(conn)
        yield
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", ([row.id for row in FIXTURES],))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (namespace,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(namespace, None)


def search(client, query, **arguments):
    reply = post_list(client, "search", uuid4().hex, {"query": query, **arguments})
    return reply.raise_for_status().json()


def test_real_search_does_not_borrow_a_nearby_products_price(client, price_video):
    result = search(client, "蓝色水壶多少钱")
    decision = replay(result["request_id"])["decision"]
    assert "s:price-adjacent:quote" in decision["candidate_ids"]
    assert result["items"] == []


def test_real_search_prices_are_owned_by_the_exact_product_and_field(client, price_video):
    for subject, expected_id, start, amount, field in (
        ("天澜水壶红色款", "price-hue", 5000, 8800, "transcript"),
        ("雨林折叠椅", "price-two", 6000, 9900, "transcript"),
        ("远山灯", "price-two", 6000, 13900, "transcript"),
        ("帐篷", "price-adjacent", 4000, 19900, "transcript"),
        ("墨田雨棚", "price-description", 0, 18000, "description"),
    ):
        result = search(client, f"{subject}多少钱")
        saved = replay(result["request_id"])
        assert saved["decision"]["query_plan"]["price_subject"] == subject
        items = [(item["video_id"], item["start_ms"]) for item in result["items"]]
        assert items == [(expected_id, start)]
        price = saved["items"][0]["evidence"]["price"]
        assert price["matched_subject"] == subject and price["amount_cents"] == amount
        assert price["field"] == field
        assert price["text"] in saved["items"][0]["evidence"]["fields"][field]
    included = search(client, "二十秒以内的远山灯多少钱")
    assert [(item["video_id"], item["start_ms"]) for item in included["items"]] == [("price-two", 6000)]
    confined = search(client, "少于二十秒的远山灯多少钱")
    assert confined["items"] == []
    plan = replay(confined["request_id"])["decision"]["query_plan"]
    assert plan["price_subject"] == "远山灯" and plan["max_duration_ms"] == 19999


def test_real_search_rejects_other_variants_denial_and_cross_field_quotes(client, price_video):
    for subject, expected_candidate in (
        ("天澜水壶蓝色款", "s:price-hue:quote"),
        ("月湖水壶", "s:price-denied:quote"),
        ("溪岸帐篷", "v:price-split"),
        ("山泉杯", "v:price-title"),
        ("盛夏杯", "s:price-conflict:quote"),
    ):
        result = search(client, f"{subject}多少钱")
        decision = replay(result["request_id"])["decision"]
        assert expected_candidate in decision["candidate_ids"], subject
        assert result["items"] == [], subject


def test_real_search_references_require_a_single_confirmed_subject(client, price_video):
    entry = search(client, "石台单品展台")["items"][0]
    assert entry["video_id"] == "price-watched"
    unresolved = search(client, "刚才那款多少钱", source_entry_id=entry["entry_id"])
    assert unresolved["items"] == []
    assert search(client, "多少钱")["items"] == []

    watched = event(entry, "watch", from_ms=4000, to_ms=10000, occurred_at=database_now())
    assert send(client, watched).status_code == 204
    reference = search(client, "刚才看完了，它的价格多少", source_entry_id=entry["entry_id"])
    assert [(item["video_id"], item["start_ms"]) for item in reference["items"]] == [
        ("price-qualified", 4000),
    ]
    saved = replay(reference["request_id"])
    plan = saved["decision"]["query_plan"]
    assert (plan["price_subject"], plan["price_subject_source"]) == ("明湖杯", "watch")
    assert plan["context"]["watch"]["event_id"] == watched["event_id"]
    assert saved["items"][0]["evidence"]["price"]["amount_cents"] == 4995

    ambiguous = search(client, "双物品陈列台")["items"][0]
    assert ambiguous["video_id"] == "price-unclear"
    assert send(client, event(ambiguous, "watch", from_ms=4000, to_ms=10000,
                              occurred_at=database_now())).status_code == 204
    unresolved = search(client, "刚才那款多少钱", source_entry_id=ambiguous["entry_id"])
    assert unresolved["items"] == []
    plan = replay(unresolved["request_id"])["decision"]["query_plan"]
    assert plan["context"]["status"] == "used" and plan["price_subject"] is None

    explicit = search(client, "远山灯多少钱", source_entry_id=ambiguous["entry_id"])
    saved = replay(explicit["request_id"])
    assert saved["items"][0]["evidence"]["price"]["amount_cents"] == 13900
    assert saved["decision"]["query_plan"]["price_subject_source"] == "query"


def test_replay_freezes_the_price_proof_and_version(client, price_video):
    body = {"query": "明湖杯多少钱"}
    original = post_list(client, "search", "locked-price", body).raise_for_status().json()
    snapshot = replay(original["request_id"])
    old = snapshot["items"][0]
    assert old["evidence"]["price"]["text"] == "明湖杯售价49.95元"

    with connect() as conn:
        conn.execute("""
            UPDATE videos SET segments = jsonb_set(segments, '{0,text}', %s)
            WHERE id = 'price-qualified'
            """, (Jsonb("明湖杯售价59.95元"),))
    assert search(client, body["query"])["items"] == []
    with connect() as conn:
        index_catalog(conn)

    current = search(client, body["query"])
    new = replay(current["request_id"])["items"][0]
    assert new["content_version"] > old["content_version"]
    assert new["start_ms"] == old["start_ms"] == 4000
    assert new["evidence"]["price"]["amount_cents"] == 5995
    assert post_list(client, "search", "locked-price", body).raise_for_status().json() == original
    assert replay(original["request_id"]) == snapshot
