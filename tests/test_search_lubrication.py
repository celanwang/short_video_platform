from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.lubrication import documented_application
from short_video_platform.search.vespa_client import Vespa
from test_lists import post_list


@pytest.fixture
def workshop(client, monkeypatch):
    namespace = "test-lubrication-" + uuid4().hex
    rows = (
        ("oiling", 2000, "用滴管给链条点涂润滑油。"),
        ("guide-rail", 3000, "把润滑脂涂在滑轨上。"),
        ("other-part", 4000, "擦拭链条并给后轮轴上油。"),
        ("similar-part", 5000, "滴润滑油到链条保护罩的接缝。"),
        ("brush", 6000, "用刷子清洁链条并刷掉泥沙。"),
        ("wipe", 7000, "用布擦掉链条外侧多余的润滑油。"),
        ("bottle", 8000, "向镜头展示用于给链条上油的瓶子。"),
        ("solvent", 9000, "把清洁液小瓶倒过来对准链条。"),
        ("instruction-not-done", 10000, "准备给链条加一点润滑油。"),
        ("different-rail", 11000, "清洁滑轨。将润滑脂涂在连接杆上。"),
    )
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_RECALL", "lexical")
        initialize()
        try:
            with connect() as conn, conn.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES (%s, '维修工坊记录', 'D.mp4', 18000, %s)
                    """, [(video_id, Jsonb([{
                        "id": "work", "start_ms": start, "end_ms": start + 1000, "action": action,
                    }])) for video_id, start, action in rows])
                index_catalog(conn)
            yield
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def search(client, query):
    result = post_list(client, "search", uuid4().hex, {"query": query}).raise_for_status().json()
    return result, replay(result["request_id"])


@pytest.mark.parametrize(("query", "video", "part", "start"), [
    ("自行车的链条要怎么上油？", "oiling", "链条", 2000),
    ("如何给车链补点润滑剂？", "oiling", "链条", 2000),
    ("传动链该怎样滴润滑油？", "oiling", "链条", 2000),
    ("怎么给链条上润滑油？", "oiling", "链条", 2000),
    ("怎样润滑滑轨？", "guide-rail", "滑轨", 3000),
])
def test_real_search_binds_lubricant_application_to_the_part(client, workshop, query, video, part, start):
    result, saved = search(client, query)
    assert [(entry["video_id"], entry["start_ms"]) for entry in result["items"]] == [(video, start)]
    evidence = saved["items"][0]["evidence"]
    proof = evidence["verification"]
    assert proof["method"] == "lubricant_application" and proof["subject"] == part
    assert proof["field"] == "action" and proof["text"] in evidence["fields"]["action"]
    assert client.get(result["items"][0]["play_url"], headers={"Range": "bytes=0-15"}).status_code == 206


@pytest.mark.parametrize(("query", "video", "start"), [
    ("链条怎么用刷子清洁？", "brush", 6000),
    ("加完润滑油，链条外侧多余的润滑油怎么擦掉？", "wipe", 7000),
    ("链条上油后怎么擦掉余油？", "wipe", 7000),
])
def test_adjacent_operations_are_searchable_when_requested(client, workshop, query, video, start):
    result, saved = search(client, query)
    first = result["items"][0]
    assert (first["video_id"], first["start_ms"]) == (video, start)
    assert "lubrication_subject" not in saved["decision"]["query_plan"]


@pytest.mark.parametrize("text", [
    "把白布贴在链条上擦掉润滑油。",
    "用刷子清洁链条。",
    "介绍如何给链条上油。",
    "手里拿着用来给链条上油的瓶子。",
    "瓶子用于给链条上油。",
    "滴润滑油在链条保护罩上。",
    "给链条上油？",
    "链条清洁后，给后拨上油。",
    "如果骑行后有异响，给链条上油。",
])
def test_mentions_and_other_operations_are_not_evidence(text):
    assert documented_application("链条", {"action": text}) is None
