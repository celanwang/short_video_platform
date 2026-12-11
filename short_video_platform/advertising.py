"""Local campaign recall and evidence verification, independent of organic ranking."""

from datetime import timedelta
from hashlib import sha256
import json
import re
import unicodedata

from psycopg.errors import QueryCanceled

from . import ad_ledger
from .ad_catalog import (
    DEFAULT_PRODUCT_ID, DEFAULT_PRODUCT_NAME, LANDING_PRICE_FRAGMENT, landing_path, names_by_product,
    product_name_key, quote_source, seed_catalog,
)
from .decisions import Candidate
from .media import cached_media_check, media_available
from .player.watch import merge
from .search.content import Segment
from .search.price import match_price, price_subject_from_evidence
from .search.query import prepare, supports_facts


VERSION = "local-campaigns-v6"
PRICE_FRESHNESS = {
    "version": "tarp-storage-v2", "window_minutes": 30,
    "min_distinct_videos": 10, "min_covered_ms": 10_000, "weight": 0.55,
}
TARP = re.compile(r"雨布|篷布|天幕")
STORAGE = re.compile(r"折叠|收纳|打包")
PRODUCT_ACTION = re.compile(r"^(?:展示|演示|介绍|打开|使用)\s*")
REFUSAL = re.compile(
    r"(?:不(?:要|想|接受|看)|别|拒绝)(?:给我)?(?:看|推荐|推送|投放|有)?(?:任何|商业)?(?:广告|带货|推广)|无广告"
)
PROCEDURES = (
    re.compile(r"固定|绑紧|拉紧|挂(?:上|到|在)|系(?:上|紧)"),
    re.compile(r"收纳|装进|打包"),
    re.compile(r"搭(?:建|起|帐|外帐)|撑(?:起|开|外帐)"),
    re.compile(r"敲(?:入|进)|打(?:入|进)"),
)
ACTION_OBJECTS = {"营绳": ("营绳", "拉绳", "风绳"), "地钉": ("地钉", "营钉"),
                  "外帐": ("外帐",), "内帐": ("内帐",),
                  "装备包": ("装备包",), "收纳箱": ("收纳箱",)}


def seed_campaign(conn):
    seed_catalog(conn)
    conn.execute("""
        INSERT INTO ad_campaigns (
            campaign_id, creative_id, video_id, product_name, creative_text, product_aliases, keywords,
            landing_url, price_cents, price_source, scenes, bid_cents, budget_cents,
            frequency_cap, frequency_window_seconds, product_id, advertiser_id
        ) VALUES (
            'camp-kit-cpc', 'camp-kit', 'B', %s, '外帐、地钉与风绳的组合收纳包', ARRAY['营地装备包', '装备包'],
            ARRAY['营绳', '拉绳', '地钉', '收纳', '外帐'],
            '/sponsor', 19900, %s, ARRAY['search', 'feed'], 100, 300, 2, 1800, %s, 'mountain-trail'
        ) ON CONFLICT (campaign_id) DO NOTHING
        """, (DEFAULT_PRODUCT_NAME, landing_path(DEFAULT_PRODUCT_ID) + LANDING_PRICE_FRAGMENT, DEFAULT_PRODUCT_ID))
    conn.execute("""
        UPDATE ad_campaigns
        SET product_id = coalesce(product_id, %s), advertiser_id = coalesce(advertiser_id, 'mountain-trail')
        WHERE campaign_id = 'camp-kit-cpc' AND creative_id = 'camp-kit'
              AND product_name = %s AND (product_id IS NULL OR advertiser_id IS NULL)
        """, (DEFAULT_PRODUCT_ID, DEFAULT_PRODUCT_NAME))


def distinct_watches(query_plan, feedback):
    context = (query_plan or {}).get("context") or {}
    actions = list((feedback or {}).get("actions", []))
    if context.get("status") == "used":
        evidence, watch = context["evidence"], context["watch"]
        actions.append({
            **{key: context[key] for key in ("video_id", "content_version")},
            **{key: evidence[key] for key in ("segment_id", "start_ms", "end_ms")},
            "entry_id": context["source_entry_id"],
            "text": f"{evidence['transcript']} {evidence['action']}".strip(),
            "event_ids": [watch["event_id"]],
            "covered_intervals": [[max(evidence["start_ms"], watch["from_ms"]),
                                   min(evidence["end_ms"], watch["to_ms"])]],
            "rewatched_intervals": [],
        })

    segments = {}
    for action in actions:
        key = (action["video_id"], action["content_version"], action["segment_id"])
        saved = segments.setdefault(key, {
            **action, "event_ids": [], "covered_intervals": [], "rewatched_intervals": [],
        })
        saved["event_ids"] = list(dict.fromkeys([*saved["event_ids"], *action["event_ids"]]))
        for field, total in (("covered_intervals", "covered_ms"), ("rewatched_intervals", "rewatch_ms")):
            saved[field] = merge([tuple(pair) for pair in [*saved[field], *action[field]]])
            saved[total] = sum(end - start for start, end in saved[field])
    return list(segments.values())


