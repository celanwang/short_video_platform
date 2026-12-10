import os
import stat
from urllib.parse import unquote

from starlette.staticfiles import StaticFiles

from ..catalog import media_dir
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


def media_available(files, key):
    # The key is appended to /media/ as-is. A URL delimiter or escape must
    # not change which file the client will actually fetch.
    if unquote(key) != key or any(character in key for character in "?#\\\t\r\n"):
        return False
    try:
        path, info = files.lookup_path(os.path.normpath(key))
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return False
        with open(path, "rb") as stream:
            return bool(stream.read(1))
    except (OSError, ValueError):
        return False


def search_catalog(conn, plan):
    recalled = retrieve(conn, plan)
    matches = match_candidates(plan, recalled.hits, recalled.actual)
    ordered, reranker = rank_matches(plan, matches, os.environ.get("SEARCH_RERANK") == "1")
    ids = list(dict.fromkeys(match.hit["video_id"] for match in ordered))
    videos = {
        row["id"]: row for row in conn.execute("""
            SELECT * FROM videos WHERE is_visible AND id = ANY(%s::text[]) FOR SHARE
            """, (ids,))
    } if ids else {}
    eligible = best_per_video(
        match for match in ordered
        if valid_match(videos.get(match.hit["video_id"]), match, plan.max_duration_ms)
    )
    files = StaticFiles(directory=media_dir(), check_dir=False)
    unplayable = []
    choices = []
    for match in eligible:
        video_id = match.hit["video_id"]
        if not media_available(files, videos[video_id]["media_key"]):
            unplayable.append(video_id)
            continue
        choices.append(Candidate(video_id, match.start_ms, search_evidence={
            **match.evidence, "search_id": match.hit["search_id"], "score": match.score,
        }))
    status = "ok" if choices else ("no_playable_candidates" if unplayable else "no_answer")
    return videos, choices, {
        "rule": {"lexical": "vespa-bm25", "vector": "vespa-vector", "hybrid": "vespa-rrf"}[recalled.actual],
        "status": status,
        "unplayable_video_ids": unplayable,
        "query_plan": plan.snapshot(), "index": recalled.index,
        "candidate_ids": [hit["search_id"] for hit in recalled.hits],
        "evidence_verification": "action",
        "recall": {"requested": recalled.requested, "used": recalled.actual,
                   "degradations": recalled.degradations,
                   "candidates": {hit["search_id"]: hit["channels"] for hit in recalled.hits}},
        "reranking": reranker,
    }
