"""Read saved decisions and separately report feedback that arrived later."""

from .db import connect


def replay(request_id):
    with connect() as conn:
        saved = conn.execute(
            """
            SELECT id AS request_id, session_id, scene, query, source_entry_id, source_request_id,
                   created_at, items, decision
            FROM result_lists WHERE id = %s
            """,
            (request_id,),
        ).fetchone()
        if not saved:
            failed = conn.execute("""
                SELECT id AS request_id, 'search' AS scene, query, source_entry_id,
                       created_at, decision
                FROM search_failures WHERE id = %s
                """, (request_id,)).fetchone()
            if failed:
                return {**failed, "items": [], "source_request_id": None, "late_rewatch_events": []}
            raise LookupError(f"Unknown request_id: {request_id}")

        session = saved.pop("session_id")
        decision = saved["decision"]
        feedback = decision.get("feedback")
        if feedback and "visible_event_ids" in feedback:
            saved["late_feedback_events"] = conn.execute("""
                SELECT e.id AS event_id, e.request_id || ':' || e.position AS entry_id,
                       e.type, e.from_ms, e.to_ms, e.occurred_at, e.received_at
                FROM player_events e JOIN result_lists l ON l.id = e.request_id
                WHERE l.session_id = %s AND e.type IN ('impression', 'watch', 'seek')
                    AND e.occurred_at <= %s AND e.id <> ALL(%s::text[])
                ORDER BY e.received_at, e.id
                """, (session, feedback["read_at"], feedback["visible_event_ids"])).fetchall()
            late = []
        else:
            late = legacy_late_rewatch(conn, saved, feedback)

    for item in saved["items"]:
        if "ad" in item:
            item["ad"].pop("token", None)
    return {**saved, "late_rewatch_events": late}


def legacy_late_rewatch(conn, saved, feedback):
    return conn.execute(
            """
            SELECT e.id AS event_id, e.request_id || ':' || e.position AS entry_id,
                   e.from_ms, e.to_ms, e.occurred_at, e.received_at
            FROM player_events e JOIN result_lists l ON l.id = e.request_id
            WHERE e.request_id = %(source)s AND e.type = 'seek' AND e.from_ms > e.to_ms
                AND l.items -> (e.position - 1) ->> 'video_id' = 'A'
                AND e.occurred_at <= %(happened_by)s
                AND e.id IS DISTINCT FROM %(adopted)s
                AND CASE WHEN %(legacy)s THEN e.received_at > %(created_at)s
                    ELSE e.id <> ALL(%(visible_ids)s::text[]) END
            ORDER BY e.received_at, e.id
            """,
            {
                "source": saved["source_request_id"],
                "happened_by": feedback["read_at"] if feedback else saved["created_at"],
                "adopted": saved["decision"].get("rewatch_event_id"),
                "legacy": feedback is None,
                "created_at": saved["created_at"],
                "visible_ids": feedback["visible_rewatch_event_ids"] if feedback else [],
            },
    ).fetchall()
