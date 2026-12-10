from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from time import monotonic, sleep

from fastapi import HTTPException
import httpx
import pytest

from short_video_platform import ad_ledger, lists
from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.player import events as player_events
from short_video_platform.replay import replay
from test_ad_ledger import ad_entry, balances, click, make_due
from test_advertising import campaign_change, fetch
from test_events import event, send, stored_events


def lock_plan(conn):
    return conn.execute("""
        SELECT campaign_id FROM ad_campaigns WHERE campaign_id = 'camp-kit-cpc' FOR UPDATE
        """).fetchone()


def expires_soon(req_id):
    with connect() as conn:
        return conn.execute("""
            UPDATE ad_ledger SET expires_at = clock_timestamp() + interval '1.5 seconds'
            WHERE request_id = %s RETURNING expires_at
            """, (req_id,)).fetchone()["expires_at"]


def wait_until_due(conn, deadline):
    conn.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM %s - clock_timestamp())) + 0.35)",
                 (deadline,))


@pytest.mark.parametrize("same_batch", [False, True], ids=["prior-exposure", "one-batch"])
def test_in_window_receipt_settles_even_when_plan_lock_outlasts_window(client, same_batch):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    impression = event(item, "impression")
    payment = click(item)
    if not same_batch:
        assert send(client, impression).status_code == 204
    deadline = expires_soon(request_id)
    batch = (impression, payment) if same_batch else (payment,)
    with ThreadPoolExecutor(1) as pool:
        with connect() as blocker:
            lock_plan(blocker)
            pending = pool.submit(send, client, *batch)
            wait_until_due(blocker, deadline)
            assert not pending.done()
        assert pending.result(timeout=5).status_code == 204

    by_type = {row["type"]: row for row in stored_events(request_id)}
    [saved] = replay(request_id)["ledger"]
    assert saved["closed_at"] >= deadline
    assert all(saved["reserved_at"] <= row["received_at"] < deadline for row in by_type.values())
    if same_batch:
        assert by_type["impression"]["received_at"] == by_type["ad_click"]["received_at"]
    print("CPC_WINDOW " + json.dumps({
        "mode": "one-batch" if same_batch else "prior-exposure",
        "http": 204, "margin_ms": {
            kind: round((deadline - row["received_at"]).total_seconds() * 1000) for kind, row in by_type.items()
        }, "state": saved["state"], "billing_id": saved["billing_event_id"],
        "request_id": request_id,
    }))
    assert saved["state"] == "settled" and saved["amount_cents"] == 100
    assert saved["billing_event_id"] == payment["event_id"]
    assert balances() == (200, 0, 100)
    assert send(client, impression, payment).status_code == 204
    assert replay(request_id)["ledger"] == [saved]
    assert len(stored_events(request_id)) == 2


def wait_for_receipts(req_id, expected):
    limit = monotonic() + 3
    while monotonic() < limit:
        receipt_ids = {row["id"] for row in stored_events(req_id)}
        if expected <= receipt_ids:
            return
        sleep(0.01)
    pytest.fail(f"Paid receipts were not durable before settlement for {req_id}")


