"""Session feedback, lexical candidate retrieval and deterministic natural ranking."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from itertools import islice, zip_longest
import re
from time import monotonic

from psycopg import sql

from .catalog import media_dir
from .decisions import Candidate
from .player.feedback_time import READ_TIME, TIME_POLICY, available_at
from .player.watch import merge, overlap, watch_intervals
from .search.content import Segment
from .search.index import active_generation
from .search.lexical import terms
from .search.price import is_price_reference, match_price, price_subject_from_evidence, price_subject_from_query
from .search.query import prepare, supports_facts
from .search.specifications import SPECIFICATION_QUESTIONS, match_specifications
from .search.vespa_client import IndexUnavailable, Vespa, namespace


VERSION = "session-content-v6"
CANDIDATE_LIMIT = 8
NATURAL_LIMIT = 4
RECALL_SECONDS = 0.6
RECALL_BACKFILL_WINDOWS = tuple(CANDIDATE_LIMIT * size for size in (2, 4, 8))
WATCH_TERM_LIMIT = 96
HISTORY_TERM_RESERVE = 32
HISTORY_MATCH_WEIGHT = 0.5
WEIGHTS = {"original": 0.60, "watch": 0.30, "base": 0.10}
QUESTION_FILLER = re.compile(r"刚才|刚刚|前面|那个|这套|这个|怎么|怎样|如何|请问|[吗呢]")
COLD_QUALITY_WEIGHTS = {"description_detail": 0.35, "timed_coverage": 0.25,
                        "title_detail": 0.10, "duration": 0.30}
COLD_NOVELTY_WEIGHT = 0.35


def confirmed_feedback(conn, session):
    # Both sets are captured by one PostgreSQL statement and one MVCC snapshot.
    return conn.execute(sql.SQL("""
        SELECT statement_timestamp() AS read_at,
            COALESCE(array_agg(jsonb_build_object(
                'event_id', e.id, 'entry_id', item->>'entry_id', 'video_id', item->>'video_id',
                'content_version', item->'content_version', 'type', e.type,
                'from_ms', e.from_ms, 'to_ms', e.to_ms)
                ORDER BY e.occurred_at, e.received_at, e.id)
                FILTER (WHERE {available}), ARRAY[]::jsonb[]) AS events,
            COALESCE(array_agg(e.id ORDER BY e.received_at, e.id)
                FILTER (WHERE NOT ({available})), ARRAY[]::text[]) AS clock_ahead_event_ids
        FROM result_lists l JOIN player_events e ON e.request_id = l.id
        CROSS JOIN LATERAL (SELECT l.items -> (e.position - 1) AS item) delivered
        WHERE l.session_id = %s AND e.type IN ('impression', 'watch', 'seek')
            AND e.received_at <= statement_timestamp()
        """).format(available=available_at(READ_TIME)), (session,)).fetchone()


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


def media_available(root, key):
    media = (root / key).resolve()
    return media.is_relative_to(root) and media.is_file()


def eligible_catalog(videos, current_video, seen, pending):
    eligible, excluded = [], {}
    root = media_dir()
    playable = {}
    for video_id, video in videos.items():
        if video_id == current_video:
            excluded[video_id] = "current_video"
        elif video_id in seen:
            excluded[video_id] = "already_exposed"
        elif video_id in pending:
            excluded[video_id] = "already_queued"
        elif not video["is_visible"]:
            excluded[video_id] = "hidden"
        else:
            key = video["media_key"]
            if key not in playable:
                playable[key] = media_available(root, key)
            if playable[key]:
                eligible.append(video_id)
            else:
                excluded[video_id] = "media_unavailable"
    return eligible, excluded


@dataclass
class RecallLane:
    window_size: int
    target: int
    accepted: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    video_ids: set = field(default_factory=set)
    windows: list = field(default_factory=list)
    offset: int = 0
    stop: str | None = None

    def hits(self):
        return (self.accepted + self.rejected)[:self.window_size]

    def trace(self):
        counts = Counter()
        for window in self.windows:
            counts.update(window["filters"])
        return {"windows": self.windows, "request_count": len(self.windows), "raw_hits": self.offset,
                "eligible_videos": len(self.video_ids), "target": self.target, "filters": dict(counts),
                "stop": self.stop or "window_budget"}


def scan_channel(vespa, generation, name, tokens, lane, limit, deadline, videos, excluded):
    start = monotonic()
    remaining = deadline - start
    if remaining <= 0:
        lane.stop = "deadline"
        return "Recall deadline reached"

    window = {"offset": lane.offset, "limit": limit, "raw_hits": 0, "eligible_added": 0, "filters": {}}
    lane.windows.append(window)
    try:
        rows = vespa.search(generation, tokens, limit=limit, offset=lane.offset, timeout=remaining)
    except IndexUnavailable as error:
        lane.stop = "deadline" if monotonic() >= deadline else "error"
        window["elapsed_ms"] = round((monotonic() - start) * 1000, 3)
        return str(error)
    window["elapsed_ms"] = round((monotonic() - start) * 1000, 3)
    window["raw_hits"] = len(rows)
    lane.offset += len(rows)

    reasons = Counter()
    before = len(lane.video_ids)
    for row in rows:
        video_id = row["video_id"]
        video = videos.get(video_id)
        reason = (
            "unknown_video" if video is None else
            "stale_version" if row["content_version"] != video["content_version"] else
            excluded.get(video_id) or ("duplicate_video" if video_id in lane.video_ids else None)
        )
        hit = {"video_id": video_id, "content_version": row["content_version"], "search_id": row["search_id"],
               "segment_id": row.get("segment_id"), "bm25": row["score"], "filter": reason}
        if name in {"recent_watch", "history_watch"}:
            hit["lane"] = name.removesuffix("_watch")
        if reason:
            reasons[reason] += 1
            if len(lane.rejected) < lane.window_size:
                lane.rejected.append(hit)
        else:
            lane.video_ids.add(video_id)
            if len(lane.accepted) < lane.window_size:
                lane.accepted.append(hit)
    window["eligible_added"] = len(lane.video_ids) - before
    window["filters"] = dict(reasons)
    if len(lane.video_ids) >= lane.target:
        lane.stop = "target_met"
    elif len(rows) < limit:
        lane.stop = "exhausted"
    return None


def retrieve_channels(conn, queries, videos, excluded):
    hits = {"original": [], "watch": [], "rewrite": []}
    failures, index = {}, None
    active = {channel: tokens for channel, tokens in queries.items() if tokens}
    if not active:
        return hits, failures, index, {}
    eligible_count = len(videos) - len(excluded)
    split_watch = "recent_watch" in active and "history_watch" in active
    window_sizes = {"recent_watch": 12, "history_watch": 4} if split_watch else {}
    lanes = {}
    for name in active:
        window = window_sizes.get(name, 2 * CANDIDATE_LIMIT)
        target = min(eligible_count, window // 2)
        lanes[name] = RecallLane(window, target, stop=None if target else "no_eligible_videos")
    if not eligible_count:
        return hits, failures, index, {name: lane.trace() for name, lane in lanes.items()}

    name = namespace()
    with Vespa(timeout=RECALL_SECONDS) as vespa:
        try:
            index = active_generation(conn, name)
            deadline = monotonic() + RECALL_SECONDS
            vespa.check_generation(name, index["generation"])
        except IndexUnavailable as error:
            for lane in lanes.values():
                lane.stop = "index_unavailable"
            return hits, {"index": str(error)}, index, {name: lane.trace() for name, lane in lanes.items()}

        # Give every lane its initial window before spending the shared budget on backfill.
        for window in (None, *RECALL_BACKFILL_WINDOWS):
            for channel, lane in lanes.items():
                if lane.stop:
                    continue
                error = scan_channel(vespa, index["generation"], channel, active[channel], lane,
                                     window or lane.window_size, deadline, videos, excluded)
                if error:
                    failures[channel] = error
            if all(lane.stop for lane in lanes.values()):
                break

    for channel in ("original", "rewrite"):
        if channel in lanes:
            hits[channel] = lanes[channel].hits()
    recent = iter(lanes["recent_watch"].hits() if "recent_watch" in lanes else ())
    historical_hits = lanes["history_watch"].hits() if "history_watch" in lanes else ()
    for historical in historical_hits:
        hits["watch"].extend(islice(recent, 3))
        hits["watch"].append(historical)
    hits["watch"].extend(recent)
    return hits, failures, index, {name: lane.trace() for name, lane in lanes.items()}


def unique_terms(text, limit=WATCH_TERM_LIMIT):
    return tuple(dict.fromkeys(terms(text)))[:limit]


def action_identity(action):
    return action["video_id"], action["content_version"], action["segment_id"]


def watch_query(actions, events):
    """Reserve terms for the latest watched action and supplement from history."""
    chronology = {event["event_id"]: position for position, event in enumerate(events)}
    ordered = sorted(actions, key=lambda action: (-chronology[action["event_ids"][-1]],
                                                   -action["start_ms"], action["segment_id"]))
    distinct = {}
    for action in ordered:
        distinct.setdefault(action_identity(action), action)
    distinct_actions = list(distinct.values())
    lanes = {"recent": distinct_actions[:1], "history": distinct_actions[1:]}
    cursors = {
        lane: ((i, token) for row in zip_longest(*(unique_terms(action["text"]) for action in entries))
               for i, token in enumerate(row) if token is not None)
        for lane, entries in lanes.items()
    }
    selected, used, contributions = {"recent": [], "history": []}, set(), Counter()

    def take(lane, count):
        for i, token in cursors[lane]:
            if token in used:
                continue
            used.add(token)
            selected[lane].append(token)
            contributions[lane, i] += 1
            if len(selected[lane]) == count:
                break

    take("recent", WATCH_TERM_LIMIT - HISTORY_TERM_RESERVE)
    take("history", HISTORY_TERM_RESERVE)
    for lane in lanes:
        if len(used) < WATCH_TERM_LIMIT:
            take(lane, len(selected[lane]) + WATCH_TERM_LIMIT - len(used))

    trace = {
        "term_limit": WATCH_TERM_LIMIT, "history_term_reserve": HISTORY_TERM_RESERVE,
        "terms": selected,
        "contributors": [
            {"lane": lane, "entry_id": action["entry_id"], "segment_id": action["segment_id"],
             "event_id": action["event_ids"][-1], "term_count": contributions[lane, i]}
            for lane, entries in lanes.items() for i, action in enumerate(entries)
            if contributions[lane, i]
        ],
    }
    return trace, next(iter(distinct), None)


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


def passages(video, *, for_facts=False):
    if not for_facts:
        yield {"field": "title", "text": video["title"]}
    if video["description"]:
        description = video["description"]
        yield {"field": "description", "text": description,
               **({"fields": {"description": description}} if for_facts else {})}
    for segment in map(Segment.from_record, video["segments"]):
        fields = {"transcript": segment.transcript, "action": segment.action}
        if for_facts:
            yield {"field": "segment", "segment_id": segment.id,
                   "start_ms": segment.start_ms, "end_ms": segment.end_ms, "fields": fields,
                   "text": "\n".join(filter(None, fields.values()))}
            continue
        yield {"field": "segment", "segment_id": segment.id,
               "text": " ".join(filter(None, fields.values()))}


def cold_start_pool(base, videos):
    # Compare editorial completeness and avoid repeated topics in the same page.
    profiles, topics, qualities, neighbors = {}, {}, {}, {}
    for vid in base:
        video = videos[vid]
        title, description = set(terms(video["title"])), set(terms(video["description"]))
        segments = [Segment.from_record(record) for record in video["segments"]]
        annotated = merge((segment.start_ms, segment.end_ms) for segment in segments)
        duration = video["duration_ms"]
        profile = {
            "description_detail": min(len(description) / 20, 1.0),
            "timed_coverage": overlap(annotated, 0, duration) / duration,
            "title_detail": min(len(title) / 10, 1.0),
            "duration": min(duration / 60_000, 1.0),
        }
        profiles[vid] = profile
        qualities[vid] = sum(value * COLD_QUALITY_WEIGHTS[name] for name, value in profile.items())
        topics[vid] = title | description
        neighbors[vid] = (0.0, None)

    def priority(vid):
        return (1 - COLD_NOVELTY_WEIGHT) * qualities[vid] + COLD_NOVELTY_WEIGHT * (1 - neighbors[vid][0])

    pool, details = [], []
    while neighbors and len(pool) < CANDIDATE_LIMIT:
        # Identical media can tie; use the ID only after stable content fields.
        vid = min(neighbors, key=lambda key: (-priority(key), videos[key]["title"].casefold(),
                                             videos[key]["description"], videos[key]["media_key"], key))
        similarity, nearest = neighbors[vid]
        details.append({
            "video_id": vid, "features": profiles[vid], "metadata_score": round(qualities[vid], 6),
            "novelty": round(1 - similarity, 6), "similar_to_video_id": nearest,
            "score": round(priority(vid), 6),
        })
        pool.append(vid)
        del neighbors[vid]
        for other, (maximum, _) in neighbors.items():
            shared = len(topics[vid] & topics[other])
            similarity = shared / max(1, len(topics[vid]) + len(topics[other]) - shared)
            if similarity > maximum:
                neighbors[other] = (similarity, vid)
    return pool, {
        "quality_weights": COLD_QUALITY_WEIGHTS, "novelty_weight": COLD_NOVELTY_WEIGHT,
        "selected": details,
    }


def lexical_score(query, tokens):
    common = len(query & tokens)
    return 0.75 * common / len(query) + 0.25 * common / max(1, len(tokens)) if query else 0.0


def recommendation_price_subject(plan, context, actions):
    if "price" not in plan.facts:
        return None, None
    explicit = price_subject_from_query(plan.original)
    if explicit or not is_price_reference(plan.original) or context.get("status") != "used":
        return explicit, None
    evidence = context["evidence"]
    watched = context["watch"]["event_id"]
    if not any(action["entry_id"] == context["source_entry_id"]
               and action["segment_id"] == evidence["segment_id"]
               and watched in action["event_ids"] for action in actions):
        return None, None
    subject = price_subject_from_evidence(evidence["transcript"], evidence["action"])
    return (subject, watched) if subject else (None, None)


def recommendation_specification_subject(plan, searched, context, actions, videos):
    # Older search snapshots can still verify an explicit question. A missing
    # decision about a reference cannot be filled in from later watches.
    if "specification_subject" not in searched:
        return plan.specification_subject, None
    subject = searched["specification_subject"]
    if not subject or plan.specification_subject:
        return subject, None

    watched = (context.get("watch") or {}).get("event_id")
    evidence = context.get("evidence") or {}
    video_id = context.get("video_id")
    if context.get("status") != "used" or not watched or not any(
        action["entry_id"] == context.get("source_entry_id")
        and action["video_id"] == video_id
        and action["content_version"] == context.get("content_version")
        and action["segment_id"] == evidence.get("segment_id")
        and watched in action["event_ids"]
        for action in actions
    ):
        return None, None
    if not media_available(media_dir(), videos[video_id]["media_key"]):
        return None, None
    return subject, watched


def fact_proofs(plan, text):
    quote = match_price(plan.price_subject, text) if "price" in plan.facts else None
    if "price" in plan.facts and not quote:
        return None
    specifications = match_specifications(plan.specification_subject, text, facts=plan.facts)
    if not supports_facts(plan, text, price_evidence=quote, specifications=specifications):
        return None
    return {
        **({"price": quote} if quote else {}),
        **({"specifications": specifications} if specifications else {}),
    }


def fact_match(video, plan, tokens):
    # Require each fact in one candidate passage. Check the complete trusted
    # material first so contradictory claims elsewhere cannot be ignored.
    trusted = list(passages(video, for_facts=True))
    if not fact_proofs(plan, "\n".join(passage["text"] for passage in trusted)):
        return 0.0, None
    matches = []
    for passage in trusted:
        proofs = fact_proofs(plan, passage["text"])
        if not proofs:
            continue
        fields = passage["fields"]
        if price := proofs.get("price"):
            price["field"] = next(field for field, text in fields.items() if price["text"] in text)
        for claim in proofs.get("specifications", {}).values():
            claim["field"] = next(field for field, text in fields.items() if claim["text"] in text)
        score = 0.8 + 0.2 * lexical_score(tokens, set(terms(passage["text"])))
        matches.append((score, {**passage, **proofs}))
    return max(matches, default=(0.0, None), key=lambda match: match[0])


def original_match(video, plan, tokens, material):
    if plan.facts:
        return fact_match(video, plan, tokens)
    best, evidence = 0.0, None
    for passage, passage_tokens in material:
        score = lexical_score(tokens, passage_tokens)
        if score > best:
            best, evidence = score, passage
    return best, evidence


def score_candidate(video, plan, original_terms, actions, weights, base_score=0.5):
    material = ([(passage, set(terms(passage["text"]))) for passage in passages(video)]
                if original_terms or actions else [])
    original, original_evidence = original_match(video, plan, original_terms, material)

    watched, watch_evidence = 0.0, None
    for action, action_terms, recency_weight in actions:
        length = action["end_ms"] - action["start_ms"]
        strength = (0.65 * action["covered_ms"] + 0.35 * action["rewatch_ms"]) / length
        for passage, tokens in material:
            score = strength * recency_weight * lexical_score(action_terms, tokens)
            if score > watched:
                watched = score
                watch_evidence = {"entry_id": action["entry_id"], "segment_id": action["segment_id"],
                                  "recency_weight": recency_weight, "candidate": passage}
    scores = {"original": original, "watch": watched, "base": base_score}
    contributions = {name: round(value * weights[name], 6) for name, value in scores.items()}
    return {
        "scores": {name: round(value, 6) for name, value in scores.items()},
        "contributions": contributions, "total": round(sum(contributions.values()), 6),
        "original_evidence": original_evidence, "watch_evidence": watch_evidence,
    }


def recommend(conn, session, source, current_video, videos, queued=()):
    feedback = confirmed_feedback(conn, session)
    events = list({event["event_id"]: event for event in feedback["events"]}.values())
    seen = {event["video_id"] for event in events if event["type"] == "impression"}
    pending = set(queued) - seen
    actions, ignored = watched_actions(events, videos)
    watch_recall, latest_action = watch_query(actions, events)
    action_terms = [(action, set(terms(action["text"])),
                     1.0 if action_identity(action) == latest_action else HISTORY_MATCH_WEIGHT)
                    for action in actions]
    base, excluded = eligible_catalog(videos, current_video, seen, pending)

    query_plan = (source["decision"].get("query_plan") or {}) if source else {}
    original = (query_plan.get("original") or source["query"] or "") if source else ""
    plan = prepare(original)
    if "facts" in query_plan:
        plan = replace(plan, facts=tuple(query_plan["facts"]))
    context = query_plan.get("context") or {}
    specification_subject, specification_subject_watch = None, None
    asks_specification = any(fact in SPECIFICATION_QUESTIONS for fact in plan.facts)
    if asks_specification:
        specification_subject, specification_subject_watch = recommendation_specification_subject(
            plan, query_plan, context, actions, videos,
        )
        price_subject = (query_plan.get("price_subject") or specification_subject) if "price" in plan.facts else None
        price_subject_watch = specification_subject_watch if price_subject else None
    else:
        price_subject, price_subject_watch = recommendation_price_subject(plan, context, actions)
    plan = replace(plan, specification_subject=specification_subject, price_subject=price_subject)
    rewrite = query_plan.get("rewrite")
    used_rewrite = rewrite["query"] if rewrite and rewrite.get("status") == "used" else ""
    queries = {
        "original": unique_terms(QUESTION_FILLER.sub(" ", plan.retrieval)),
        "recent_watch": watch_recall["terms"]["recent"],
        "history_watch": watch_recall["terms"]["history"],
        "rewrite": unique_terms(used_rewrite),
    }
    channels, failures, index, retrieval = retrieve_channels(conn, queries, videos, excluded)
    active = {"original": bool(queries["original"]), "watch": bool(actions), "base": True}
    cold = not any(queries.values())
    pool, cold_trace = cold_start_pool(base, videos) if cold else (candidate_pool(channels, base), None)
    base_scores = {row["video_id"]: row["score"] for row in cold_trace["selected"]} if cold else {}
    scale = sum(WEIGHTS[name] for name, present in active.items() if present)
    weights = {name: (value / scale if active[name] else 0.0) for name, value in WEIGHTS.items()}
    scored = {vid: score_candidate(videos[vid], plan, set(queries["original"]), action_terms, weights,
                                   base_scores.get(vid, 0.5))
              for vid in pool}
    ranked = pool if cold else sorted(pool, key=lambda vid: (-scored[vid]["total"], vid))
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

    referenced_watch_ids = {watch["event_id"] for watch in context.get("visible_watches", [])}
    visible_watch_ids = [event["event_id"] for event in events if event["type"] == "watch"]
    decision = {
        "rule": "session_content", "version": VERSION, "index": index, "weights": weights,
        "source": {"request_id": source["id"] if source else None, "original": original,
                   "current_video_id": current_video, "source_entry_id": source["source_entry_id"] if source else None,
                   "rewrite": rewrite, "rewrite_evidence": context.get("evidence"),
                   "rewrite_watch_event_id": (context.get("watch") or {}).get("event_id"),
                   **({"search_specification_subject": query_plan.get("specification_subject"),
                       "specification_subject": specification_subject,
                       "specification_subject_watch_event_id": specification_subject_watch}
                      if asks_specification else {}),
                   "price_subject": price_subject, "price_subject_watch_event_id": price_subject_watch},
        "feedback": {
            "read_at": feedback["read_at"].isoformat(),
            "time_policy": TIME_POLICY,
            "visible_event_ids": [event["event_id"] for event in events],
            "visible_watch_event_ids": visible_watch_ids,
            "clock_ahead_event_ids": feedback["clock_ahead_event_ids"],
            "referenced_visible_watch_event_ids": [i for i in visible_watch_ids if i in referenced_watch_ids],
            "seen_video_ids": sorted(seen), "pending_video_ids": sorted(pending),
            "actions": actions, "ignored_entries": ignored,
        },
        "channels": channels, "channel_failures": failures, "retrieval": retrieval, "watch_recall": watch_recall,
        "cold_start": cold_trace,
        "candidate_limit": CANDIDATE_LIMIT, "natural_limit": NATURAL_LIMIT,
        "candidates": candidates, "natural_order": natural,
    }
    return [Candidate(vid) for vid in natural], decision
