from dataclasses import replace
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.price import is_price_reference, price_subject_from_query
from short_video_platform.search.query import prepare, supports_facts
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


@pytest.fixture
def specifications(client, monkeypatch):
    namespace = "search-specs-" + uuid4().hex
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_CONTEXT", "source")
        initialize()
        with connect() as conn:
            conn.execute("UPDATE videos SET segments = %s WHERE id = 'D'", (Jsonb([
                {"id": "compare-wind", "start_ms": 4000, "end_ms": 12000,
                 "text": "蓝帐篷未公布抗风等级，旁边的红帐篷可抗8级风。"},
                {"id": "compare-capacity", "start_ms": 12000, "end_ms": 18000,
                 "text": "蓝帐篷未公布容纳人数，旁边的红帐篷可住4人。"},
            ]),))
            for video_id, title, subtitle in (
                ("spec-combined", "野岭帐篷规格", "野岭帐篷售价199元，可抗八级风，额定可住四人。"),
                ("spec-neighbor", "树脊帐篷规格", "树脊帐篷售价199元，海边帐篷可抗8级风。"),
                ("spec-title-only", "白岭帐篷可抗9级风", "展示包装外观。"),
                ("spec-identified", "独立规格示范", "雪谷帐篷防风等级为五级。"),
            ):
                conn.execute("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES (%s, %s, 'D.mp4', 18000, %s)
                    """, (video_id, title, Jsonb([
                        {"id": "details", "start_ms": 4000, "end_ms": 12000, "text": subtitle},
                    ])))
        try:
            with connect() as conn:
                index_catalog(conn)
            yield
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def search(client, query, **arguments):
    result = post_list(client, "search", uuid4().hex, {"query": query, **arguments}).raise_for_status().json()
    return result, replay(result["request_id"])


@pytest.mark.parametrize(("query", "candidate"), [
    ("蓝帐篷能抗几级风", "s:D:compare-wind"),
    ("蓝帐篷能住几人", "s:D:compare-capacity"),
])
def test_real_search_does_not_attribute_a_neighbors_specification(client, specifications, query, candidate):
    result, saved = search(client, query)
    assert candidate in saved["decision"]["candidate_ids"]
    assert result["items"] == [], [(item["video_id"], item["start_ms"]) for item in result["items"]]


@pytest.mark.parametrize(("query", "source", "expected"), [
    ("蓝帐篷能抗几级风", "蓝帐篷可以抗八级风。", True),
    ("蓝帐篷能抗几级风", "红帐篷可抗8级风，蓝帐篷可抗六级风。", True),
    ("蓝帐篷能抗几级风", "蓝帐篷风力测试记录8级风", False),
    ("蓝帐篷能抗几级风", "蓝帐篷可抗8级风吗？", False),
    ("蓝帐篷能抗几级风", "蓝帐篷可以抗6–8级风", False),
    ("蓝帐篷能抗几级风", "蓝帐篷的抗风等级未公开", False),
    ("蓝帐篷能抗几级风", "蓝帐篷可抗8级风，蓝帐篷不能抗8级风", False),
    ("蓝帐篷能抗几级风", "蓝帐篷可抗8级风\n蓝帐篷的抗风等级未知", False),
    ("蓝帐篷能抗几级风", "蓝帐篷可抗8级风，红帐篷的抗风等级未知", True),
    ("蓝帐篷能抗几级风", "蓝帐篷可抗8级风，抗风等级未核实", False),
    ("蓝帐篷能抗几级风", "深蓝帐篷可抗8级风", False),
    ("蓝帐篷能抗几级风", "蓝帐篷和红帐篷可抗8级风", False),
    ("蓝帐篷能抗几级风", "蓝帐篷\n可抗8级风", False),
    ("蓝帐篷、红帐篷能抗几级风", "红帐篷可抗8级风", False),
    ("那款能抗几级风", "蓝帐篷可抗8级风", False),
    ("蓝帐篷额定可容纳几个人", "蓝帐篷额定可容纳两个人", True),
    ("蓝帐篷的容纳人数是多少", "蓝帐篷容纳人数为4人", True),
    ("蓝帐篷能住几人", "蓝帐篷由4人搭建", False),
    ("蓝帐篷能住几人", "蓝帐篷不能容纳4人", False),
    ("蓝帐篷能住几人", "蓝帐篷可容纳4升，红帐篷可住4人", False),
    ("蓝帐篷能住几人", "蓝帐篷的容纳人数不详", False),
    ("蓝帐篷多少钱，能抗几级风", "蓝帐篷售价199元，红帐篷可抗8级风", False),
    ("蓝帐篷多少钱，能抗几级风", "蓝帐篷售价199元，可抗8级风", True),
    ("蓝帐篷能抗几级风，多少钱", "蓝帐篷售价199元，可抗8级风", True),
    ("蓝帐篷能抗几级风，能住几人", "蓝帐篷可抗8级风，红帐篷可住4人", False),
    ("蓝帐篷多少钱，红帐篷能抗几级风", "蓝帐篷售价199元，红帐篷可抗8级风", False),
    ("蓝帐篷多少钱，能抗几级风，能住几人", "蓝帐篷售价199元，可抗8级风，额定可住4人", True),
    ("蓝帐篷多少钱，能住几人", "蓝帐篷售价199元，蓝帐篷可住4人，不能住4人", False),
])
def test_shared_specifications_require_named_owners_and_affirmative_values(query, source, expected):
    assert supports_facts(prepare(query), source) == expected


def test_shared_specifications_ignore_subjects_in_model_rewrites():
    plan = replace(
        prepare("蓝帐篷能抗几级风"), retrieval="红帐篷", verification="红帐篷",
        rewrite={"status": "used", "query": "红帐篷可抗8级风"},
    )
    assert not supports_facts(plan, "红帐篷可抗8级风")
    assert supports_facts(plan, "蓝帐篷可抗6级风")


def test_real_search_returns_each_red_spec_at_its_own_start(client, specifications):
    for query, fact, expected_value, expected_start, unit in (
        ("红帐篷能抗几级风", "wind_rating", 8, 4000, "级"),
        ("红帐篷能住几人", "capacity", 4, 12000, "人"),
    ):
        result, saved = search(client, query)
        assert [(item["video_id"], item["start_ms"]) for item in result["items"]] == [("D", expected_start)]
        assert saved["decision"]["query_plan"]["specification_subject"] == "红帐篷"
        evidence = saved["items"][0]["evidence"]
        proof = evidence["specifications"][fact]
        assert proof["subject"] == proof["matched_subject"] == "红帐篷"
        assert proof["field"] == "transcript" and proof["text"] in evidence["fields"]["transcript"]
        assert (proof["value"], proof["unit"]) == (expected_value, unit)
    assert not search(client, "那款能抗几级风")[0]["items"]
    assert not search(client, "白岭帐篷能抗几级风")[0]["items"]


def test_real_search_price_and_specs_must_describe_the_same_product(client, specifications):
    result, saved = search(client, "野岭帐篷多少钱，能抗几级风，还能住几人")
    assert [(item["video_id"], item["start_ms"]) for item in result["items"]] == [("spec-combined", 4000)]
    evidence = saved["items"][0]["evidence"]
    assert evidence["price"]["amount_cents"] == 19900
    assert {name: proof["value"] for name, proof in evidence["specifications"].items()} == {
        "wind_rating": 8, "capacity": 4,
    }
    assert not search(client, "树脊帐篷多少钱，能抗几级风")[0]["items"]
    assert not search(client, "树脊帐篷多少钱，海边帐篷能抗几级风")[0]["items"]


def test_real_spec_reference_needs_an_unambiguous_confirmed_subject(client, specifications):
    source, _ = search(client, "独立规格示范")
    entry = source["items"][0]
    assert entry["video_id"] == "spec-identified"
    followups = ("刚才那款能抗几级风", "那款能抗几级风")
    for query in followups:
        assert not search(client, query, source_entry_id=entry["entry_id"])[0]["items"]

    watched = event(entry, "watch", from_ms=4000, to_ms=9000, occurred_at=database_now())
    assert send(client, watched).status_code == 204
    for query in followups:
        answer, saved = search(client, query, source_entry_id=entry["entry_id"])
        assert [(item["video_id"], item["start_ms"]) for item in answer["items"]] == [("spec-identified", 4000)]
        plan = saved["decision"]["query_plan"]
        assert plan["specification_subject"] == "雪谷帐篷"
        assert plan["context"]["watch"]["event_id"] == watched["event_id"]
        assert saved["items"][0]["evidence"]["specifications"]["wind_rating"]["value"] == 5

    answer, saved = search(client, "刚才那段看完了，红帐篷能抗几级风", source_entry_id=entry["entry_id"])
    assert [(item["video_id"], item["start_ms"]) for item in answer["items"]] == [("D", 4000)]
    plan = saved["decision"]["query_plan"]
    assert plan["context"]["status"] == "standalone_query" and plan["specification_subject"] == "红帐篷"

    source, _ = search(client, "地钉操作特写")
    entry = next(item for item in source["items"] if item["video_id"] == "D")
    assert send(client, event(entry, "watch", from_ms=4000, to_ms=9000,
                              occurred_at=database_now())).status_code == 204
    answer, saved = search(client, followups[-1], source_entry_id=entry["entry_id"])
    assert answer["items"] == []
    plan = saved["decision"]["query_plan"]
    assert plan["context"]["status"] == "used" and plan["specification_subject"] is None


@pytest.mark.parametrize(("query", "video_id", "expected"), [
    ("蓝帐篷能抗几级风", "D", False),
    ("红帐篷能抗几级风", "D", True),
    ("蓝帐篷能住几人", "D", False),
    ("红帐篷能住几人", "D", True),
    ("树脊帐篷多少钱，能抗几级风", "spec-neighbor", False),
    ("野岭帐篷多少钱，能抗几级风，还能住几人", "spec-combined", True),
    ("野岭帐篷能抗几级风，多少钱", "spec-combined", True),
])
def test_real_feed_original_fact_score_uses_the_same_gate(client, specifications, query, video_id, expected):
    result, _ = search(client, query)
    reply = post_list(client, "feed", uuid4().hex, {"source_request_id": result["request_id"]})
    decision = replay(reply.raise_for_status().json()["request_id"])["decision"]
    score = decision["candidates"][video_id]
    assert (score["scores"]["original"] > 0) == expected
    assert (score["original_evidence"] is not None) == expected


def test_joint_question_price_helpers_keep_the_explicit_owner():
    query = "野岭帐篷能抗几级风，多少钱"
    assert price_subject_from_query(query) == "野岭帐篷"
    assert not is_price_reference(query)
    assert is_price_reference("刚才那款能抗几级风，多少钱")

    ambiguous = "野岭帐篷能抗几级风，海边帐篷多少钱"
    assert price_subject_from_query(ambiguous) is None
    assert not is_price_reference(ambiguous)
