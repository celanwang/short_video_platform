import os

from ..decisions import Candidate
from .content import Segment
from .ranking import best_per_video, match_candidates, rank_matches
from .recall import retrieve


def valid_match(video, match, max_duration_ms):
    if video is None or video["content_version"] != match.hit["content_version"]:
        return False
    if max_duration_ms is not None and video["duration_ms"] > max_duration_ms:
        return False
    evidence = match.evidence
    if not 0 <= evidence["start_ms"] < evidence["end_ms"] <= video["duration_ms"]:
        return False
    segment_id = evidence["segment_id"]
    if segment_id is None:
        return True
    return any(
        (segment.id, segment.start_ms, segment.end_ms)
        == (segment_id, evidence["start_ms"], evidence["end_ms"])
        for segment in map(Segment.from_record, video["segments"])
    )


def search_catalog(conn, plan):
    recalled = retrieve(conn, plan)
    matches = match_candidates(plan, recalled.hits, recalled.actual)
    ids = list(dict.fromkeys(match.hit["video_id"] for match in matches))
    videos = {
        row["id"]: row for row in conn.execute("""
            SELECT * FROM videos WHERE is_visible AND id = ANY(%s::text[])
            """, (ids,))
    } if ids else {}
    matches = [
        match for match in matches
        if valid_match(videos.get(match.hit["video_id"]), match, plan.max_duration_ms)
    ]
    ordered, reranker = rank_matches(plan, matches, os.environ.get("SEARCH_RERANK") == "1")
    ranked = best_per_video(ordered)
    choices = [
        Candidate(match.hit["video_id"], match.start_ms, search_evidence={
            **match.evidence, "search_id": match.hit["search_id"], "score": match.score,
        })
        for match in ranked
    ]
    return videos, choices, {
        "rule": {"lexical": "vespa-bm25", "vector": "vespa-vector", "hybrid": "vespa-rrf"}[recalled.actual],
        "status": "ok" if choices else "no_answer",
        "query_plan": plan.snapshot(), "index": recalled.index,
        "candidate_ids": [hit["search_id"] for hit in recalled.hits],
        "recall": {"requested": recalled.requested, "used": recalled.actual,
                   "degradations": recalled.degradations,
                   "candidates": {hit["search_id"]: hit["channels"] for hit in recalled.hits}},
        "reranking": reranker,
    }
