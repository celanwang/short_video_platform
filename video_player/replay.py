"""Read a saved decision and, separately, any rewatch feedback that arrived later."""

from .db import connect


def replay(request_id):
    with connect() as conn:
        saved = conn.execute(
            """
            SELECT id AS request_id, scene, query, source_entry_id, source_request_id,
                   created_at, items, decision
            FROM result_lists WHERE id = %s
            """,
            (request_id,),
        ).fetchone()
        if not saved:
            raise LookupError(f"Unknown request_id: {request_id}")

        late = conn.execute(
            """
            SELECT e.id AS event_id, e.request_id || ':' || e.position AS entry_id,
                   e.from_ms, e.to_ms, e.occurred_at, e.received_at
            FROM player_events e JOIN result_lists l ON l.id = e.request_id
            WHERE e.request_id = %s AND e.type = 'seek' AND e.from_ms > e.to_ms
                AND l.items -> (e.position - 1) ->> 'video_id' = 'A'
                AND e.occurred_at <= %s AND e.received_at > %s
            ORDER BY e.received_at, e.id
            """,
            (saved["source_request_id"], saved["created_at"], saved["created_at"]),
        ).fetchall()

    for item in saved["items"]:
        if "ad" in item:
            item["ad"].pop("token", None)
    return {**saved, "late_rewatch_events": late}
