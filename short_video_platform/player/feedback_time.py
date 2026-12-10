"""Decision-time policy for committed playback feedback (independent of billing)."""

from datetime import timedelta

from psycopg import sql


TIME_POLICY = {"version": "received-or-small-client-lead-v1", "client_ahead_ms": 250}
READ_TIME = sql.SQL("statement_timestamp()")


def available_at(cutoff, *, client_ahead_ms=TIME_POLICY["client_ahead_ms"]):
    """SQL predicate for a player_events row aliased as e.

    The caller's statement snapshot determines commit visibility. The time checks
    admit ordinary past events and a bounded client lead measured at receipt.
    """
    return sql.SQL("""
        e.received_at <= {cutoff}
        AND (e.occurred_at <= {cutoff} OR e.occurred_at <= e.received_at + {tolerance})
        """).format(cutoff=cutoff, tolerance=sql.Literal(timedelta(milliseconds=client_ahead_ms)))
