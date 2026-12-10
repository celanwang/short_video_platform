from dataclasses import replace
import os
import re
import unicodedata

from psycopg import sql

from ..player.feedback_time import READ_TIME, TIME_POLICY, available_at
from .content import Segment
from .models import BAILIAN_MODEL_ID, ModelUnavailable, bailian_rewrite, model_request
from .price import _name_key, is_price_reference, price_subject_from_evidence
from .query import prepare
from .specifications import SPECIFICATION_QUESTIONS, specification_subject_from_evidence


_REFERENT = re.compile(
    r"刚才|刚刚|前面|上一个|视频里|那一段|这一段|"
    r"(?:那个|这个|这套|那套|这款|那款|它)(?=要|该|是|呢|要?怎么|怎样|如何|多少钱|[吗？?]|$)"
)
_NEW_TOPIC = re.compile(r"另外问|换个(?:问题|话题)|改问|现在想问")
_NAMED_QUESTION = re.compile(r"[\u3400-\u9fff]{2,}(?:怎么|怎样|如何|多少钱|价格|售价)")
_TIME_CODE = re.compile(r"\d{1,3}:\d{2}|[0-9]+\s*(?:ms|毫秒|秒)|第.{1,10}秒", re.I)
_WORD = re.compile(r"[\u3400-\u9fff]+|[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")


def overlap_for_watch(segments, watch):
    overlaps = []
    for segment in segments:
        start = max(segment.start_ms, watch["from_ms"])
        end = min(segment.end_ms, watch["to_ms"])
        if start < end:
            overlaps.append({
                "segment_id": segment.id, "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                "transcript": segment.transcript, "action": segment.action,
                "covered_from_ms": start, "covered_to_ms": end, "covered_ms": end - start,
            })
    return overlaps


def select_product_evidence(context, overlaps, identify_product):
    # Keep every positively covered annotation. Greater coverage chooses a
    # representative only after all annotations confirm the same product.
    overlaps.sort(key=lambda row: (row["start_ms"], row["end_ms"], row["segment_id"]))
    for row in overlaps:
        row["product_subject"] = identify_product(row["transcript"], row["action"])
    subjects = {_name_key(row["product_subject"]) for row in overlaps if row["product_subject"]}
    selected = max(overlaps, key=lambda row: (
        row["covered_ms"], row["covered_to_ms"], row["start_ms"], row["segment_id"],
    ))
    subject = selected["product_subject"] if len(subjects) == 1 and all(
        row["product_subject"] for row in overlaps
    ) else None
    reason = "consistent_subject" if subject else (
        "different_subjects" if len(subjects) > 1 else "unidentified_segment"
    )
    context["covered_segments"] = overlaps
    context["product_reference"] = {"subject": subject, "reason": reason}
    return selected if subject or len(overlaps) == 1 else None


def observation(conn, snapshot, position, item, *, identify_product=None):
    # One statement sees only events already committed when the read starts.
    captured = conn.execute(sql.SQL("""
        WITH visible AS NOT MATERIALIZED (
            SELECT e.id, e.type, e.from_ms, e.to_ms, e.occurred_at, e.received_at
            FROM player_events e
            WHERE e.request_id = %s AND e.position = %s AND ({available})
        )
        SELECT statement_timestamp() AS read_at, v.segments, ARRAY(
            SELECT jsonb_build_object('type', e.type, 'interval',
                jsonb_build_object('event_id', e.id, 'from_ms', e.from_ms, 'to_ms', e.to_ms))
            FROM (
                (SELECT * FROM visible WHERE type = 'watch'
                 ORDER BY occurred_at DESC, received_at DESC, id LIMIT 8)
                UNION ALL
                (SELECT * FROM visible WHERE type = 'seek'
                 ORDER BY occurred_at DESC, received_at DESC, id LIMIT 2)
            ) e
            ORDER BY e.occurred_at DESC, e.received_at DESC, e.id
        ) AS events
        FROM (VALUES (1)) AS capture(dummy)
        LEFT JOIN videos v ON v.id = %s AND v.is_visible AND v.content_version = %s
        """).format(available=available_at(READ_TIME)),
        (snapshot["id"], position, item["video_id"], item.get("content_version"))).fetchone()
    events = [(row["type"], row["interval"]) for row in captured["events"]]
    context = {
        "source_entry_id": item["entry_id"], "video_id": item["video_id"],
        "content_version": item.get("content_version"), "read_at": captured["read_at"].isoformat(),
        "time_policy": TIME_POLICY,
        "visible_watches": [row for kind, row in events if kind == "watch"],
    }
    latest_seek = next((row for kind, row in events if kind == "seek"), None)
    if latest_seek:
        context["latest_seek"] = latest_seek

    landing = None
    if events and events[0][0] == "seek":
        landing = latest_seek["to_ms"]
        events = events[1:]
    if not events or events[0][0] != "watch":
        return {**context, "status": "no_watched_evidence"}

    latest = events[0][1]
    watches = [latest]
    start = latest["from_ms"]
    # Checkpoints can split continuous viewing. A seek or a gap ends that viewing interval.
    for kind, row in events[1:]:
        if kind != "watch" or row["to_ms"] != start:
            break
        watches.append(row)
        start = row["from_ms"]
    span = {"from_ms": start, "to_ms": latest["to_ms"]}
    # A drag can stay inside the confirmed clip, but cannot extend its coverage.
    if landing is not None and not start <= landing < span["to_ms"]:
        return {**context, "status": "no_watched_evidence"}
    context["watch_span"] = {**span, "event_ids": [row["event_id"] for row in reversed(watches)]}
    context["watch"] = latest

    segments = [Segment.from_record(record) for record in captured["segments"] or []]
    overlaps = overlap_for_watch(segments, span)
    at_end = [
        row for row in overlaps if row["covered_to_ms"] == span["to_ms"]
        and (landing is None or row["start_ms"] <= landing < row["end_ms"])
    ]
    if not at_end:
        return {**context, "status": "no_watched_evidence"}
    if identify_product:
        selected = select_product_evidence(context, overlaps, identify_product)
        if selected is None:
            return {**context, "status": "ambiguous_product_reference"}
    else:
        selected = max(at_end, key=lambda row: row["covered_ms"])
    context["watch"] = next(
        row for row in watches if row["from_ms"] < selected["end_ms"] and row["to_ms"] > selected["start_ms"]
    )
    evidence = {key: selected[key] for key in ("segment_id", "start_ms", "end_ms", "transcript", "action")}
    return {**context, "status": "used", "title": item["title"], "evidence": evidence}


