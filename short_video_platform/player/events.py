import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import AwareDatetime, Field, field_validator

from ..ad_ledger import reconcile_ad_events
from ..db import connect
from ..decisions import ad_token
from ..identity import session_id, sign
from ..lists import RequestBody, find_entry


router = APIRouter()
Millis = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]


class PlayerEvent(RequestBody):
    event_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    entry_id: str = Field(min_length=1, max_length=64)
    type: Literal["impression", "watch", "seek", "ended", "ad_click"]
    from_ms: Millis | None = None
    to_ms: Millis | None = None
    occurred_at: AwareDatetime
    ad_token: str | None = Field(default=None, max_length=128)

    @field_validator("occurred_at", mode="before")
    @classmethod
    def require_timestamp_string(cls, value):
        if not isinstance(value, str):
            raise ValueError("occurred_at must be a timestamp string with a time zone")
        return value


class EventBatch(RequestBody):
    events: list[PlayerEvent] = Field(min_length=1, max_length=100)


def validate_event(event, item, session):
    start, end = event.from_ms, event.to_ms
    if event.type in ("watch", "seek"):
        if start is None or end is None or max(start, end) > item["duration_ms"]:
            raise HTTPException(422, "Playback interval must be within the delivered video")
        if start == end or (event.type == "watch" and start > end):
            raise HTTPException(422, "Invalid playback interval direction or length")
    elif start is not None or end is not None:
        raise HTTPException(422, "Only watch and seek accept playback positions")

    if event.type == "ad_click":
        ad = item.get("ad")
        if not ad or not event.ad_token:
            raise HTTPException(403, "Invalid ad token for entry")
        expected = ad_token(session, event.entry_id, item["video_id"],
                            ad["creative_id"], ad.get("campaign_id"))
        if not hmac.compare_digest(ad["token"], expected) or not hmac.compare_digest(
            event.ad_token.encode(), expected.encode()
        ):
            raise HTTPException(403, "Invalid ad token for entry")
    elif event.ad_token is not None:
        raise HTTPException(422, "Only ad_click accepts ad_token")


def record_event(conn, event_id, event_fields, exposure_version):
    inserted = conn.execute(
        """
        INSERT INTO player_events
            (id, request_id, position, type, from_ms, to_ms, occurred_at, exposure_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING RETURNING id
        """,
        (event_id, *event_fields, exposure_version),
    ).fetchone()
    if inserted:
        return True
    previous = conn.execute(
        """
        SELECT request_id, position, type, from_ms, to_ms, occurred_at
        FROM player_events WHERE id = %s
        """,
        (event_id,),
    ).fetchone()
    if previous is not None and tuple(previous.values()) != event_fields:
        raise HTTPException(409, "event_id already used with different content")
    return False


def event_session(
    request: Request,
    outbox_scope: Annotated[str | None, Header(alias="X-Player-Outbox")] = None,
) -> str:
    session = session_id(request)
    # Another tab may have renewed the cookie while this tab still owns old entries.
    if outbox_scope is not None and not hmac.compare_digest(
        outbox_scope.encode(), sign("outbox", session).encode()
    ):
        raise HTTPException(401, "Player outbox session changed")
    return session


@router.post("/events", status_code=204)
def events(body: EventBatch, session: Annotated[str, Depends(event_session)]) -> Response:
    lists = {}
    batch = {}
    with connect() as conn:
        for event in body.events:
            snapshot, position, item = find_entry(conn, session, event.entry_id, lists)
            validate_event(event, item, session)
            fields = (snapshot["id"], position, event.type, event.from_ms,
                      event.to_ms, event.occurred_at)
            if event.event_id in batch and batch[event.event_id][0] != fields:
                raise HTTPException(409, "event_id already used with different content")
            version = snapshot["decision"]["exposure_version"] if event.type == "impression" else None
            campaign_id = (item.get("ad") or {}).get("campaign_id")
            batch[event.event_id] = (fields, version, campaign_id)

        # Serialize short write batches so conflicting event IDs and impressions
        # cannot deadlock across overlapping batches. Feed reads keep their own snapshot.
        conn.execute("SELECT pg_advisory_xact_lock(709835202)")
        paid_entries = set()
        for event_id, (fields, version, campaign_id) in batch.items():
            inserted = record_event(conn, event_id, fields, version)
            request_id, position, kind = fields[:3]
            if inserted and campaign_id and kind in {"impression", "ad_click"}:
                paid_entries.add((request_id, position, campaign_id))
        reconcile_ad_events(conn, paid_entries)
    return Response(status_code=204)
