"""Session feedback, lexical candidate retrieval and deterministic natural ranking."""

from collections import defaultdict
from itertools import zip_longest
import re

from .catalog import media_dir
from .decisions import Candidate
from .player.watch import overlap, watch_intervals
from .search.content import Segment
from .search.index import active_generation
from .search.lexical import terms
from .search.query import prepare, supports_facts
from .search.vespa_client import IndexUnavailable, Vespa, namespace


VERSION = "session-content-v1"
CANDIDATE_LIMIT = 8
NATURAL_LIMIT = 4
WEIGHTS = {"original": 0.60, "watch": 0.30, "base": 0.10}
QUESTION_FILLER = re.compile(r"刚才|刚刚|前面|那个|这套|这个|怎么|怎样|如何|请问|[吗呢]")


def confirmed_feedback(conn, session):
    return conn.execute("""
        SELECT statement_timestamp() AS read_at, ARRAY(
            SELECT jsonb_build_object(
                'event_id', e.id, 'entry_id', item->>'entry_id', 'video_id', item->>'video_id',
                'content_version', item->'content_version', 'type', e.type,
                'from_ms', e.from_ms, 'to_ms', e.to_ms)
            FROM result_lists l JOIN player_events e ON e.request_id = l.id
            CROSS JOIN LATERAL (SELECT l.items -> (e.position - 1) AS item) delivered
            WHERE l.session_id = %s AND e.type IN ('impression', 'watch', 'seek')
            ORDER BY e.occurred_at, e.received_at, e.id
        ) AS events
        """, (session,)).fetchone()


def watched_actions(events, videos):
    entries = defaultdict(list)
    for event in events:
        if event["type"] in {"watch", "seek"}:
            entries[event["entry_id"]].append(event)

    actions, ignored = [], []
    for entry_id, entry in entries.items():
        if not any(event["type"] == "watch" for event in entry):
            continue
        video_id = entry[0]["video_id"]
        version = entry[0]["content_version"]
        video = videos.get(video_id)
        if not video or not video["is_visible"] or video["content_version"] != version:
            ignored.append({"entry_id": entry_id, "video_id": video_id, "content_version": version,
                            "reason": "unavailable_or_changed_content"})
            continue
        covered, rewatched = watch_intervals(entry)
        for segment in map(Segment.from_record, video["segments"]):
            covered_ms = overlap(covered, segment.start_ms, segment.end_ms)
            if not covered_ms:
                continue
            rewatch_ms = overlap(rewatched, segment.start_ms, segment.end_ms)
            actions.append({
                "entry_id": entry_id, "video_id": video_id, "content_version": version,
                "segment_id": segment.id, "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                "text": f"{segment.transcript} {segment.action}".strip(),
                "covered_ms": covered_ms, "rewatch_ms": rewatch_ms,
                "covered_intervals": [(max(left, segment.start_ms), min(right, segment.end_ms))
                                      for left, right in covered if left < segment.end_ms and right > segment.start_ms],
                "rewatched_intervals": [(max(left, segment.start_ms), min(right, segment.end_ms))
                                        for left, right in rewatched if left < segment.end_ms and right > segment.start_ms],
                "event_ids": [event["event_id"] for event in entry if (
                    event["type"] == "watch" and event["from_ms"] < segment.end_ms
                    and event["to_ms"] > segment.start_ms
                )],
            })
    return actions, ignored


def eligible_catalog(videos, current_video, seen):
    eligible, excluded = [], {}
    root = media_dir()
    for video_id, video in videos.items():
        media = (root / video["media_key"]).resolve()
        if video_id == current_video:
            excluded[video_id] = "current_video"
        elif video_id in seen:
            excluded[video_id] = "already_exposed"
        elif not video["is_visible"]:
            excluded[video_id] = "hidden"
        elif not media.is_relative_to(root) or not media.is_file():
            excluded[video_id] = "media_unavailable"
        else:
            eligible.append(video_id)
    return eligible, excluded


def retrieve_channels(conn, queries, videos, excluded):
    hits = {channel: [] for channel in queries}
    failures, index = {}, None
    active = {channel: tokens for channel, tokens in queries.items() if tokens}
    if not active:
        return hits, failures, index
    name = namespace()
    with Vespa(timeout=0.6) as vespa:
        try:
            index = active_generation(conn, name)
            vespa.check_generation(name, index["generation"])
        except IndexUnavailable as error:
            return hits, {"index": str(error)}, index
        for channel, tokens in active.items():
            try:
                rows = vespa.search(index["generation"], tokens, limit=2 * CANDIDATE_LIMIT)
            except IndexUnavailable as error:
                failures[channel] = str(error)
                continue
            for row in rows:
                video_id = row["video_id"]
                video = videos.get(video_id)
                reason = (
                    "unknown_video" if video is None else
                    "stale_version" if row["content_version"] != video["content_version"] else
                    excluded.get(video_id)
                )
                hits[channel].append({
                    "video_id": video_id, "content_version": row["content_version"],
                    "search_id": row["search_id"], "segment_id": row.get("segment_id"),
                    "bm25": row["score"], "filter": reason,
                })
    return hits, failures, index


def unique_terms(text, limit=96):
    return tuple(dict.fromkeys(terms(text)))[:limit]


def candidate_pool(channels, base, limit=CANDIDATE_LIMIT):
    # Interleave content channels before filling unused slots with the base order.
    per_channel = [
        list(dict.fromkeys(hit["video_id"] for hit in hits if hit["filter"] is None))
        for hits in channels.values()
    ]
    merged = dict.fromkeys(
        video_id for row in zip_longest(*per_channel) for video_id in row if video_id is not None
    )
    merged.update(dict.fromkeys(base))
    return list(merged)[:limit]


