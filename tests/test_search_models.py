from dataclasses import replace

from short_video_platform.search.models import ModelUnavailable
from short_video_platform.search.query import prepare
from short_video_platform.search.ranking import Match, rank_matches
from short_video_platform.search.recall import fuse


def test_rrf_keeps_provenance_and_caps_total_candidates():
    def item(identifier, score):
        return {"search_id": identifier, "score": score}

    combined = fuse({
        "lexical": [item("a", 99), item("shared", 2), item("lexical", 1)],
        "vector": [item("b", 0.9), item("shared", 0.7), item("vector", 0.6)],
    }, 3)
    assert [hit["search_id"] for hit in combined] == ["shared", "a", "b"]
    assert combined[0]["channels"] == {
        "lexical": {"rank": 2, "score": 2},
        "vector": {"rank": 2, "score": 0.7},
    }


def test_reranker_compares_same_candidates_using_original_query(monkeypatch):
    original = "原查询"
    plan = replace(prepare(original), retrieval="改写查询")
    candidates = [
        Match({"search_id": "a", "title": "标题甲"}, {}, 2),
        Match({"search_id": "b", "title": "标题乙"}, {}, 1),
    ]

    def score(query, passages):
        assert query == original
        assert passages == ["标题甲", "标题乙"]
        return [0.15, 1.4]

    monkeypatch.setattr("short_video_platform.search.ranking.rerank", score)
    ranked, decision = rank_matches(plan, candidates, True)
    assert decision["used"]
    assert [match.hit["search_id"] for match in ranked] == ["b", "a"]
    assert ranked[0].evidence["baseline_score"] == 1

    def timeout(*args):
        raise ModelUnavailable("model_timeout")

    monkeypatch.setattr("short_video_platform.search.ranking.rerank", timeout)
    assert rank_matches(plan, candidates, True) == (
        candidates, {"requested": True, "used": False, "degradation": "model_timeout"},
    )