def words_in(words, text):
    return sorted({word for word in words if word.casefold() in text.casefold()})


def action_objects(text):
    return {name for name, synonyms in ACTION_OBJECTS.items() if words_in(synonyms, text)}


def verify_offer(campaign, product, video):
    if not product or (
        product_name_key(campaign["product_name"]) != product_name_key(product["name"])
        or campaign["landing_url"] != landing_path(product["product_id"])
    ):
        return None, "unverified_product"
    source = quote_source(product, video, campaign["price_source"])
    if not source or not source["text"]:
        return None, "unverified_price"
    matched = match_price(product["name"], source["text"])
    if not matched or matched["amount_cents"] != campaign["price_cents"]:
        return None, "unverified_price"
    return {
        **source, "source": campaign["price_source"], "product_id": product["product_id"],
        "product_name": product["name"], "amount_cents": matched["amount_cents"], "match": matched,
    }, None


def price_intent_for(plan, query_plan):
    if "price" not in plan.facts:
        return None
    if plan.price_subject:
        return {"subject": plan.price_subject, "source": "query"}

    snapshot = query_plan or {}
    context = snapshot.get("context") or {}
    watch = context.get("watch") or {}
    evidence = context.get("evidence") or {}
    intent = {"subject": None, "source": None}
    if context.get("status") == "used" and watch.get("event_id") and evidence.get("segment_id"):
        # The shared search resolver has already examined the confirmed clip. On a feed
        # return this is the frozen source search, even if more events have since arrived.
        subject = snapshot.get("price_subject") if snapshot.get("price_subject_source") == "watch" else None
        intent.update(subject=subject, source="watch" if subject else None,
                      source_entry_id=context["source_entry_id"], watch_event_id=watch["event_id"],
                      segment_id=evidence["segment_id"])
    return intent


def price_watch_history(conn, source_id, feedback):
    """Re-cut already confirmed actions to the current price question and decision time."""
    rows = conn.execute("""
        SELECT searched.created_at, watched.id, watched.from_ms, watched.to_ms, watched.video_id,
               watched.received_at, watched.occurred_at, video.content_version
        FROM result_lists searched
        LEFT JOIN LATERAL (
            SELECT e.*, delivered.items -> (e.position - 1) AS item,
                   delivered.items -> (e.position - 1) ->> 'video_id' AS video_id
            FROM player_events e JOIN result_lists delivered ON delivered.id = e.request_id
            WHERE e.id = ANY(%(visible)s) AND e.type = 'watch'
              AND delivered.session_id = searched.session_id
              AND (delivered.id = searched.id OR delivered.source_request_id = searched.id)
              AND e.occurred_at >= %(cutoff)s::timestamptz - %(window)s
              AND e.occurred_at > searched.created_at AND e.occurred_at <= %(cutoff)s
              AND e.received_at > searched.created_at AND e.received_at <= %(cutoff)s
        ) watched ON true
        LEFT JOIN videos video ON video.id = watched.video_id
            AND watched.item->'content_version' = to_jsonb(video.content_version)
        WHERE searched.id = %(source)s AND searched.scene = 'search'
        ORDER BY watched.id
        """, {
        "source": source_id, "cutoff": feedback["read_at"], "visible": feedback["visible_watch_event_ids"],
        "window": timedelta(minutes=PRICE_FRESHNESS["window_minutes"]),
    }).fetchall()
    receipts = {row["id"]: row for row in rows if row["content_version"] is not None}
    videos = {}
    for action in feedback["actions"]:
        covered = {}
        for event_id in sorted(set(action["event_ids"]) & receipts.keys()):
            receipt = receipts[event_id]
            if (receipt["video_id"], receipt["content_version"]) != (action["video_id"], action["content_version"]):
                continue
            start = max(action["start_ms"], receipt["from_ms"])
            stop = min(action["end_ms"], receipt["to_ms"])
            if start < stop:
                covered[event_id] = (start, stop)
        if not covered:
            continue
        watch = videos.setdefault(action["video_id"], {
            "video_id": action["video_id"], "content_version": action["content_version"],
            "clips": [],
        })
        watch["clips"].append({
            "segment_id": action["segment_id"], "text": action["text"],
            "start_ms": action["start_ms"], "end_ms": action["end_ms"],
            "intervals": merge(covered.values()), "event_ids": list(covered),
        })
    return {
        "policy": PRICE_FRESHNESS, "source_request_id": source_id,
        "source_created_at": rows[0]["created_at"].isoformat() if rows else None,
        "read_at": feedback["read_at"], "videos": list(videos.values()),
        "events": [{"id": eid, "video_id": row["video_id"], "content_version": row["content_version"],
                    "from_ms": row["from_ms"], "to_ms": row["to_ms"], "received_at": row["received_at"].isoformat(),
                    "occurred_at": row["occurred_at"].isoformat()} for eid, row in receipts.items()],
    }


