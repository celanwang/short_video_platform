"""PostgreSQL reservations and first-price CPC settlement."""

from datetime import timedelta

from .db import connect


RESERVATION_WINDOW = timedelta(minutes=5)


class ReservationRejected(Exception):
    pass


def campaign_usage(conn, session, at, campaign_id=None):
    rows = conn.execute("""
        SELECT c.campaign_id, coalesce(sum(a.amount_cents) FILTER (
                   WHERE a.state = 'reserved' AND a.expires_at > %(at)s), 0) AS active_reserved_cents,
               coalesce(sum(a.amount_cents) FILTER (
                   WHERE a.state = 'settled'), 0) AS settled_cents,
               count(*) FILTER (
                   WHERE l.session_id = %(session)s AND
                         a.exposed_at > %(at)s - make_interval(secs => c.frequency_window_seconds)
               ) AS exposure_count,
               count(*) FILTER (
                   WHERE l.session_id = %(session)s AND a.state = 'reserved'
                         AND a.expires_at > %(at)s AND a.exposed_at IS NULL
               ) AS pending_count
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
    if campaign_id is not None:
        return conn.execute("""
            UPDATE ad_ledger SET state = 'released', closed_at = clock_timestamp()
            WHERE campaign_id = %s AND state = 'reserved' AND expires_at <= clock_timestamp()
            """, (campaign_id,)).rowcount
    return conn.execute("""
        WITH due AS (
            SELECT request_id, position FROM ad_ledger
            WHERE state = 'reserved' AND expires_at <= statement_timestamp()
            ORDER BY expires_at, request_id, position LIMIT 500
            FOR UPDATE SKIP LOCKED
        )
        UPDATE ad_ledger a SET state = 'released', closed_at = clock_timestamp()
        FROM due WHERE (a.request_id, a.position) = (due.request_id, due.position)
        """).rowcount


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
    conn.execute("""
        SELECT campaign_id FROM ad_campaigns WHERE campaign_id = ANY(%s::text[])
        ORDER BY campaign_id FOR UPDATE
        """, (sorted({campaign for _, _, campaign in paid_entries}),)).fetchall()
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
    entry = (reservation["request_id"], reservation["position"])
    impression = conn.execute("""
        SELECT id, received_at FROM player_events
        WHERE request_id = %s AND position = %s AND type = 'impression'
        """, entry).fetchone()
    if impression and reservation["exposure_event_id"] is None:
        conn.execute("""
            UPDATE ad_ledger SET exposure_event_id = %s, exposed_at = %s
            WHERE request_id = %s AND position = %s
            """, (impression["id"], impression["received_at"], *entry))
    if reservation["state"] != "reserved":
        return
    now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
    if now >= reservation["expires_at"]:
        conn.execute("""
            UPDATE ad_ledger SET state = 'released', closed_at = %s
            WHERE request_id = %s AND position = %s
            """, (now, *entry))
        return
    if not impression or not reservation["reserved_at"] <= impression["received_at"] < reservation["expires_at"]:
        return
    click = conn.execute("""
        SELECT id FROM player_events
        WHERE request_id = %s AND position = %s AND type = 'ad_click'
              AND received_at >= %s AND received_at < %s
        ORDER BY received_at, id LIMIT 1
        """, (*entry, reservation["reserved_at"], reservation["expires_at"])).fetchone()
    if click:
        conn.execute("""
            UPDATE ad_ledger SET state = 'settled', closed_at = %s, billing_event_id = %s
            WHERE request_id = %s AND position = %s
            """, (now, click["id"], *entry))
