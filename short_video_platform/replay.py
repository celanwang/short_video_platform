"""Read saved decisions and separately report feedback that arrived later."""

from psycopg import sql

from .db import connect
from .mixing import compare_pages
from .player.feedback_time import available_at


def replay(request_id, *, compare=False):
    with connect() as conn:
        saved = conn.execute(
            """
            SELECT id AS request_id, session_id, scene, query, source_entry_id, source_request_id,
                   previous_feed_request_id, created_at, items, decision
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
                return {**failed, "items": [], "source_request_id": None, "late_rewatch_events": [], "ledger": []}
            raise LookupError(f"Unknown request_id: {request_id}")

        session = saved.pop("session_id")
        if saved["previous_feed_request_id"] is None:
            saved.pop("previous_feed_request_id")
        decision = saved["decision"]
        feedback = decision.get("feedback")
        if feedback and "visible_event_ids" in feedback:
            saved.update(feedback_diagnostics(conn, session, feedback))
            late = []
        else:
            late = legacy_late_rewatch(conn, saved, feedback)

        saved["ledger"] = conn.execute("""
            SELECT a.*, a.request_id || ':' || a.position AS entry_id,
                   impression.occurred_at AS impression_occurred_at,
                   click.occurred_at AS click_occurred_at, click.received_at AS click_received_at
            FROM ad_ledger a
            LEFT JOIN player_events impression ON impression.id = a.exposure_event_id
            LEFT JOIN player_events click ON click.id = a.billing_event_id
            WHERE a.request_id = %s ORDER BY a.position
            """, (request_id,)).fetchall()

    if compare:
        saved["strategy_comparison"] = compare_strategies(decision)
    for item in saved["items"]:
        if "ad" in item:
            item["ad"].pop("token", None)
    return {**saved, "late_rewatch_events": late}


def feedback_diagnostics(conn, session, feedback):
    policy = feedback.get("time_policy")
    cutoff = sql.SQL("%(cutoff)s::timestamptz")
    late = sql.SQL("e.occurred_at <= {}").format(cutoff)
    if policy:
        # A row inserted by the cutoff may have committed afterward. Apply the
        # saved clock tolerance to it, without treating later actions as late
        # just because their receipt and occurrence timestamps are close.
        late = sql.SQL("({} OR ({}))").format(
            late, available_at(cutoff, client_ahead_ms=policy["client_ahead_ms"]),
        )
    rows = conn.execute(sql.SQL("""
        SELECT e.id AS event_id, e.request_id || ':' || e.position AS entry_id,
               e.type, e.from_ms, e.to_ms, e.occurred_at, e.received_at,
               e.id = ANY(%(ahead)s::text[]) AS clock_ahead
        FROM player_events e JOIN result_lists l ON l.id = e.request_id
        WHERE l.session_id = %(session)s AND e.type IN ('impression', 'watch', 'seek')
            AND e.id <> ALL(%(visible)s::text[])
            AND (({late}) OR e.id = ANY(%(ahead)s::text[]))
        ORDER BY e.received_at, e.id
        """).format(late=late), {
            "session": session, "cutoff": feedback["read_at"],
            "visible": feedback["visible_event_ids"],
            "ahead": feedback.get("clock_ahead_event_ids", []) if policy else [],
        }).fetchall()
    diagnostics = {"late_feedback_events": []}
    if policy:
        diagnostics["clock_ahead_feedback_events"] = []
    for row in rows:
        if row.pop("clock_ahead"):
            diagnostics["clock_ahead_feedback_events"].append(row)
        else:
            diagnostics["late_feedback_events"].append(row)
    return diagnostics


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


def compare_strategies(decision):
    mix = decision.get("mixing")
    if mix is None:
        return None
    inputs = mix["inputs"]
    opening = {}
    for candidate in decision["advertising"]["candidates"]:
        if "account" not in candidate:
            continue
        campaign = candidate["campaign"]
        opening[campaign["campaign_id"]] = {
            "budget_cents": campaign["budget_cents"], **candidate["account"],
        }
    quote = mix.get("reservation")
    if quote:
        opening[quote["campaign_id"]].update(quote["account_before"])

    scored = compare_pages(inputs, mix.get("reservation_failures"))
    strategies = {"page_value": scored["selected"], "all_natural": scored["natural"]}
    comparisons = {}
    for name, page in strategies.items():
        account = {campaign_id: starting.copy() for campaign_id, starting in opening.items()}
        campaign_id = page["campaign_id"]
        debit = 0
        if campaign_id in account:
            placement = next(ad for ad in inputs["paid"] if ad["campaign_id"] == campaign_id)
            debit = placement["bid_cents"]
            account[campaign_id]["active_reserved_cents"] += debit
            account[campaign_id]["available_cents"] -= debit
            account[campaign_id]["pending_count"] += 1
        comparisons[name] = {"page": page, "simulated_reservation_cents": debit, "account_after": account}

    return {"opening_account": opening, "strategies": comparisons}
