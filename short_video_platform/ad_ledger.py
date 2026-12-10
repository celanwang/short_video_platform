"""PostgreSQL reservations and first-price CPC settlement."""

from datetime import timedelta

from psycopg import sql

from .db import connect


RESERVATION_WINDOW = timedelta(minutes=5)
EVENT_RECEIPT_LOCK = 709835202


class ReservationRejected(Exception):
    pass


def lock_event_receipts(conn, *, wait=True):
    """Fence the database receipt timestamp against finalizing expired holds."""
    if wait:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (EVENT_RECEIPT_LOCK,))
        return True
    return conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired",
                        (EVENT_RECEIPT_LOCK,)).fetchone()["acquired"]


def campaign_usage(conn, session, at, campaign_id=None):
    # Even a due hold consumes budget until receipt reconciliation makes it terminal.
    rows = conn.execute("""
        SELECT c.campaign_id, coalesce(sum(a.amount_cents) FILTER (
                   WHERE a.state = 'reserved'), 0) AS active_reserved_cents,
               coalesce(sum(a.amount_cents) FILTER (
                   WHERE a.state = 'reserved' AND a.expires_at <= %(at)s), 0) AS expired_reserved_cents,
               coalesce(sum(a.amount_cents) FILTER (
                   WHERE a.state = 'settled'), 0) AS settled_cents,
               count(*) FILTER (
                   WHERE l.session_id = %(session)s AND
                         a.exposed_at > %(at)s - make_interval(secs => c.frequency_window_seconds)
               ) AS exposure_count,
               count(*) FILTER (
                   WHERE l.session_id = %(session)s AND a.state = 'reserved'
                         AND a.exposed_at IS NULL
               ) AS pending_count,
               count(*) FILTER (
                   WHERE l.session_id = %(session)s AND a.state = 'reserved'
                         AND a.expires_at <= %(at)s AND a.exposed_at IS NULL
               ) AS expired_pending_count
        FROM ad_campaigns c
        LEFT JOIN ad_ledger a ON a.campaign_id = c.campaign_id
        LEFT JOIN result_lists l ON l.id = a.request_id
        WHERE (%(campaign)s::text IS NULL OR c.campaign_id = %(campaign)s)
        GROUP BY c.campaign_id
        """, {"campaign": campaign_id, "at": at, "session": session}).fetchall()
    return {row.pop("campaign_id"): row for row in rows}


def budget_available(campaign, account):
    return campaign["budget_cents"] - account["active_reserved_cents"] - account["settled_cents"]


def release_expired(conn, campaign_id=None):
    if not lock_event_receipts(conn, wait=campaign_id is not None):
        return 0
    selection = sql.SQL("""
        SELECT * FROM ad_ledger
        WHERE state = 'reserved' AND expires_at <= statement_timestamp()
              AND (%(campaign)s::text IS NULL OR campaign_id = %(campaign)s)
        ORDER BY expires_at, request_id, position
        LIMIT %(batch_size)s
        FOR UPDATE SKIP LOCKED
        """)
    states = resolve_entries(conn, selection, {"campaign": campaign_id,
                                               "batch_size": 500 if campaign_id is None else None})
    return sum(row["state"] == "released" for row in states)


def release_due():
    with connect() as conn:
        conn.execute("SET LOCAL statement_timeout = '2s'")
        return release_expired(conn)


def store_reservation(conn, request_id, position, reservation):
    conn.execute("""
        INSERT INTO ad_ledger (request_id, position, campaign_id, amount_cents, reserved_at, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        """, (request_id, position, reservation["campaign_id"], reservation["amount_cents"],
              reservation["reserved_at"], reservation["expires_at"]))


def reconcile_ad_events(conn, paid_entries):
    """The campaign lock also serializes frequency checks against actual exposures."""
    if not paid_entries:
        return
    # Admission commits first. No receipt writer holds the gate while waiting on a campaign.
    conn.execute("""
        SELECT campaign_id FROM ad_campaigns WHERE campaign_id = ANY(%s::text[])
        ORDER BY campaign_id FOR UPDATE
        """, (sorted({campaign for _, _, campaign in paid_entries}),)).fetchall()
    lock_event_receipts(conn)
    for request_id, position, campaign_id in sorted(paid_entries):
        reservation = conn.execute("""
            SELECT * FROM ad_ledger WHERE request_id = %s AND position = %s AND campaign_id = %s
            FOR UPDATE
            """, (request_id, position, campaign_id)).fetchone()
        if not reservation:
            # Historical paid entries retain their behavior events without a migrated charge.
            continue
        apply_events(conn, reservation)


def apply_events(conn, reservation):
    selection = sql.SQL("SELECT * FROM ad_ledger WHERE request_id = %s AND position = %s")
    resolve_entries(conn, selection, (reservation["request_id"], reservation["position"]))


def resolve_entries(conn, selection, params):
    """Settle durable in-window receipts first, then expire any unpaid holds."""
    return conn.execute(sql.SQL("""
        WITH targets AS ({selection}),
        outcomes AS (
            SELECT a.request_id, a.position, impression.id AS impression_id,
                   impression.received_at AS impression_at, payment.id AS billing_id,
                   CASE
                       WHEN a.state <> 'reserved' THEN a.state
                       WHEN payment.id IS NOT NULL THEN 'settled'
                       WHEN a.expires_at <= statement_timestamp() THEN 'released'
                       ELSE a.state
                   END AS next_state
            FROM targets a
            LEFT JOIN player_events impression
                ON (impression.request_id, impression.position) = (a.request_id, a.position)
                AND impression.type = 'impression'
            LEFT JOIN LATERAL (
                SELECT e.id FROM player_events e
                WHERE (e.request_id, e.position) = (a.request_id, a.position) AND e.type = 'ad_click'
                      AND a.state = 'reserved'
                      AND impression.received_at >= a.reserved_at AND impression.received_at < a.expires_at
                      AND e.received_at >= a.reserved_at AND e.received_at < a.expires_at
                ORDER BY e.received_at, e.id LIMIT 1
            ) payment ON true
        )
        UPDATE ad_ledger a
        SET exposure_event_id = coalesce(a.exposure_event_id, o.impression_id),
            exposed_at = coalesce(a.exposed_at, o.impression_at),
            billing_event_id = coalesce(a.billing_event_id, o.billing_id),
            closed_at = CASE WHEN a.state <> o.next_state THEN clock_timestamp() ELSE a.closed_at END,
            state = o.next_state
        FROM outcomes o
        WHERE (a.request_id, a.position) = (o.request_id, o.position)
              AND (a.state <> o.next_state OR (a.exposure_event_id IS NULL AND o.impression_id IS NOT NULL))
        RETURNING a.state
        """).format(selection=selection), params).fetchall()