def price_freshness_for(history, product, names):
    related, tarp_storage = [], []
    for video in history["videos"]:
        # Only an identified product in an overlapped segment renews price intent.
        product_clips = []
        for clip in video["clips"]:
            text = clip["text"]
            subject = price_subject_from_evidence(text) or PRODUCT_ACTION.sub("", text).strip()
            if product_name_key(subject) in names:
                product_clips.append({**clip, "matched_subject": subject})
        if product_clips:
            intervals = merge([pair for clip in product_clips for pair in clip["intervals"]])
            related.append({
                "video_id": video["video_id"], "content_version": video["content_version"],
                "covered_ms": sum(end - start for start, end in intervals), "intervals": intervals,
                "clips": product_clips,
            })
        intervals = merge([pair for clip in video["clips"] if TARP.search(clip["text"]) and STORAGE.search(clip["text"])
                           for pair in clip["intervals"]])
        coverage = sum(end - start for start, end in intervals)
        if coverage >= PRICE_FRESHNESS["min_covered_ms"]:
            tarp_storage.append({"video_id": video["video_id"], "covered_ms": coverage})

    # Start with the independently annotated topic from the paired replay. A clip
    # without a recognized action is not evidence of a change in topic.
    tarp_product = any(TARP.search(text) for text in [product["name"], product["landing_copy"], *product["aliases"]])
    if related or tarp_product:
        reason = "same_product_watch" if related else "related_product_topic"
    elif len(tarp_storage) >= PRICE_FRESHNESS["min_distinct_videos"]:
        reason = "sustained_tarp_storage"
    else:
        reason = "insufficient_evidence"
    return {
        "reason": reason, "related_video_ids": [watch["video_id"] for watch in related],
        "related_watches": related, "tarp_storage": tarp_storage,
        "weight": PRICE_FRESHNESS["weight"] if reason == "sustained_tarp_storage" else 1.0,
    }


def evidence_for(plan, query_plan, names, video, price_intent):
    if price_intent is not None:
        subject = price_intent["subject"]
        if not subject:
            return None, "price_subject_unresolved"
        if product_name_key(subject) not in names:
            return None, "unverified_product"
        if set(plan.facts) != {"price"}:
            return None, "unverified_price"
        return {"method": "product_price", "matched_subject": subject, "start_ms": 0}, None

    context = (query_plan or {}).get("context") or {}
    watched = context.get("evidence") if context.get("status") == "used" else None
    watched_text = f"{watched['transcript']} {watched['action']}" if watched else ""
    title = video["title"]

    if plan.scope == "action":
        procedures = [pattern for pattern in PROCEDURES if pattern.search(plan.original)]
        objects = action_objects(plan.original) or action_objects(watched_text)
        for segment in map(Segment.from_record, video["segments"]):
            if procedures and all(pattern.search(segment.action) for pattern in procedures) and (
                objects and objects <= action_objects(segment.action)
            ) and supports_facts(plan, f"{segment.transcript} {segment.action}"):
                return {"method": "documented_action", "segment_id": segment.id,
                        "start_ms": segment.start_ms, "end_ms": segment.end_ms,
                        "transcript": segment.transcript, "action": segment.action,
                        "subjects": sorted(objects)}, None
        return None, "unverified_action"

    if plan.scope == "whole" or plan.facts:
        return None, "unsupported_intent"
    topics = {product_name_key(part) for part in re.split(r"[，。；,;！？!?]", plan.original)}
    if topics & names:
        return {"method": "product_title", "title": title, "start_ms": 0}, None
    return None, "unverified_topic"


