from uuid import uuid4

import pytest

from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.fixtures import generate_video
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.query import prepare
from test_lists import post_list


@pytest.mark.parametrize(("condition", "expected"), [
    ("90 秒以内", 90_000),
    ("一分半以内", 90_000),
    ("一分三十秒以内", 90_000),
    ("最多一分三十秒", 90_000),
    ("少于一分三十秒", 89_999),
    ("不到一分半", 89_999),
    ("一小时二分三秒以内", 3_723_000),
    ("少于 0.0015 秒", 1),
])
def test_duration_parses_the_entire_limit(condition, expected):
    plan = prepare(f"{condition} 杠杆天平第 2 集")
    assert plan.max_duration_ms == expected
    assert plan.retrieval == "杠杆天平第 2 集"


def test_duration_preserves_independent_limits_and_unconstrained_numbers():
    plan = prepare("杠杆天平，最多一分半，少于三十秒")
    assert plan.max_duration_ms == 29_999
    plain_query = "杠杆天平第 2 集 90 秒倒计时 一分三十秒演示"
    plan = prepare(plain_query)
    assert plan.max_duration_ms is None
    assert plan.retrieval == plain_query


def test_duration_filters_real_search_at_90_second_boundary(client):
    fixtures = [("scale-short", 89_999), ("scale-exact", 90_000), ("scale-long", 90_001)]
    media_key = f"scale-{uuid4().hex}.mp4"
    generate_video("C", media_key, 90_000)
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO videos (id, title, media_key, duration_ms)
                VALUES (%s, '杠杆天平结构速览', %s, %s)
                """, [(video_id, media_key, duration) for video_id, duration in fixtures])
            index_catalog(conn)
        for suffix, cap, expected in (
            ("90秒以内", 90_000, {"scale-short", "scale-exact"}),
            ("一分半以内", 90_000, {"scale-short", "scale-exact"}),
            ("一分三十秒以内", 90_000, {"scale-short", "scale-exact"}),
            ("少于一分三十秒", 89_999, {"scale-short"}),
            ("", None, {video_id for video_id, _ in fixtures}),
        ):
            query = f"杠杆天平结构速览 {suffix}".strip()
            result = post_list(client, "search", uuid4().hex, {"query": query}).raise_for_status().json()
            assert {item["video_id"] for item in result["items"]} == expected, query
            decision = replay(result["request_id"])["decision"]
            assert decision["query_plan"]["max_duration_ms"] == cap
            assert decision["query_plan"]["retrieval"] == "杠杆天平结构速览"
            assert {candidate[2:] for candidate in decision["candidate_ids"]} == expected
    finally:
        (media_dir() / media_key).unlink()
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", ([row[0] for row in fixtures],))
        with connect() as conn:
            index_catalog(conn)
