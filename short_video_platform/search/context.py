from dataclasses import replace
import os
import re
import unicodedata

from .content import Segment
from .models import BAILIAN_MODEL_ID, ModelUnavailable, bailian_rewrite, model_request
from .price import is_price_reference, price_subject_from_evidence
from .query import prepare


_REFERENT = re.compile(
    r"刚才|刚刚|前面|上一个|视频里|那一段|这一段|"
    r"(?:那个|这个|这套|那套|这款|那款|它)(?=要|该|是|呢|要?怎么|怎样|如何|多少钱|[吗？?]|$)"
)
_NEW_TOPIC = re.compile(r"另外问|换个(?:问题|话题)|改问|现在想问")
_NAMED_QUESTION = re.compile(r"[\u3400-\u9fff]{2,}(?:怎么|怎样|如何|多少钱|价格|售价)")
_TIME_CODE = re.compile(r"\d{1,3}:\d{2}|[0-9]+\s*(?:ms|毫秒|秒)|第.{1,10}秒", re.I)
_WORD = re.compile(r"[\u3400-\u9fff]+|[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")


def observation(conn, snapshot, position, item):
    # One statement sees only events already committed when the read starts.
    captured = conn.execute("""
        SELECT statement_timestamp() AS read_at, v.segments, ARRAY(
            SELECT jsonb_build_object('event_id', e.id, 'from_ms', e.from_ms, 'to_ms', e.to_ms)
            FROM player_events e
            WHERE e.request_id = %s AND e.position = %s AND e.type = 'watch'
                AND e.received_at <= statement_timestamp()
                -- The browser clock may lead PostgreSQL by a fraction of a second.
                AND (e.occurred_at <= statement_timestamp()
                     OR e.occurred_at <= e.received_at + interval '250 milliseconds')
            ORDER BY e.occurred_at DESC, e.received_at DESC, e.id
            LIMIT 8
        ) AS watches
        FROM (VALUES (1)) AS capture(dummy)
        LEFT JOIN videos v ON v.id = %s AND v.is_visible AND v.content_version = %s
        """, (snapshot["id"], position, item["video_id"], item.get("content_version"))).fetchone()
    context = {
        "source_entry_id": item["entry_id"], "video_id": item["video_id"],
        "content_version": item.get("content_version"), "read_at": captured["read_at"].isoformat(),
        "visible_watches": captured["watches"],
    }
    segments = [Segment.from_record(record) for record in captured["segments"] or []]
    for watch in captured["watches"]:
        overlaps = [
            (min(segment.end_ms, watch["to_ms"]) - max(segment.start_ms, watch["from_ms"]), segment)
            for segment in segments
        ]
        overlap, segment = max(overlaps, default=(0, None), key=lambda pair: pair[0])
        if overlap > 0:
            return {
                **context, "status": "used", "watch": watch, "title": item["title"],
                "evidence": {
                    "segment_id": segment.id, "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                    "transcript": segment.transcript, "action": segment.action,
                },
            }
    return {**context, "status": "no_watched_evidence"}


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
    price_query = plan.retrieval.removeprefix("的") if plan.max_duration_ms is not None else plan.retrieval
    references_price = asks_price and is_price_reference(price_query)
    follows_source = references_price if asks_price else bool(_REFERENT.search(plan.original))
    if not follows_source or _NEW_TOPIC.search(plan.original) or (explicit_new_topic and not asks_price):
        return replace(plan, context={"source_entry_id": item["entry_id"], "status": "standalone_query"})

    context = observation(conn, snapshot, position, item)
    if context["status"] != "used":
        return replace(plan, context=context)

    evidence = context["evidence"]
    if references_price:
        subject = price_subject_from_evidence(evidence["transcript"], evidence["action"])
        if subject is None:
            return replace(plan, context=context)
        plan = replace(plan, price_subject=subject, price_subject_source="watch")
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