def recall_campaigns(conn, session, scene, source, query_plan, feedback, media_check=None):
    if media_check is None:
        media_check = cached_media_check()
    original = (query_plan or {}).get("original") or ""
    plan = prepare(unicodedata.normalize("NFKC", original))
    context = (query_plan or {}).get("context") or {}
    rewrite = (query_plan or {}).get("rewrite") or {}
    watched = distinct_watches(query_plan, feedback)
    price_intent = price_intent_for(plan, query_plan)
    inputs = {"version": VERSION, "source": source, "query_plan": query_plan,
              "watched_actions": watched, "candidates": []}
    if price_intent is not None:
        inputs["price_intent"] = price_intent
    history = None
    try:
        with conn.transaction():
            timeout = conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"]
            conn.execute("SET LOCAL statement_timeout = '400ms'")
            products = {row["product_id"]: row for row in conn.execute("SELECT * FROM ad_products")}
            rows = conn.execute("""
                SELECT c.*, to_jsonb(v) AS material, statement_timestamp() AS checked_at,
                       m.video_id IS NOT NULL AS material_bound, origin.video_id IS NOT NULL AS watched_video_bound
                FROM ad_campaigns c JOIN videos v ON v.id = c.video_id
                LEFT JOIN ad_product_media m ON (m.product_id, m.video_id) = (c.product_id, c.video_id)
                LEFT JOIN ad_product_media origin ON (origin.product_id, origin.video_id) = (c.product_id, %s)
                ORDER BY c.campaign_id
                """, (context.get("video_id"),)).fetchall()
            if rows:
                accounts = ad_ledger.campaign_usage(conn, session, rows[0]["checked_at"])
            if (rows and scene == "feed" and price_intent and price_intent["subject"]
                    and (source or {}).get("request_id") and feedback):
                history = price_watch_history(conn, source["request_id"], feedback)
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (timeout,))
    except QueryCanceled:
        return {}, [], {**inputs, "degradation": "recall_timeout"}

    names = names_by_product(products)
    if history is not None:
        inputs["price_watch_history"] = history
    watched_text = " ".join(action["text"] for action in watched)
    refused = REFUSAL.search(plan.original)
    seen = set((feedback or {}).get("seen_video_ids", []))
    queued = set((feedback or {}).get("pending_video_ids", []))
    videos, eligible = {}, []
    for campaign in rows:
        video = campaign.pop("material")
        checked_at = campaign.pop("checked_at")
        material_bound = campaign.pop("material_bound")
        watched_video_bound = campaign.pop("watched_video_bound")
        video_id = campaign["video_id"]
        videos[video_id] = video
        campaign_id, product_id = campaign["campaign_id"], campaign["product_id"]
        account = accounts.get(campaign_id)
        product = products.get(product_id) if material_bound else None
        targets = [campaign["product_name"], *campaign["product_aliases"], *campaign["keywords"]]
        channels = {
            "original": words_in(targets, plan.original),
            "rewrite": words_in(targets, rewrite.get("query", "")) if rewrite.get("status") == "used" else [],
            "watch": words_in(targets, watched_text) if scene == "feed" else [],
        }
        evidence, unverified = evidence_for(plan, query_plan, names[product_id], video, price_intent)
        if evidence and evidence["method"] == "product_price" and not channels["original"] and product:
            channels["product_reference"] = [product["name"]]
        recalled = any(channels.values())
        reason = next((reason for reason in (
            "ad_refused" if refused else None,
            "campaign_removed" if account is None else None,
            campaign_condition(campaign, scene, checked_at), media_condition(video, media_check),
            "duration_limit" if plan.max_duration_ms is not None and video["duration_ms"] > plan.max_duration_ms else None,
            "current_video" if video_id == (source or {}).get("current_video_id") else None,
            "already_exposed" if video_id in seen else None,
            "already_queued" if video_id in queued else None,
            unverified if price_intent is not None or recalled else None,
            "not_recalled" if not recalled else None,
        ) if reason is not None), None)
        if reason is None:
            offer, reason = verify_offer(campaign, product, video)
            if offer:
                evidence["verified_offer"] = offer
                if evidence["method"] == "product_price":
                    evidence.update(product_name=offer["product_name"], price_cents=offer["amount_cents"],
                                    source=offer["source"], start_ms=offer["start_ms"])
                    if offer["source_kind"] == "video_segment":
                        evidence.update(segment_id=offer["segment_id"], end_ms=offer["end_ms"])
                reason = account_condition(campaign, account, may_reclaim=True)
        frozen = campaign_snapshot(campaign)
        snapshot = {
            "campaign": frozen, "channels": channels, "content_version": video["content_version"],
            "checked_at": checked_at.isoformat(), "evidence": evidence, "filter": reason,
        }
        if account is not None:
            snapshot["account"] = account_snapshot(campaign, account)
        if price_intent and "watch_event_id" in price_intent:
            snapshot["watched_video_bound"] = watched_video_bound
        if reason is None and history is not None and evidence["method"] == "product_price":
            snapshot["price_freshness"] = price_freshness_for(history, product, names[product_id])
        inputs["candidates"].append(snapshot)
        if reason is None:
            eligible.append(Candidate(video_id, evidence["start_ms"], evidence, frozen))
    return videos, eligible, inputs


