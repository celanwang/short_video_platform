from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.query import QueryPlan, prepare, supports_facts
from short_video_platform.search.vespa_client import Vespa
from test_lists import post_list


PRICE = "片中这把白岚手冲壶的实际成交价格是多少？"
SERIAL = "视频中这台青汐磨豆机的出厂序列号是什么？"
VISCOSITY = "演示用的霜轮润滑油在四十摄氏度时的运动黏度是多少？"


@pytest.fixture
def claims(client, monkeypatch):
    namespace = "test-documented-facts-" + uuid4().hex
    rows = (
        ("sale", 2000, "白岚手冲壶标价399元，实际成交价为239.50元。", ""),
        ("listing", 3000, "白岚手冲壶标价399元，实际成交价未披露。", ""),
        ("neighbor-sale", 4000, "白岚手冲壶实际成交价未知，赤峰手冲壶实际成交价199元。", ""),
        ("model", 5000, "青汐磨豆机型号是QX-18。出厂序列号未公布。", ""),
        ("serial", 6000, "青汐磨豆机出厂序列号为QX-18A039。", ""),
        ("neighbor-serial", 7000, "青汐磨豆机型号是QX-18，山港磨豆机出厂序列号为QX-002。", ""),
        ("viscosity", 8000, "", "霜轮润滑油在40℃下运动黏度为32.5 cSt。"),
        ("dynamic", 9000, "霜轮润滑油在40℃下动力黏度为32.5 mPa·s。", ""),
        ("wrong-temperature", 10000, "霜轮润滑油运动黏度为10 mm²/s（100°C）。", ""),
        ("unknown-temperature", 11000, "霜轮润滑油运动黏度为32.5 cSt。", ""),
        ("wrong-grade", 12000, "霜轮润滑油加厚款在40℃下运动黏度为44 cSt。", ""),
        ("cross-field", 13000, "商品：霜轮润滑油", "在40℃下运动黏度为49 cSt。"),
    )
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_RECALL", "lexical")
        initialize()
        try:
            with connect() as conn, conn.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES (%s, '核对现场记录', 'D.mp4', 18000, %s)
                    """, [(video_id, Jsonb([{
                        "id": "evidence", "start_ms": start, "end_ms": start + 1000,
                        "text": subtitle, "action": action,
                    }])) for video_id, start, subtitle, action in rows])
                index_catalog(conn)
            yield
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def search(client, query):
    result = post_list(client, "search", uuid4().hex, {"query": query}).raise_for_status().json()
    return result, replay(result["request_id"])


@pytest.mark.parametrize(("query", "video", "start", "attribute", "key", "value", "field"), [
    (PRICE, "sale", 2000, "transaction_price", "amount_cents", 23950, "transcript"),
    ("白岚手冲壶实际付了多少钱？", "sale", 2000, "transaction_price", "amount_cents", 23950, "transcript"),
    (SERIAL, "serial", 6000, "serial_number", "value", "QX-18A039", "transcript"),
    (VISCOSITY, "viscosity", 8000, "kinematic_viscosity", "value", 32.5, "action"),
    ("霜轮润滑油运动粘度在100°C时是多少？", "wrong-temperature", 10000,
     "kinematic_viscosity", "value", 10, "transcript"),
    ("霜轮润滑油加厚款在40°C时运动粘度多大？", "wrong-grade", 12000,
     "kinematic_viscosity", "value", 44, "transcript"),
])
def test_real_search_delivers_only_the_documented_fact(client, claims, query, video, start, attribute, key, value, field):
    result, saved = search(client, query)
    assert [(item["video_id"], item["start_ms"]) for item in result["items"] if "ad" not in item] == [(video, start)]
    evidence = saved["items"][0]["evidence"]
    proof = evidence["documented_facts"][attribute]
    assert proof[key] == value and proof["field"] == field
    assert proof["text"] in evidence["fields"][field]
    assert client.get(result["items"][0]["play_url"], headers={"Range": "bytes=0-15"}).status_code == 206
    plan = saved["decision"]["query_plan"]
    assert plan["facts"] == [attribute]
    assert plan["documented_facts"][0]["subject"] == proof["matched_subject"]
    assert supports_facts(QueryPlan.from_snapshot(plan), proof["text"])


def test_real_search_only_uses_generic_price_for_generic_question(client, claims):
    result, trace = search(client, "白岚手冲壶标价是多少？")
    by_id = {item["video_id"]: item["evidence"]["price"] for item in trace["items"] if "ad" not in item}
    assert "listing" in by_id
    assert {price["amount_cents"] for price in by_id.values()} == {39900}
    assert result["items"]


@pytest.mark.parametrize(("query", "source"), [
    (PRICE, "白岚手冲壶标价199元。"),
    (PRICE, "白岚手冲壶未公布实际成交价，赤峰手冲壶成交价199元。"),
    (PRICE, "白岚手冲壶加长款实际成交价199元。"),
    (PRICE, "如果活动兑现，白岚手冲壶实际成交价199元。"),
    (PRICE, "白岚手冲壶实际成交价199元，实际成交价仍未知。"),
    (SERIAL, "青汐磨豆机型号QX-18039。"),
    (SERIAL, "青汐磨豆机序列号是QX-002？"),
    (SERIAL, "青汐磨豆机\n出厂序列号是QX-002。"),
    (VISCOSITY, "霜轮润滑油40°C动力黏度为32 mPa·s。"),
    (VISCOSITY, "霜轮润滑油40°C运动黏度为32 mPa·s。"),
    (VISCOSITY, "霜轮润滑油在104°F时运动黏度为32 mm²/s。"),
    (VISCOSITY, "霜轮润滑油在100°C下运动黏度为32厘斯。"),
    (VISCOSITY, "霜轮润滑油在40°C和100°C下运动黏度为32厘斯。"),
    (VISCOSITY, "霜轮润滑油在40°C下运动黏度为32厘斯。霜轮润滑油在40°C下运动黏度为35厘斯。"),
    ("霜轮润滑油在40°C、剪切速率10时运动黏度是多少？", "霜轮润滑油40°C运动黏度32厘斯。"),
])
def test_fact_gate_requires_verbatim_attributable_evidence(query, source):
    assert not supports_facts(prepare(query), source)
