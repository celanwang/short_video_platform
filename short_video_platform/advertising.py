"""Local campaign recall and evidence verification, independent of organic ranking."""

from hashlib import sha256
import json
import re
import unicodedata

from psycopg.errors import QueryCanceled

from . import ad_ledger
from .catalog import media_dir
from .decisions import Candidate
from .player.watch import merge
from .search.content import Segment
from .search.query import prepare, supports_facts


VERSION = "local-campaigns-v1"
SPONSOR_NAME = "山径营地装备包"
SPONSOR_PRICE_CENTS = 19900
SPONSOR_PRICE_SOURCE = "/sponsor#sample-price"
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
PRICE_PREFIX = re.compile(r"^(?:(?:请问|我想知道|帮我查一下|这个|这套|这款|该款|同款|的)\s*)*")
PRICE_SUBJECT = re.compile(r"(?:多少钱|什么价|卖多少|价格|售价|价钱)")


def seed_campaign(conn):
    conn.execute("""
        INSERT INTO ad_campaigns (
            campaign_id, creative_id, video_id, product_name, creative_text, product_aliases, keywords,
            landing_url, price_cents, price_source, scenes, bid_cents, budget_cents,
            frequency_cap, frequency_window_seconds
        ) VALUES (
            'camp-kit-cpc', 'camp-kit', 'B', %s, '外帐、地钉与风绳的组合收纳包', ARRAY['营地装备包', '装备包'],
            ARRAY['营绳', '拉绳', '地钉', '收纳', '外帐'],
            '/sponsor', %s, %s, ARRAY['search', 'feed'], 100, 300, 2, 1800
        ) ON CONFLICT (campaign_id) DO NOTHING
        """, (SPONSOR_NAME, SPONSOR_PRICE_CENTS, SPONSOR_PRICE_SOURCE))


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


def evidence_for(plan, query_plan, campaign, video):
    names = [campaign["product_name"], *campaign["product_aliases"]]
    context = (query_plan or {}).get("context") or {}
    watched = context.get("evidence") if context.get("status") == "used" else None
    watched_text = f"{watched['transcript']} {watched['action']}" if watched else ""
    title = video["title"]
    segments = list(map(Segment.from_record, video["segments"]))
    if "price" in plan.facts:
        clauses = re.split(r"[，。；,;！？!?]", plan.original)
        clause = next(part for part in reversed(clauses) if PRICE_SUBJECT.search(part))
        subject = PRICE_PREFIX.sub("", PRICE_SUBJECT.split(clause.strip(), maxsplit=1)[0]).strip().removesuffix("的")
        anchored = subject in names or (
            subject in {"", "它", "那套", "那款", "刚才那个"}
            and bool(words_in(names, watched_text + " " + context.get("title", "")))
        )
        if not anchored:
            return None, "unverified_product"
        # The campaign quotes its own named product and links the local displayed price.
        # Also require the product shown by this material to match the creative.
        material = " ".join([title, *(segment.transcript for segment in segments)])
        quote = (campaign["product_name"], campaign["price_cents"], campaign["price_source"])
        if quote != (SPONSOR_NAME, SPONSOR_PRICE_CENTS, SPONSOR_PRICE_SOURCE) or (
            campaign["product_name"] not in material or set(plan.facts) != {"price"}
        ):
            return None, "unverified_price"
        return {"method": "product_price", "product_name": campaign["product_name"],
                "matched_subject": subject, "price_cents": campaign["price_cents"],
                "source": campaign["price_source"], "start_ms": 0}, None

    if plan.scope == "action":
        procedures = [pattern for pattern in PROCEDURES if pattern.search(plan.original)]
        objects = action_objects(plan.original) or action_objects(watched_text)
        for segment in segments:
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
    if any(name in plan.original and name in title for name in names):
        return {"method": "product_title", "title": title, "start_ms": 0}, None
    return None, "unverified_topic"


