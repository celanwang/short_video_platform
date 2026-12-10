import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import AwareDatetime, Field, field_validator

from ..ad_ledger import lock_event_receipts, reconcile_ad_events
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


def record_event(conn, event_id, event_fields, exposure_version, *, received_at=None):
    inserted = conn.execute(
        """
        INSERT INTO player_events
            (id, request_id, position, type, from_ms, to_ms, occurred_at, exposure_version, received_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s::timestamptz, clock_timestamp()))
        ON CONFLICT DO NOTHING RETURNING id
        """,
        (event_id, *event_fields, exposure_version, received_at),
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
            campaign_id = None
            if event.type in {"impression", "ad_click"}:
                campaign_id = (item.get("ad") or {}).get("campaign_id")
            batch[event.event_id] = (fields, version, campaign_id)

        # Admit paid receipts as one batch on the database clock, before waiting on campaign rows.
        lock_event_receipts(conn)
        paid_entries = {(fields[0], fields[1], campaign_id)
                        for fields, _, campaign_id in batch.values() if campaign_id}
        received_at = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"] if paid_entries else None
        for event_id, (fields, version, campaign_id) in batch.items():
            if campaign_id:
                record_event(conn, event_id, fields, version, received_at=received_at)
            else:
                record_event(conn, event_id, fields, version)
        if paid_entries:
            # Retries also reconcile durable receipts left by an interrupted request.
            conn.commit()
            reconcile_ad_events(conn, paid_entries)
    return Response(status_code=204)
