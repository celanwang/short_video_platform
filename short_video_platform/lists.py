import logging
import re
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Request, Response
from psycopg import IntegrityError
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .ad_ledger import ReservationRejected, store_reservation
from .advertising import authorize_reservation, recall_campaigns
from .db import connect
from .decisions import advertisement
from .identity import session_id
from .media import cached_media_check
from .mixing import compare_pages, mixing_inputs, selected_candidates
from .recommendation import recommend
from .search.context import extend_plan
from .search.query import QueryPlan, prepare
from .search.service import search_catalog
from .search.vespa_client import IndexUnavailable
from .settings import EXPOSURE_POLICY


router = APIRouter()
logger = logging.getLogger(__name__)
ENTRY_ID = re.compile(r"([a-f0-9]{32}):([1-9][0-9]{0,8})")
IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")
]


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchRequest(RequestBody):
    query: str = Field(min_length=1, max_length=200)
    source_entry_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("query")
    @classmethod
    def valid_query(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("query must contain searchable text")
        return value


class FeedRequest(RequestBody):
    source_request_id: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{32}$",
    )
    previous_feed_request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    @model_validator(mode="after")
    def one_source(self):
        if self.source_request_id and self.previous_feed_request_id:
            raise ValueError("Use either source_request_id or previous_feed_request_id")
        return self


class Ad(BaseModel):
    creative_id: str
    campaign_id: str | None = None
    label: str
    landing_url: str
    token: str


class Item(BaseModel):
    entry_id: str
    video_id: str
    title: str
    play_url: str
    start_ms: int
    ad: Ad | None = None


class ResultList(BaseModel):
    request_id: str
    items: list[Item]


