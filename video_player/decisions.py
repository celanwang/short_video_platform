"""Deterministic local adapters for search, recommendation and advertising."""

from dataclasses import dataclass

from .identity import sign


@dataclass(frozen=True)
class Candidate:
    video_id: str
    start_ms: int = 0
    creative_id: str | None = None


TUTORIAL = Candidate("A")
COMPARISON = Candidate("C")
CAMP_KIT_AD = Candidate("B", creative_id="camp-kit")
STAKE = Candidate("D")
CREATIVES = {"camp-kit": {"label": "广告", "landing_url": "/sponsor"}}


def search_catalog(videos, query):
    phrase = query.strip().casefold()
    matches = [
        Candidate(video["id"], segment["start_ms"])
        for video in videos.values()
        for segment in video["segments"]
        if phrase in segment["text"].casefold()
    ]
    if "装备包" in phrase and CAMP_KIT_AD.video_id in videos:
        return [CAMP_KIT_AD, *matches], {"rule": "segment_text_match_with_sponsor"}
    return matches, {"rule": "segment_text_match"}


def recommend(conn, session, source, current_video):
    feedback = conn.execute(
        """
        SELECT statement_timestamp() AS read_at,
            COALESCE(array_agg(DISTINCT l.items -> (e.position - 1) ->> 'video_id')
                FILTER (WHERE e.type = 'impression'), '{}') AS seen,
            COALESCE(array_agg(e.id ORDER BY e.received_at DESC, e.id)
                FILTER (WHERE e.type = 'seek'), '{}') AS rewatch_ids
        FROM player_events e JOIN result_lists l ON l.id = e.request_id
        WHERE l.session_id = %s AND
            (e.type = 'impression' OR
                (l.id = %s AND e.type = 'seek' AND e.from_ms > e.to_ms
                    AND l.items -> (e.position - 1) ->> 'video_id' = 'A'))
        """,
        (session, source),
    ).fetchone()
    seen = set(feedback["seen"])
    seen.add(current_video)
    rewatch_ids = feedback["rewatch_ids"]
    if source and rewatch_ids and "D" not in seen:
        order = (STAKE, COMPARISON, CAMP_KIT_AD, TUTORIAL)
        decision = {"rule": "tutorial_rewatch", "rewatch_event_id": rewatch_ids[0]}
    elif source:
        order = (COMPARISON, CAMP_KIT_AD, STAKE, TUTORIAL)
        decision = {"rule": "search_return_default"}
    else:
        order = (TUTORIAL, COMPARISON, CAMP_KIT_AD, STAKE)
        decision = {"rule": "feed_default"}
    if source:
        # Membership captures the rows visible to this single PostgreSQL read,
        # including when an event was inserted but its transaction was still open.
        decision["feedback"] = {
            "read_at": feedback["read_at"].isoformat(),
            "visible_rewatch_event_ids": rewatch_ids,
        }
    return [candidate for candidate in order if candidate.video_id not in seen], decision


def ad_token(session, entry_id, video_id, creative_id):
    return sign("ad", session, entry_id, video_id, creative_id)


def advertisement(session, entry_id, video_id, creative_id):
    return {
        "creative_id": creative_id,
        **CREATIVES[creative_id],
        "token": ad_token(session, entry_id, video_id, creative_id),
    }