def grounded_rewrite(plan, context, proposal):
    if not isinstance(proposal, str) or len(proposal) > 200:
        return ""
    proposal = unicodedata.normalize("NFKC", proposal)
    draft = prepare(proposal)
    if _TIME_CODE.search(proposal) or (
        draft.max_duration_ms is not None and draft.max_duration_ms != plan.max_duration_ms
    ) or set(draft.facts) - set(plan.facts):
        return ""

    evidence = context["evidence"]
    sources = " ".join([plan.original, evidence["transcript"], evidence["action"]])
    normalized = unicodedata.normalize("NFKC", sources).casefold()
    source_words = set(_WORD.findall(normalized))
    fragments = []
    for word in _WORD.findall(draft.retrieval):
        if word.isascii():
            if word.casefold() in source_words:
                fragments.append(word)
            continue
        if word.casefold() in normalized:
            fragments.append(word)
            continue
        start = 0
        while start + 1 < len(word):
            for end in range(len(word), start + 1, -1):
                fragment = word[start:end]
                if fragment in normalized:
                    fragments.append(fragment)
                    start = end
                    break
            else:
                start += 1
    return " ".join(dict.fromkeys(fragments))


def extend_plan(conn, plan, source):
    mode = os.environ.get("SEARCH_CONTEXT", "source")
    if mode not in {"off", "source", "rewrite"}:
        raise ValueError("invalid SEARCH_CONTEXT mode")
    if mode == "off" or source is None:
        return plan

    snapshot, position, item = source
    clauses = re.split(r"[，,。；;]", plan.original)
    explicit_new_topic = len(clauses) > 1 and _NAMED_QUESTION.search(clauses[-1]) and not (
        _REFERENT.search(clauses[-1])
    )
    asks_price = "price" in plan.facts
    asks_specification = any(fact in SPECIFICATION_QUESTIONS for fact in plan.facts)
    price_query = plan.retrieval.removeprefix("的") if plan.max_duration_ms is not None else plan.retrieval
    references_price = asks_price and is_price_reference(price_query)
    if asks_price:
        follows_source = references_price
    elif asks_specification:
        follows_source = plan.specification_reference
    else:
        follows_source = bool(_REFERENT.search(plan.original)) and not explicit_new_topic
    if not follows_source or _NEW_TOPIC.search(plan.original):
        return replace(plan, context={"source_entry_id": item["entry_id"], "status": "standalone_query"})

    identify_product = None
    if references_price or plan.specification_reference:
        identify_product = specification_subject_from_evidence if asks_specification else price_subject_from_evidence
    context = observation(conn, snapshot, position, item, identify_product=identify_product)
    if context["status"] != "used":
        return replace(plan, context=context)

    if identify_product:
        subject = context["product_reference"]["subject"]
        if subject is None:
            return replace(plan, context=context)
        if references_price:
            plan = replace(plan, price_subject=subject, price_subject_source="watch")

    evidence = context["evidence"]
    verification = " ".join(filter(None, (plan.retrieval, evidence["transcript"], evidence["action"])))
    plan = replace(plan, retrieval=verification, verification=verification, context=context)
    if mode == "source":
        return plan

    url = os.environ.get("SEARCH_REWRITE_URL")
    api_key = os.environ.get("DASHSCOPE_API_KEY")
    if not (url or api_key):
        return replace(plan, rewrite={"status": "fallback", "reason": "rewrite_not_configured"})
    payload = {
        "query": plan.original, "title": context["title"][:400],
        "transcript": evidence["transcript"][:1000], "action": evidence["action"][:1000],
    }
    timeout = float(os.environ.get("SEARCH_REWRITE_TIMEOUT_SECONDS", "1.5" if url else "4"))
    identity = {"provider": "dashscope", "model": BAILIAN_MODEL_ID} if not url else {}
    try:
        if url:
            generated = model_request("/rewrite", payload, timeout=timeout, url=url)
        else:
            generated = bailian_rewrite(payload, api_key=api_key, timeout=timeout)
    except ModelUnavailable as exc:
        return replace(plan, rewrite={**identity, "status": "fallback", "reason": str(exc)})

    if not isinstance(generated, dict) or not isinstance(generated.get("version"), str):
        return replace(plan, rewrite={
            **identity, "status": "fallback", "reason": "invalid_rewrite_response",
        })
    identity["model"] = generated["version"][:200]
    if not url and "served_model" in generated:
        identity["served_model"] = generated["served_model"]
    grounded = grounded_rewrite(plan, context, generated.get("query"))
    if not grounded:
        return replace(plan, rewrite={**identity, "status": "fallback", "reason": "rewrite_not_grounded"})
    return replace(plan, retrieval=f"{verification} {grounded}", rewrite={
        **identity, "status": "used", "query": grounded,
    })