def list_for_session(conn, session, request_id):
    row = conn.execute(
        "SELECT * FROM result_lists WHERE session_id = %s AND id = %s",
        (session, request_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Unknown list or entry for this session")
    return row


def find_entry(conn, session, entry_id, lists=None):
    match = ENTRY_ID.fullmatch(entry_id)
    if match is None:
        raise HTTPException(422, "Invalid entry_id")
    request_id, position_text = match.groups()
    position = int(position_text)
    if lists is not None and request_id in lists:
        result = lists[request_id]
    else:
        result = list_for_session(conn, session, request_id)
        if lists is not None:
            lists[request_id] = result
    if position > len(result["items"]):
        raise HTTPException(404, "Unknown list or entry for this session")
    return result, position, result["items"][position - 1]


def make_item(session, request_id, position, video, candidate):
    entry_id = f"{request_id}:{position}"
    item = {
        "entry_id": entry_id,
        "video_id": video["id"],
        "title": video["title"],
        "play_url": f"/media/{video['media_key']}",
        "start_ms": candidate.start_ms,
        "duration_ms": video["duration_ms"],
        "content_version": video["content_version"],
    }
    if candidate.campaign is not None:
        item["ad"] = advertisement(session, entry_id, candidate)
    if candidate.search_evidence is not None:
        item["evidence"] = candidate.search_evidence
    return item


def feed_origin(conn, session, search):
    """Follow search-to-search links back to the feed item the UI restores."""
    origin = None
    while search["source_entry_id"]:
        search, position, item = find_entry(conn, session, search["source_entry_id"])
        origin = item["video_id"]
        if search["scene"] == "feed":
            return origin, queued_through(search, position)
    return origin, []


def queued_through(page, position):
    prior = page["decision"].get("pagination", {}).get("prior_video_ids", [])
    return list(dict.fromkeys([*prior, *(item["video_id"] for item in page["items"][:position])]))


def decide_search(conn, session, key, request_id, query, source_entry, media_check):
    failed = conn.execute("""
        SELECT query, source_entry_id, decision -> 'query_plan' AS query_plan
        FROM search_failures
        WHERE session_id = %s AND idempotency_key = %s
        ORDER BY created_at DESC, id DESC LIMIT 1
        """, (session, key)).fetchone()
    if failed:
        if (query, source_entry) != (failed["query"], failed["source_entry_id"]):
            raise HTTPException(409, "Idempotency-Key already used with different content")
        plan = QueryPlan.from_snapshot(failed["query_plan"])
    else:
        source = find_entry(conn, session, source_entry) if source_entry else None
        plan = extend_plan(conn, prepare(query), source)
    query_plan = plan.snapshot()
    try:
        videos, choices, decision = search_catalog(conn, plan, media_check)
    except IndexUnavailable as exc:
        conn.execute("""
            INSERT INTO search_failures (id, session_id, idempotency_key, query, source_entry_id, decision)
            VALUES (%s, %s, %s, %s, %s, %s)
            """, (request_id, session, key, query, source_entry, Jsonb({
                "status": "index_unavailable", "query_plan": query_plan, "reason": str(exc),
            })))
        conn.commit()
        raise HTTPException(
            503, {"code": "search_unavailable", "request_id": request_id},
            headers={"Retry-After": "1"},
        ) from exc
    return videos, choices, decision, query_plan


def decide_feed(conn, session, source_request, previous_feed, media_check):
    videos = {row["id"]: row for row in conn.execute("SELECT * FROM videos ORDER BY id")}
    source = None
    current_video = None
    queued = []
    if source_request:
        source = list_for_session(conn, session, source_request)
        if source["scene"] != "search":
            raise HTTPException(422, "source_request_id must refer to a search")
        current_video, queued = feed_origin(conn, session, source)
    if previous_feed:
        queued = queued_through(previous_feed, len(previous_feed["items"]))
    choices, decision = recommend(conn, session, source, current_video, videos, queued, media_check)
    decision["pagination"] = {
        "previous_feed_request_id": previous_feed["id"] if previous_feed else None,
        "prior_video_ids": queued,
    }
    query_plan = (source["decision"].get("query_plan") or prepare(source["query"]).snapshot()) if source else None
    return videos, choices, decision, query_plan


def drop_unavailable_natural(choices, videos, decision, media_key):
    removed = [choice.video_id for choice in choices if videos[choice.video_id]["media_key"] == media_key]
    if not removed:
        return choices
    remaining = [choice for choice in choices if choice.video_id not in removed]
    if "unplayable_video_ids" in decision:
        decision["unplayable_video_ids"].extend(removed)
        if not remaining:
            decision["status"] = "no_playable_candidates"
    else:
        for video_id in removed:
            decision["candidates"][video_id]["filter"] = "media_unavailable"
    return remaining


def get_list(session, scene, key, *, query=None, source_entry=None, source_request=None, previous_feed_id=None):
    args = (query, source_entry, source_request, previous_feed_id)
    with connect() as conn:
        # Wait before reading, so concurrent callers with the same key see the
        # winner's committed snapshot without each running the decision.
        lock_key = f"list:{session}:{scene}:{key}"
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
        previous = conn.execute(
            """
            SELECT id, query, source_entry_id, source_request_id, previous_feed_request_id, items
            FROM result_lists WHERE session_id = %s AND scene = %s AND idempotency_key = %s
            """,
            (session, scene, key),
        ).fetchone()
        if previous:
            parent = previous["previous_feed_request_id"]
            if args != (previous["query"], previous["source_entry_id"],
                        None if parent else previous["source_request_id"], parent):
                raise HTTPException(409, "Idempotency-Key already used with different content")
            return {"request_id": previous["id"], "items": previous["items"]}

        previous_feed = None
        if previous_feed_id:
            previous_feed = list_for_session(conn, session, previous_feed_id)
            if previous_feed["scene"] != "feed":
                raise HTTPException(422, "previous_feed_request_id must refer to a feed")
            if not previous_feed["items"]:
                raise HTTPException(422, "An empty feed page has no continuation")
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"feed-next:{previous_feed_id}",))
            if conn.execute("SELECT 1 FROM result_lists WHERE previous_feed_request_id = %s",
                            (previous_feed_id,)).fetchone():
                raise HTTPException(409, "Feed page already continued with a different Idempotency-Key")
            source_request = previous_feed["source_request_id"]

        request_id = uuid4().hex
        media_check = cached_media_check()
        if scene == "search":
            videos, choices, decision, query_plan = decide_search(
                conn, session, key, request_id, query, source_entry, media_check,
            )
        else:
            videos, choices, decision, query_plan = decide_feed(
                conn, session, source_request, previous_feed, media_check,
            )
        paid_videos, paid, recall = recall_campaigns(
            conn, session, scene, decision.get("source") or (
                {"source_entry_id": source_entry} if source_entry else None
            ), query_plan, decision.get("feedback"), media_check,
        )
        decision["advertising"] = recall
        decision["exposure_version"] = EXPOSURE_POLICY["version"]
        snapshot_args = (query, source_entry, source_request, previous_feed_id)
        blocked = {}
        while True:
            decision["natural_order"] = [choice.video_id for choice in choices]
            inputs = mixing_inputs(scene, choices, paid, decision)
            natural_snapshot = [
                {key: value for key, value in make_item(session, request_id, position,
                                                        videos[choice.video_id], choice).items()
                 if key != "entry_id"}
                for position, choice in enumerate(choices[:inputs["page_size"]], 1)
            ]
            mix = compare_pages(inputs, blocked)
            decision["mixing"] = {**mix, "natural_snapshot": natural_snapshot,
                                  "reservation_failures": blocked.copy()}
            position = mix["selected"]["position"]
            selected = selected_candidates(mix["selected"], choices, paid)
            items = [
                make_item(session, request_id, index,
                          (paid_videos if choice.campaign else videos)[choice.video_id], choice)
                for index, choice in enumerate(selected, 1)
            ]
            if position is None:
                save_list(conn, request_id, session, scene, key, snapshot_args, items, decision)
                break

            choice = selected[position - 1]
            campaign_id = choice.campaign["campaign_id"]
            try:
                with conn.transaction():
                    conn.execute("SET LOCAL lock_timeout = '400ms'")
                    conn.execute("SET LOCAL statement_timeout = '800ms'")
                    reservation = authorize_reservation(conn, session, scene, choice, paid_videos[choice.video_id])
                    decision["mixing"]["reservation"] = {
                        **reservation,
                        "reserved_at": reservation["reserved_at"].isoformat(),
                        "expires_at": reservation["expires_at"].isoformat(),
                    }
                    save_list(conn, request_id, session, scene, key, snapshot_args, items, decision)
                    store_reservation(conn, request_id, position, reservation)
                break
            except ReservationRejected as exc:
                reason = str(exc)
                blocked[campaign_id] = reason
                if reason == "media_unavailable":
                    # The fresh check also invalidates any organic placement using that file.
                    media_key = paid_videos[choice.video_id]["media_key"]
                    choices = drop_unavailable_natural(choices, videos, decision, media_key)
                    for option in paid:
                        if paid_videos[option.video_id]["media_key"] == media_key:
                            blocked[option.campaign["campaign_id"]] = reason
            except (LockNotAvailable, QueryCanceled, DeadlockDetected, IntegrityError) as exc:
                logger.warning("Reservation failed for request %s: %s", request_id, type(exc).__name__)
                blocked[campaign_id] = "reservation_unavailable"
        return {"request_id": request_id, "items": items}


def save_list(conn, request_id, session, scene, key, args, items, decision):
    conn.execute(
        """
        INSERT INTO result_lists
            (id, session_id, scene, idempotency_key, query, source_entry_id,
             source_request_id, previous_feed_request_id, items, decision)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (request_id, session, scene, key, *args, Jsonb(items), Jsonb(decision)),
    )


@router.post("/search", response_model=ResultList, response_model_exclude_none=True)
def search(body: SearchRequest, key: IdempotencyKey, request: Request, response: Response):
    return get_list(session_id(request, response), "search", key, query=body.query,
                    source_entry=body.source_entry_id)


@router.post("/feed", response_model=ResultList, response_model_exclude_none=True)
def feed(body: FeedRequest, key: IdempotencyKey, request: Request, response: Response):
    return get_list(session_id(request, response), "feed", key,
                    source_request=body.source_request_id, previous_feed_id=body.previous_feed_request_id)