@pytest.mark.parametrize("has_click", [True, False], ids=["settle-and-deny", "release-and-reuse"])
def test_due_sweep_and_new_allocation_preserve_budget_with_split_receipts(client, monkeypatch, has_click):
    # Use an explicit sweep so the test can race it against the real authorization endpoint.
    monkeypatch.setattr("short_video_platform.app.release_due", lambda: 0)
    allocation_started = Event()
    authorize = lists.authorize_reservation

    def observe_allocation(*args):
        allocation_started.set()
        return authorize(*args)

    with campaign_change("budget_cents = 100", "budget_cents = 300"):
        initial, item = ad_entry(client)
        request_id = initial["request_id"]
        impression = event(item, "impression")
        payment = click(item)
        deadline = expires_soon(request_id)
        cookie = client.cookies[COOKIE]
        monkeypatch.setattr(lists, "authorize_reservation", observe_allocation)

        def receipt(payload):
            with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}, timeout=7) as peer:
                return send(peer, payload).status_code

        with ThreadPoolExecutor(4) as pool, httpx.Client(base_url=client.base_url, timeout=6) as newcomer:
            with connect() as blocker:
                lock_plan(blocker)
                exposure = pool.submit(receipt, impression)
                wait_for_receipts(request_id, {impression["event_id"]})
                if has_click:
                    paid = pool.submit(receipt, payment)
                    wait_for_receipts(request_id, {impression["event_id"], payment["event_id"]})
                    assert not paid.done()
                assert not exposure.done()
                wait_until_due(blocker, deadline)
                with connect() as account_reader:
                    now = account_reader.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
                    account = ad_ledger.campaign_usage(account_reader, cookie.split(".")[0], now,
                                                       "camp-kit-cpc")["camp-kit-cpc"]
                    assert account["active_reserved_cents"] == account["expired_reserved_cents"] == 100
                assert balances() == (0, 100, 0)
                competing = pool.submit(fetch, newcomer, "reallocate", "装备包多少钱")
                assert allocation_started.wait(4)
                sweep = pool.submit(ad_ledger.release_due)
                assert sweep.result(timeout=3) == int(not has_click)
            assert exposure.result(timeout=4) == 204
            if has_click:
                assert paid.result(timeout=4) == 204
            next_list = competing.result(timeout=4)

        [before] = replay(request_id)["ledger"]
        stored = stored_events(request_id)
        assert all(row["received_at"] < deadline for row in stored)
        if has_click:
            assert before["state"] == "settled"
            assert before["billing_event_id"] == payment["event_id"]
            assert before["exposure_event_id"] == impression["event_id"]
            assert next_list["items"] == []
            assert replay(next_list["request_id"])["ledger"] == []
            assert balances() == (0, 0, 100)
            assert send(client, payment, impression).status_code == 204
            assert replay(request_id)["ledger"] == [before]
        else:
            assert before["state"] == "released" and before["billing_event_id"] is None
            assert before["exposure_event_id"] == impression["event_id"]
            assert len(next_list["items"]) == 1 and next_list["items"][0]["ad"]
            assert replay(next_list["request_id"])["ledger"][0]["state"] == "reserved"
            assert balances() == (0, 100, 0)
        print("CPC_ALLOCATION " + json.dumps({
            "has_in_window_pair": has_click, "old_state": before["state"],
            "new_paid": bool(next_list["items"]), "available_held_settled": balances(),
        }))


@pytest.mark.parametrize("late_kind", ["impression", "ad_click"])
def test_late_server_receipt_cannot_charge_even_with_an_in_window_client_timestamp(client, late_kind):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    with connect() as conn:
        occurred_at = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].isoformat()
    impression = event(item, "impression", occurred_at=occurred_at)
    payment = click(item, occurred_at=occurred_at)
    early, late = (payment, impression) if late_kind == "impression" else (impression, payment)
    assert send(client, early).status_code == 204
    make_due(request_id)

    assert send(client, late).status_code == 204
    [saved] = replay(request_id)["ledger"]
    late_row = next(row for row in stored_events(request_id) if row["id"] == late["event_id"])
    assert saved["reserved_at"] <= late_row["occurred_at"] < saved["expires_at"] <= late_row["received_at"]
    assert saved["state"] == "released" and saved["billing_event_id"] is None
    assert saved["exposure_event_id"] == impression["event_id"]
    assert send(client, early, late).status_code == 204
    assert replay(request_id)["ledger"] == [saved]
    assert balances() == (300, 0, 0)


@pytest.mark.parametrize("recover_in_sweep", [False, True], ids=["retry", "sweep"])
def test_recovers_receipts_committed_before_a_settlement_failure(client, monkeypatch, recover_in_sweep):
    reply, item = ad_entry(client)
    request_id = reply["request_id"]
    impression, payment = event(item, "impression"), click(item)

    def fail_after_receipt(conn, entries):
        raise HTTPException(503, "test settlement unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(player_events, "reconcile_ad_events", fail_after_receipt)
        assert send(client, impression, payment).status_code == 503
    recorded = stored_events(request_id)
    assert {row["id"] for row in recorded} == {impression["event_id"], payment["event_id"]}
    assert balances() == (200, 100, 0)
    if recover_in_sweep:
        make_due(request_id)
        assert ad_ledger.release_due() == 0
        [recovered] = replay(request_id)["ledger"]
        assert recovered["billing_event_id"] == payment["event_id"]
    assert send(client, payment, impression).status_code == 204
    assert stored_events(request_id) == recorded
    [saved] = replay(request_id)["ledger"]
    assert saved["state"] == "settled" and saved["billing_event_id"] == payment["event_id"]
    assert balances() == (200, 0, 100)