def recall_campaigns(conn, session, scene, source, query_plan, feedback):
    original = (query_plan or {}).get("original") or ""
    plan = prepare(unicodedata.normalize("NFKC", original))
    rewrite = (query_plan or {}).get("rewrite") or {}
    watched = distinct_watches(query_plan, feedback)
    inputs = {"version": VERSION, "source": source, "query_plan": query_plan,
              "watched_actions": watched, "candidates": []}
    try:
        with conn.transaction():
            timeout = conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"]
            conn.execute("SET LOCAL statement_timeout = '400ms'")
            checked_at = conn.execute("SELECT statement_timestamp() AS now").fetchone()["now"]
            campaigns = conn.execute("SELECT * FROM ad_campaigns ORDER BY campaign_id").fetchall()
            videos = {video["id"]: video for video in conn.execute("""
                SELECT * FROM videos WHERE id = ANY(%s::text[])
                """, ([campaign["video_id"] for campaign in campaigns],))}
            accounts = {campaign["campaign_id"]: ad_ledger.usage(conn, campaign, session, checked_at)
                        for campaign in campaigns}
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (timeout,))
    except QueryCanceled:
        return {}, [], {**inputs, "degradation": "recall_timeout"}

    eligible = []
    for campaign in campaigns:
        video_id = campaign["video_id"]
        video = videos[video_id]
        account = accounts[campaign["campaign_id"]]
        targets = [campaign["product_name"], *campaign["product_aliases"], *campaign["keywords"]]
        channels = {
            "original": words_in(targets, plan.original),
            "rewrite": words_in(targets, rewrite.get("query", "")) if rewrite.get("status") == "used" else [],
            "watch": words_in(targets, " ".join(action["text"] for action in watched)) if scene == "feed" else [],
        }
        evidence, unverified = evidence_for(plan, query_plan, campaign, video)
        if evidence and evidence["method"] == "product_price" and evidence["matched_subject"] not in targets:
            channels["product_reference"] = [evidence["product_name"]]
        reason = next((reason for reason in (
            "ad_refused" if REFUSAL.search(plan.original) else None,
            campaign_condition(campaign, scene, checked_at), media_condition(video),
            "duration_limit" if plan.max_duration_ms is not None and video["duration_ms"] > plan.max_duration_ms else None,
            "current_video" if video_id == (source or {}).get("current_video_id") else None,
            "already_exposed" if video_id in (feedback or {}).get("seen_video_ids", []) else None,
            "not_recalled" if not any(channels.values()) else None,
            unverified,
            account_condition(campaign, account),
        ) if reason is not None), None)
        frozen = campaign_snapshot(campaign)
        inputs["candidates"].append({
            "campaign": frozen, "channels": channels, "content_version": video["content_version"],
            "checked_at": checked_at.isoformat(), "account": account_snapshot(campaign, account),
            "evidence": evidence, "filter": reason,
        })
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


def media_condition(video):
    if not video["is_visible"]:
        return "hidden"
    root = media_dir()
    path = (root / video["media_key"]).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return "media_unavailable"
    return None


def account_snapshot(campaign, account):
    return {**account, "available_cents": ad_ledger.budget_available(campaign, account)}


def account_condition(campaign, account):
    if campaign["bid_cents"] > ad_ledger.budget_available(campaign, account):
        return "insufficient_budget"
    if account["exposure_count"] + account["pending_count"] >= campaign["frequency_cap"]:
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
    reason = media_condition(current)
    if reason is not None:
        raise ad_ledger.ReservationRejected(reason)

    ad_ledger.release_expired(conn, campaign_id)
    account = ad_ledger.usage(conn, campaign, session, now)
    reason = account_condition(campaign, account)
    if reason is not None:
        raise ad_ledger.ReservationRejected(reason)
    return {"campaign_id": campaign_id, "amount_cents": campaign["bid_cents"],
            "reserved_at": now, "expires_at": now + ad_ledger.RESERVATION_WINDOW,
            "account_before": account_snapshot(campaign, account)}
