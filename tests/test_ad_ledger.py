from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event

import httpx
import pytest

from short_video_platform import ad_ledger, lists
from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.player import events as player_events
from short_video_platform.replay import replay
from test_advertising import campaign_change, fetch
from test_events import event, send, stored_events
from test_lists import post_list


def ledger(request_id):
    with connect() as conn:
        return conn.execute("SELECT * FROM ad_ledger WHERE request_id = %s", (request_id,)).fetchone()


def balances():
    with connect() as conn:
        row = conn.execute("""
            SELECT budget_cents,
                   coalesce(sum(amount_cents) FILTER (WHERE state = 'reserved'), 0) AS reserved,
                   coalesce(sum(amount_cents) FILTER (WHERE state = 'settled'), 0) AS settled
            FROM ad_campaigns c LEFT JOIN ad_ledger a USING (campaign_id)
            WHERE c.campaign_id = 'camp-kit-cpc' GROUP BY c.campaign_id
            """).fetchone()
    available = row["budget_cents"] - row["reserved"] - row["settled"]
    assert available >= 0
    return available, row["reserved"], row["settled"]


def ad_entry(client, key="ad"):
    replied = fetch(client, key, "装备包多少钱")
    [item] = replied["items"]
    assert item["ad"]["campaign_id"] == "camp-kit-cpc"
    return replied, item


def click(item, **kwargs):
    return event(item, "ad_click", ad_token=item["ad"]["token"], **kwargs)


def make_due(request, conn=None):
    if conn is None:
        with connect() as transaction:
            return make_due(request, transaction)
    updated = conn.execute("""
        UPDATE ad_ledger SET expires_at = clock_timestamp() - interval '1 microsecond'
        WHERE request_id = %s AND state = 'reserved'
        """, (request,)).rowcount
    assert updated == 1


def test_concurrent_last_100_cents_is_reserved_only_once(client, monkeypatch):
    barrier = Barrier(2)
    recall = lists.recall_campaigns

    def same_recall(*args):
        result = recall(*args)
        assert result[2]["candidates"][0]["account"]["available_cents"] == 100
        barrier.wait(timeout=4)
        return result

    monkeypatch.setattr(lists, "recall_campaigns", same_recall)
    client.get("/").raise_for_status()
    cookie = client.cookies[COOKIE]

    def request(key):
        with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}) as peer:
            # B has a natural result, so the losing reservation changes attribution only.
            return fetch(peer, key, "装备包")

    with campaign_change("budget_cents = 100", "budget_cents = 300"), ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(request, ["one", "two"]))
        winner, = [reply for reply in replies if reply["items"][0].get("ad")]
        loser, = [reply for reply in replies if not reply["items"][0].get("ad")]
        assert ledger(winner["request_id"])["amount_cents"] == 100
        assert ledger(loser["request_id"]) is None
        mixing = replay(loser["request_id"])["decision"]["mixing"]
        assert mixing["reservation_failures"] == {"camp-kit-cpc": "insufficient_budget"}
        assert [item["video_id"] for item in loser["items"]] == ["B"]
        assert post_list(client, "search", "one", {"query": "装备包"}).json() == replies[0]
        assert balances() == (0, 100, 0)


def test_failed_ledger_insert_rolls_back_paid_snapshot_and_returns_natural(client, monkeypatch):
    save = lists.store_reservation

    def invalid_reservation(conn, request_id, position, reservation):
        save(conn, request_id, position, {**reservation, "amount_cents": -1})

    monkeypatch.setattr(lists, "store_reservation", invalid_reservation)
    reply = fetch(client, "fallback", "装备包")
    [item] = reply["items"]
    assert item["video_id"] == "B" and "ad" not in item
    assert ledger(reply["request_id"]) is None and balances() == (300, 0, 0)
    mixing = replay(reply["request_id"])["decision"]["mixing"]
    assert mixing["reservation_failures"] == {"camp-kit-cpc": "reservation_unavailable"}
    assert "reservation" not in mixing
    assert fetch(client, "fallback", "装备包") == reply


def test_two_clicks_with_distinct_ids_settle_one_entry_once(client):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    impression = event(item, "impression")
    assert send(client, impression).status_code == 204
    assert balances() == (200, 100, 0)
    cookie = client.cookies[COOKIE]
    clicks = [click(item), click(item)]
    barrier = Barrier(2)

    def report(payload):
        with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}) as peer:
            barrier.wait(timeout=4)
            return send(peer, payload).status_code

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(report, clicks)) == [204, 204]
    settled = ledger(request_id)
    assert settled["state"] == "settled"
    assert settled["billing_event_id"] in {payload["event_id"] for payload in clicks}
    assert settled["exposure_event_id"] == impression["event_id"]
    assert send(client, *clicks, impression).status_code == 204
    assert ledger(request_id) == settled
    assert len(stored_events(request_id)) == 3
    assert balances() == (200, 0, 100)


def test_click_before_impression_is_pending_then_billed_at_frozen_first_price(client):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    now = datetime.now(timezone.utc)
    first_click = click(item, occurred_at=now.isoformat())
    assert send(client, first_click).status_code == 204
    assert ledger(request_id)["state"] == "reserved"
    assert balances() == (200, 100, 0)
    with campaign_change("bid_cents = 180", "bid_cents = 100"):
        impression = event(item, "impression", occurred_at=(now + timedelta(milliseconds=1)).isoformat())
        assert send(client, impression).status_code == 204
    assert ledger(request_id)["billing_event_id"] == first_click["event_id"]
    assert balances() == (200, 0, 100)


