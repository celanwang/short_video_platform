from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_recommendation_replay import submit
from test_replay import database_now


@pytest.fixture
def price_catalog(client, monkeypatch):
    namespace = "feed-price-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    contents = {
        "adjacent": ("蓝色水壶与帐篷价格实拍", "蓝色水壶尚未标价，旁边的帐篷售价199元"),
        "quoted": ("蓝色水壶实物报价", "蓝色水壶售价59元"),
        "other_color": ("蓝色水壶和红色水壶比较", "红色水壶到手价39元"),
        "identified": ("蓝色水壶特写", "这是蓝色水壶。蓝色水壶尚未标价"),
        "title_only": ("蓝色水壶售价99元", "展示壶身外观"),
    }
    ids = {key: f"feed-price-{key}-{uuid4().hex[:7]}" for key in contents}
    with connect() as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, %s, 'D.mp4', 18000, %s)
            """, [(ids[key], title, Jsonb([
                {"id": "quote", "start_ms": 4000, "end_ms": 14000, "text": source},
            ])) for key, (title, source) in contents.items()])
    try:
        with connect() as conn:
            index_catalog(conn)
        yield ids
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (list(ids.values()),))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (namespace,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(namespace, None)


def test_feed_price_score_requires_a_quote_for_the_asked_product(client, price_catalog):
    query = submit(client, "search", "bottle", query="蓝色水壶多少钱")
    result = submit(client, "feed", "price", source_request_id=query["request_id"])
    decision = replay(result["request_id"])["decision"]
    for key in ("adjacent", "other_color", "identified", "title_only"):
        assert decision["candidates"][price_catalog[key]]["scores"]["original"] == 0
    winner = decision["candidates"][price_catalog["quoted"]]
    assert winner["scores"]["original"] > 0
    assert winner["original_evidence"]["price"]["amount_cents"] == 5900
    assert winner["original_evidence"]["price"]["text"] == "蓝色水壶售价59元"
    assert decision["source"]["price_subject"] == "蓝色水壶"
    assert decision["natural_order"][0] == price_catalog["quoted"]
    assert submit(client, "feed", "price", source_request_id=query["request_id"]) == result


def test_feed_price_reference_comes_from_committed_watched_evidence(client, price_catalog):
    source = submit(client, "search", "find-bottle", query="蓝色水壶特写")
    entry = next(item for item in source["items"] if item["video_id"] == price_catalog["identified"])
    watch = event(entry, "watch", from_ms=4000, to_ms=10000, occurred_at=database_now())
    assert send(client, watch).status_code == 204
    search = submit(client, "search", "referential-price", query="刚才那个多少钱",
                    source_entry_id=entry["entry_id"])
    feed = submit(client, "feed", "after-reference", source_request_id=search["request_id"])
    decision = replay(feed["request_id"])["decision"]
    assert decision["source"]["price_subject"] == "蓝色水壶"
    assert decision["source"]["price_subject_watch_event_id"] == watch["event_id"]
    assert decision["candidates"][price_catalog["adjacent"]]["scores"]["original"] == 0
    assert decision["candidates"][price_catalog["quoted"]]["original_evidence"]["price"]["amount_cents"] == 5900
