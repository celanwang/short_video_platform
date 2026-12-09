"""Deterministic local adapters for search, recommendation and advertising."""

from .identity import sign


def search_catalog(videos, query):
    phrase = query.strip().casefold()
    matches = [
        (video["id"], segment["start_ms"])
        for video in videos.values()
        for segment in video["segments"]
        if phrase in segment["text"].casefold()
    ]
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
        order = ("D", "C", "B", "A")
        decision = {"rule": "tutorial_rewatch", "rewatch_event_id": rewatch_ids[0]}
    elif source:
        order = ("C", "B", "D", "A")
        decision = {"rule": "search_return_default"}
    else:
        order = ("A", "C", "B", "D")
        decision = {"rule": "feed_default"}
    if source:
        # Membership captures the rows visible to this single PostgreSQL read,
        # including when an event was inserted but its transaction was still open.
        decision["feedback"] = {
            "read_at": feedback["read_at"].isoformat(),
            "visible_rewatch_event_ids": rewatch_ids,
        }
    return [(video_id, 0) for video_id in order if video_id not in seen], decision


def ad_token(session, entry_id, video_id, creative_id):
    return sign("ad", session, entry_id, video_id, creative_id)


def advertisement(session, entry_id, video_id):
    if video_id == "B":
        creative_id = "camp-kit"
        return {
            "creative_id": creative_id,
            "label": "广告",
            "landing_url": "/sponsor",
            "token": ad_token(session, entry_id, video_id, creative_id),
        }
