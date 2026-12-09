from uuid import uuid4

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from test_lists import post_list


def search(client, query):
    return post_list(client, "search", uuid4().hex, {"query": query}).raise_for_status().json()


def test_whole_comparison_keeps_the_comparison_topic(client):
    plain = search(client, "高低外帐搭法对比")
    assert plain["items"][0]["video_id"] == "C"

    full = search(client, "完整的高低外帐搭法对比")
    assert [(item["video_id"], item["start_ms"]) for item in full["items"]] == [("C", 0)]
    saved = replay(full["request_id"])
    plan = saved["decision"]["query_plan"]
    assert plan["scope"] == "whole" and plan["content_type"] == "comparison"
    assert saved["items"][0]["evidence"]["segment_id"] is None


def test_whole_review_requires_a_relevant_topic_and_starts_at_zero(client):
    videos = [
        ("wrench-review", "扭力扳手实测", "记录校准后的实际扭矩"),
        ("wrench-tutorial", "扭力扳手拆装教程", "讲解扭力扳手的拆装"),
        ("light-review", "头灯续航测评", "完整的照明续航测试"),
        ("weekend-scenery", "周末雪山风景", "记录雪山日落"),
    ]
    with connect() as conn, conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO videos (id, title, media_key, duration_ms, description)
            VALUES (%s, %s, 'whole-fixture.mp4', 30000, %s)
            """, videos)
    try:
        with connect() as conn:
            index_catalog(conn)
        review = search(client, "完整的扭力扳手测评")
        assert [(item["video_id"], item["start_ms"]) for item in review["items"]] == [
            ("wrench-review", 0),
        ]
        scenery = search(client, "完整的雪山风景")
        assert [(item["video_id"], item["start_ms"]) for item in scenery["items"]] == [
            ("weekend-scenery", 0),
        ]
        assert search(client, "完整的")["items"] == []
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", ([row[0] for row in videos],))
        with connect() as conn:
            index_catalog(conn)
