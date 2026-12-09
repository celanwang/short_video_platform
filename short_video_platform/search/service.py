from ..decisions import Candidate
from .content import Segment
from .index import INDEX_FORMAT, active_generation
from .lexical import terms
from .ranking import best_per_video, match_candidates
from .vespa_client import Vespa, namespace


def retrieve(conn, plan, *, limit=12):
    name = namespace()
    index = active_generation(conn, name)
    with Vespa() as vespa:
        vespa.check_generation(name, index["generation"])
        hits = vespa.search(index["generation"], tuple(dict.fromkeys(terms(plan.retrieval))),
                            limit=limit, max_duration_ms=plan.max_duration_ms)
    return index, hits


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
    index, hits = retrieve(conn, plan)
    matches = match_candidates(plan, hits)
    ids = list(dict.fromkeys(match.hit["video_id"] for match in matches))
    videos = {
        row["id"]: row for row in conn.execute("""
            SELECT * FROM videos WHERE is_visible AND id = ANY(%s::text[])
            """, (ids,))
    } if ids else {}
    ranked = best_per_video(
        match for match in matches
        if valid_match(videos.get(match.hit["video_id"]), match, plan.max_duration_ms)
    )
    choices = [
        Candidate(match.hit["video_id"], match.start_ms, search_evidence={
            **match.evidence, "search_id": match.hit["search_id"], "score": match.score,
        })
        for match in ranked
    ]
    return videos, choices, {
        "rule": "vespa-bm25", "status": "ok" if choices else "no_answer",
        "query_plan": plan.snapshot(), "index": {"format": INDEX_FORMAT, **index},
        "candidate_ids": [hit["search_id"] for hit in hits],
    }
