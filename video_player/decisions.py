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
    events = conn.execute(
        """
        SELECT e.id, e.type, l.items -> (e.position - 1) AS item
        FROM player_events e JOIN result_lists l ON l.id = e.request_id
        WHERE l.session_id = %s AND
            (e.type = 'impression' OR
                (l.id = %s AND e.type = 'seek' AND e.from_ms > e.to_ms))
        ORDER BY e.received_at DESC, e.id
        """,
        (session, source),
    ).fetchall()
    seen = {event["item"]["video_id"] for event in events if event["type"] == "impression"}
    seen.add(current_video)
    rewatch = next(
        (event["id"] for event in events
         if event["type"] == "seek" and event["item"]["video_id"] == "A"),
        None,
    )
    if source and rewatch and "D" not in seen:
        order = ("D", "C", "B", "A")
        decision = {"rule": "tutorial_rewatch", "rewatch_event_id": rewatch}
    elif source:
        order = ("C", "B", "D", "A")
        decision = {"rule": "search_return_default"}
    else:
        order = ("A", "C", "B", "D")
        decision = {"rule": "feed_default"}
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
