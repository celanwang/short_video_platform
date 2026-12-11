from contextlib import closing
import os

from ..decisions import Candidate
from ..media import cached_media_check
from .content import Segment
from .ranking import best_per_video, match_candidates, rank_matches
from .recall import LEXICAL_CANDIDATE_LIMIT, LEXICAL_DEADLINE_SECONDS, WINDOW_SIZE, online_windows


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


def playable_matches(conn, plan, recalled, media_check, media_status):
    matches = match_candidates(plan, recalled.hits, recalled.actual)
    ids = list(dict.fromkeys(match.hit["video_id"] for match in matches))
    videos = {
        row["id"]: row for row in conn.execute("""
            SELECT * FROM videos WHERE is_visible AND id = ANY(%s::text[]) FOR SHARE
            """, (ids,))
    } if ids else {}
    playable = []
    for match in matches:
        video_id = match.hit["video_id"]
        video = videos.get(video_id)
        if not valid_match(video, match, plan.max_duration_ms):
            continue
        if video_id not in media_status:
            media_status[video_id] = media_check(video["media_key"])
        if media_status[video_id]:
            playable.append(match)
    return videos, playable


def search_catalog(conn, plan, media_check=None):
    if media_check is None:
        media_check = cached_media_check()
    media_status, candidates, window_sizes = {}, {}, []
    stop = "deadline_exhausted"
    with closing(online_windows(conn, plan)) as windows:
        for window in windows:
            recalled = window.recall
            candidates.update((hit["search_id"], hit["channels"]) for hit in recalled.hits)
            window_sizes.append(len(recalled.hits))
            videos, playable = playable_matches(conn, plan, recalled, media_check, media_status)
            if window.stop == "fixed_window":
                stop = window.stop
                break
            if playable or window.stop:
                stop = "playable_found" if playable else window.stop
                break

    ordered, reranker = rank_matches(plan, playable, os.environ.get("SEARCH_RERANK") == "1")
    choices = [
        Candidate(match.hit["video_id"], match.start_ms, search_evidence={
            **match.evidence, "search_id": match.hit["search_id"], "score": match.score,
        })
        for match in best_per_video(ordered)
    ]
    unplayable = [video_id for video_id, available in media_status.items() if not available]
    scan = {"stop": stop, "window_sizes": window_sizes, "candidate_limit": WINDOW_SIZE}
    if recalled.requested == "lexical":
        scan.update(candidate_limit=LEXICAL_CANDIDATE_LIMIT,
                    deadline_ms=int(1000 * LEXICAL_DEADLINE_SECONDS))
    status = "ok" if choices else ("no_playable_candidates" if unplayable else "no_answer")
    return videos, choices, {
        "rule": {"lexical": "vespa-bm25", "vector": "vespa-vector", "hybrid": "vespa-rrf"}[recalled.actual],
        "status": status,
        "unplayable_video_ids": unplayable,
        "query_plan": plan.snapshot(), "index": recalled.index,
        "candidate_ids": list(candidates),
        "evidence_verification": "action",
        "recall": {"requested": recalled.requested, "used": recalled.actual,
                   "degradations": recalled.degradations,
                   "candidates": candidates, "scan": scan},
        "reranking": reranker,
    }