def campaign_snapshot(campaign):
    frozen = {key: value.isoformat() if key in {"starts_at", "ends_at"} and value else value
              for key, value in campaign.items()}
    return {**frozen, "version": sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()}


def campaign_condition(campaign, scene, at):
    if not campaign["enabled"]:
        return "paused"
    if (campaign["starts_at"] and at < campaign["starts_at"]) or (
        campaign["ends_at"] and at >= campaign["ends_at"]
    ):
        return "outside_schedule"
    if scene not in campaign["scenes"]:
        return "wrong_scene"
    return None


def media_condition(video, media_check):
    if not video["is_visible"]:
        return "hidden"
    if not media_check(video["media_key"]):
        return "media_unavailable"
    return None


def account_snapshot(campaign, account):
    return {**account, "available_cents": ad_ledger.budget_available(campaign, account)}


def account_condition(campaign, account, *, may_reclaim=False):
    available = ad_ledger.budget_available(campaign, account)
    pending = account["pending_count"]
    if may_reclaim:
        # Recall is speculative. Allocation evaluates due holds under the receipt fence.
        available += account["expired_reserved_cents"]
        pending -= account["expired_pending_count"]
    if campaign["bid_cents"] > available:
        return "insufficient_budget"
    if account["exposure_count"] + pending >= campaign["frequency_cap"]:
        return "frequency_cap"
    return None


def authorize_reservation(conn, session, scene, candidate, video):
    campaign_id = candidate.campaign["campaign_id"]
    campaign = conn.execute("""
        SELECT * FROM ad_campaigns WHERE campaign_id = %s FOR UPDATE
        """, (campaign_id,)).fetchone()
    if not campaign:
        raise ad_ledger.ReservationRejected("campaign_removed")
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    reason = campaign_condition(campaign, scene, now)
    if reason is not None:
        raise ad_ledger.ReservationRejected(reason)
    if campaign_snapshot(campaign)["version"] != candidate.campaign["version"]:
        raise ad_ledger.ReservationRejected("campaign_changed")

    current = conn.execute("SELECT * FROM videos WHERE id = %s FOR SHARE",
                           (candidate.video_id,)).fetchone()
    if current["content_version"] != video["content_version"]:
        raise ad_ledger.ReservationRejected("material_changed")
    # Re-read the file under the reservation gate even if recall cached it.
    reason = media_condition(current, media_available)
    if reason is not None:
        raise ad_ledger.ReservationRejected(reason)

    product = conn.execute("""
        SELECT p.* FROM ad_products p JOIN ad_product_media m USING (product_id)
        WHERE m.product_id = %s AND m.video_id = %s FOR SHARE OF p, m
        """, (campaign["product_id"], candidate.video_id)).fetchone()
    offer, error = verify_offer(campaign, product, current)
    if error or offer != candidate.search_evidence["verified_offer"]:
        raise ad_ledger.ReservationRejected("offer_changed")

    ad_ledger.release_expired(conn, campaign_id)
    account = ad_ledger.campaign_usage(conn, session, now, campaign_id)[campaign_id]
    reason = account_condition(campaign, account)
    if reason is not None:
        raise ad_ledger.ReservationRejected(reason)
    return {"campaign_id": campaign_id, "amount_cents": campaign["bid_cents"],
            "reserved_at": now, "expires_at": now + ad_ledger.RESERVATION_WINDOW,
            "account_before": account_snapshot(campaign, account)}