def passages(video):
    yield {"field": "title", "text": video["title"]}
    if video["description"]:
        yield {"field": "description", "text": video["description"]}
    for segment in map(Segment.from_record, video["segments"]):
        yield {"field": "segment", "segment_id": segment.id,
               "text": f"{segment.transcript} {segment.action}".strip()}


def lexical_score(query, tokens):
    common = len(query & tokens)
    return 0.75 * common / len(query) + 0.25 * common / max(1, len(tokens)) if query else 0.0


def score_candidate(video, plan, original_terms, actions, weights):
    material = [(passage, set(terms(passage["text"]))) for passage in passages(video)]
    original, original_evidence = 0.0, None
    for passage, tokens in material:
        score = lexical_score(original_terms, tokens)
        if plan.facts:
            # A fact-seeking question needs an actual fact in the material.
            score = 0.8 + 0.2 * score if score and supports_facts(plan, passage["text"]) else 0.0
        if score > original:
            original, original_evidence = score, passage

    watched, watch_evidence = 0.0, None
    for action, action_terms in actions:
        length = action["end_ms"] - action["start_ms"]
        strength = (0.65 * action["covered_ms"] + 0.35 * action["rewatch_ms"]) / length
        for passage, tokens in material:
            score = strength * lexical_score(action_terms, tokens)
            if score > watched:
                watched = score
                watch_evidence = {"entry_id": action["entry_id"], "segment_id": action["segment_id"],
                                  "candidate": passage}
    scores = {"original": original, "watch": watched, "base": 0.5}
    contributions = {name: round(value * weights[name], 6) for name, value in scores.items()}
    return {
        "scores": {name: round(value, 6) for name, value in scores.items()},
        "contributions": contributions, "total": round(sum(contributions.values()), 6),
        "original_evidence": original_evidence, "watch_evidence": watch_evidence,
    }


def recommend(conn, session, source, current_video, videos):
    feedback = confirmed_feedback(conn, session)
    events = list({event["event_id"]: event for event in feedback["events"]}.values())
    seen = {event["video_id"] for event in events if event["type"] == "impression"}
    actions, ignored = watched_actions(events, videos)
    action_terms = [(action, set(terms(action["text"]))) for action in actions]
    base, excluded = eligible_catalog(videos, current_video, seen)

    query_plan = (source["decision"].get("query_plan") or {}) if source else {}
    original = (query_plan.get("original") or source["query"] or "") if source else ""
    plan = prepare(original)
    rewrite = query_plan.get("rewrite")
    used_rewrite = rewrite["query"] if rewrite and rewrite.get("status") == "used" else ""
    queries = {
        "original": unique_terms(QUESTION_FILLER.sub(" ", plan.retrieval)),
        "watch": unique_terms(" ".join(action["text"] for action in actions)),
        "rewrite": unique_terms(used_rewrite),
    }
    channels, failures, index = retrieve_channels(conn, queries, videos, excluded)
    pool = candidate_pool(channels, base)
    active = {"original": bool(queries["original"]), "watch": bool(actions), "base": True}
    scale = sum(WEIGHTS[name] for name, present in active.items() if present)
    weights = {name: (value / scale if active[name] else 0.0) for name, value in WEIGHTS.items()}
    scored = {vid: score_candidate(videos[vid], plan, set(queries["original"]), action_terms, weights)
              for vid in pool}
    ranked = sorted(pool, key=lambda vid: (-scored[vid]["total"], vid))
    natural = ranked[:NATURAL_LIMIT]

    sources = defaultdict(list)
    for channel, hits in channels.items():
        for vid in dict.fromkeys(hit["video_id"] for hit in hits if hit["filter"] is None):
            sources[vid].append(channel)
    for vid in base:
        sources[vid].append("base")
    candidates = {
        vid: {
            "content_version": video["content_version"], "sources": sources[vid],
            "filter": excluded.get(vid) or (
                None if vid in natural else "feed_limit" if vid in scored else "candidate_limit"
            ),
            **scored.get(vid, {}),
        }
        for vid, video in videos.items()
    }

    context = query_plan.get("context") or {}
    referenced_watch_ids = {watch["event_id"] for watch in context.get("visible_watches", [])}
    visible_watch_ids = [event["event_id"] for event in events if event["type"] == "watch"]
    decision = {
        "rule": "session_content", "version": VERSION, "index": index, "weights": weights,
        "source": {"request_id": source["id"] if source else None, "original": original,
                   "current_video_id": current_video, "source_entry_id": source["source_entry_id"] if source else None,
                   "rewrite": rewrite, "rewrite_evidence": context.get("evidence"),
                   "rewrite_watch_event_id": (context.get("watch") or {}).get("event_id")},
        "feedback": {
            "read_at": feedback["read_at"].isoformat(),
            "visible_event_ids": [event["event_id"] for event in events],
            "visible_watch_event_ids": visible_watch_ids,
            "referenced_visible_watch_event_ids": [i for i in visible_watch_ids if i in referenced_watch_ids],
            "seen_video_ids": sorted(seen), "actions": actions, "ignored_entries": ignored,
        },
        "channels": channels, "channel_failures": failures,
        "candidate_limit": CANDIDATE_LIMIT, "natural_limit": NATURAL_LIMIT,
        "candidates": candidates, "natural_order": natural,
    }
    return [Candidate(vid) for vid in natural], decision