def test_pending_slot_becomes_actual_and_expiry_only_frees_unseen_frequency(client):
    with campaign_change("frequency_cap = 1", "frequency_cap = 2"):
        first, _ = ad_entry(client, "unseen")
        held = fetch(client, "blocked-by-pending", "装备包多少钱")
        [candidate] = replay(held["request_id"])["decision"]["advertising"]["candidates"]
        assert held["items"] == [] and candidate["filter"] == "frequency_cap"
        assert candidate["account"]["pending_count"] == 1 and candidate["account"]["exposure_count"] == 0

        make_due(first["request_id"])
        ad_ledger.release_due()
        second, item = ad_entry(client, "exposed")
        impression = event(item, "impression")
        assert send(client, impression, event(item, "impression")).status_code == 204
        make_due(second["request_id"])
        ad_ledger.release_due()
        denied = fetch(client, "blocked-by-real-exposure", "装备包多少钱")
        [candidate] = replay(denied["request_id"])["decision"]["advertising"]["candidates"]
        assert denied["items"] == [] and candidate["filter"] == "frequency_cap"
        assert candidate["account"]["pending_count"] == 0 and candidate["account"]["exposure_count"] == 1
        assert ledger(second["request_id"])["exposure_event_id"] == impression["event_id"]
        assert balances() == (300, 0, 0)


@pytest.mark.parametrize("settles_first", [True, False])
def test_settlement_and_expiration_race_have_one_terminal_state(client, monkeypatch, settles_first):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(ad_ledger, "RESERVATION_WINDOW", timedelta(seconds=2))
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    impression = event(item, "impression", occurred_at=now.isoformat())
    payment = click(item, occurred_at=(now + timedelta(milliseconds=1)).isoformat())
    assert send(client, impression).status_code == 204
    cookie = client.cookies[COOKIE]
    locked, finish = Event(), Event()
    apply = ad_ledger.apply_events

    def retain_payment_lock(conn, reservation):
        apply(conn, reservation)
        locked.set()
        assert finish.wait(6)

    def submit_payment():
        with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}, timeout=8) as peer:
            return send(peer, payment).status_code

    if settles_first:
        monkeypatch.setattr(ad_ledger, "apply_events", retain_payment_lock)
        with ThreadPoolExecutor(2) as pool:
            future = pool.submit(submit_payment)
            try:
                assert locked.wait(4)
                with connect() as conn:
                    conn.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM %s - clock_timestamp())))",
                                 (ledger(request_id)["expires_at"],))
                assert pool.submit(ad_ledger.release_due).result(timeout=4) == 0
            finally:
                finish.set()
            assert future.result(timeout=5) == 204
    else:
        def release_first():
            with connect() as conn:
                make_due(request_id, conn)
                assert ad_ledger.release_expired(conn) == 1
                locked.set()
                assert finish.wait(6)

        def reached_receipt(event, item, session):
            validate(event, item, session)
            payment_started.set()

        payment_started = Event()
        validate = player_events.validate_event
        monkeypatch.setattr("short_video_platform.player.events.validate_event", reached_receipt)
        with ThreadPoolExecutor(2) as pool:
            expiry = pool.submit(release_first)
            try:
                assert locked.wait(4)
                future = pool.submit(submit_payment)
                assert payment_started.wait(4)
            finally:
                finish.set()
            expiry.result(timeout=5)
            assert future.result(timeout=5) == 204
    row = ledger(request_id)
    assert row["state"] == ("settled" if settles_first else "released")
    assert row["billing_event_id"] == (payment["event_id"] if settles_first else None)
    assert balances() == ((200, 0, 100) if settles_first else (300, 0, 0))
    assert ad_ledger.release_due() == 0
    assert send(client, payment).status_code == 204
    assert ledger(request_id) == row


def test_campaign_paused_after_recall_falls_back_to_natural(client, monkeypatch):
    recall = lists.recall_campaigns

    def pause_after_recall(*args):
        result = recall(*args)
        assert result[1]
        with connect() as conn:
            conn.execute("UPDATE ad_campaigns SET enabled = false WHERE campaign_id = 'camp-kit-cpc'")
        return result

    monkeypatch.setattr(lists, "recall_campaigns", pause_after_recall)
    with campaign_change("enabled = true", "enabled = true"):
        reply = fetch(client, "paused-at-delivery", "装备包")
    assert [item["video_id"] for item in reply["items"]] == ["B"]
    assert "ad" not in reply["items"][0]
    assert ledger(reply["request_id"]) is None
    assert replay(reply["request_id"])["decision"]["mixing"]["reservation_failures"] == {
        "camp-kit-cpc": "paused",
    }


def test_late_impression_counts_as_exposure_but_cannot_revive_reservation(client):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    assert send(client, click(item)).status_code == 204
    make_due(request_id)
    ad_ledger.release_due()
    impression = event(item, "impression")
    assert send(client, impression).status_code == 204
    row = ledger(request_id)
    assert row["state"] == "released"
    assert row["exposure_event_id"] == impression["event_id"]
    assert row["billing_event_id"] is None
    assert balances() == (300, 0, 0)
