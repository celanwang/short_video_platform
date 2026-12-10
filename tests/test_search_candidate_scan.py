from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from conftest import database_schema
from short_video_platform.__main__ import initialize
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.query import prepare
from short_video_platform.search.recall import retrieve
from short_video_platform.search.vespa_client import Vespa
from test_lists import post_list
from test_search_media import assert_playable


QUERY = "星雾帐篷能抗几级风"


@pytest.fixture
def catalog(client, monkeypatch):
    namespace = "test-search-scan-" + uuid4().hex
    with database_schema():
        monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
        monkeypatch.setenv("SEARCH_RECALL", "lexical")
        monkeypatch.setenv("SEARCH_RERANK", "0")
        initialize()

        def build(repetitions, answer=None):
            clips = [
                {"id": f"question-{number}", "start_ms": number * 200, "end_ms": (number + 1) * 200,
                 "text": f"{QUERY}？这个问题暂未公布。"}
                for number in range(repetitions)
            ]
            evidence = {"id": "answer", "start_ms": 12_000, "end_ms": 16_000,
                        "text": "星雾帐篷可抗8级风。"}
            if answer == "repeated":
                clips.append(evidence)
            videos = [("repeated", QUERY, Jsonb(clips))]
            if answer == "verified":
                videos.append(("verified", "雪线装备介绍", Jsonb([evidence])))
            with connect() as conn, conn.cursor() as cursor:
                conn.execute("UPDATE videos SET is_visible = false")
                cursor.executemany("""
                    INSERT INTO videos (id, title, media_key, duration_ms, segments)
                    VALUES (%s, %s, 'D.mp4', 18000, %s)
                    ON CONFLICT (id) DO UPDATE SET segments = EXCLUDED.segments, is_visible = true
                    """, videos)
                index_catalog(conn)

        try:
            yield build
        finally:
            with Vespa(timeout=10) as vespa:
                vespa.remove_inactive(namespace, None)


def search(client, key):
    result = post_list(client, "search", key, {"query": QUERY}).raise_for_status().json()
    return result, replay(result["request_id"])


@pytest.mark.parametrize("owner", ["verified", "repeated"])
def test_lexical_search_explores_after_unverified_fragments(client, catalog, owner):
    catalog(20, answer=owner)
    answer_id = f"s:{owner}:answer"
    with connect() as conn:
        first_window = retrieve(conn, prepare(QUERY), limit=12, mode="lexical")
        control = retrieve(conn, prepare(QUERY), limit=24, mode="lexical")
    assert len(first_window.hits) == 12
    assert {hit["video_id"] for hit in first_window.hits} == {"repeated"}
    assert answer_id not in {hit["search_id"] for hit in first_window.hits}
    actual_rank = next(i for i, hit in enumerate(control.hits, 1) if hit["search_id"] == answer_id)
    assert actual_rank > 12

    result, saved = search(client, "answer-on-next-window")
    assert [(item["video_id"], item["start_ms"]) for item in result["items"]] == [(owner, 12_000)]
    assert_playable(client, result["items"][0])
    evidence = saved["items"][0]["evidence"]
    assert evidence["search_id"] == answer_id
    assert evidence["specifications"]["wind_rating"]["value"] == 8
    trace = saved["decision"]
    assert trace["candidate_ids"][:12] == [hit["search_id"] for hit in first_window.hits]
    assert trace["recall"]["candidates"][answer_id]["lexical"]["rank"] == actual_rank
    assert trace["recall"]["scan"]["stop"] == "playable_found"
    assert trace["recall"]["scan"]["window_sizes"] == [12, len(control.hits) - 12]
    print(f"{answer_id}: lexical rank {actual_rank}, {len(trace['candidate_ids'])} screened, 12000 ms")

    catalog(20)
    fresh, _ = search(client, "answer-removed")
    assert fresh["items"] == []
    assert search(client, "answer-on-next-window") == (result, saved)


@pytest.mark.parametrize(("repetitions", "count", "stop"), [
    (20, 21, "exhausted"),
    (47, 48, "exhausted"),
    (60, 48, "candidate_budget_exhausted"),
])
def test_search_records_exhausted_candidates_and_exact_budget(client, catalog, repetitions, count, stop):
    catalog(repetitions)
    result, saved = search(client, "no-evidenced-answer")
    trace = saved["decision"]
    assert result["items"] == [] and trace["status"] == "no_answer"
    assert len(set(trace["candidate_ids"])) == len(trace["candidate_ids"]) == count
    scan = trace["recall"]["scan"]
    assert scan["stop"] == stop
    assert scan["candidate_limit"] == 48
    assert sum(scan["window_sizes"]) == count


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_optional_modes_keep_the_fixed_candidate_window(client, catalog, monkeypatch, mode):
    catalog(20, answer="verified")
    monkeypatch.setenv("SEARCH_RECALL", mode)
    result, saved = search(client, "lexical-fallback-window")
    recall = saved["decision"]["recall"]
    assert result["items"] == []
    assert (recall["requested"], recall["used"]) == (mode, "lexical")
    assert recall["degradations"]["vector"] == "embedding_index_not_available"
    assert recall["scan"] == {"stop": "fixed_window", "candidate_limit": 12, "window_sizes": [12]}


def test_search_records_deadline_without_requesting_another_window(client, catalog, monkeypatch):
    catalog(20, answer="verified")
    clock = iter([0.0, 0.01, 2.0])
    monkeypatch.setattr("short_video_platform.search.recall.monotonic", lambda: next(clock), raising=False)
    result, saved = search(client, "deadline-after-first-window")
    scan = saved["decision"]["recall"]["scan"]
    assert result["items"] == []
    assert scan["stop"] == "deadline_exhausted" and scan["window_sizes"] == [12]
