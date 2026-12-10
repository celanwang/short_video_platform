from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event
from uuid import uuid4

from psycopg.types.json import Jsonb

from test_ad_ledger import balances, click
from test_advertising import campaign_change, fetch
from test_events import event, send, stored_events
from test_lists import QUERY, post_list
from short_video_platform import lists
from short_video_platform.__main__ import initialize
from short_video_platform.decisions import ad_token
from short_video_platform.identity import COOKIE
from short_video_platform.player import events
from short_video_platform.db import connect
from short_video_platform.replay import replay


def database_now():
    # Replay compares client timestamps against PostgreSQL's clock. Keep the
    # synthetic timestamps on that clock even when Docker and the host drift.
    with connect() as conn:
        return conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].isoformat()


def test_replay_uses_the_feedback_visible_during_recommendation(client, monkeypatch):
    search = post_list(client, "search", "search", {"query": QUERY}).raise_for_status().json()
    feed_body = {"source_request_id": search["request_id"]}
    entry = search["items"][0]
    occurred_at = database_now()
    pending = event(entry, "watch", from_ms=35_000, to_ms=43_000, occurred_at=occurred_at)
    between_read_and_save = event(entry, "watch", from_ms=43_000, to_ms=48_000,
                                  occurred_at=occurred_at)
    inserted = Event()
    allow_commit = Event()
    read = Event()
    allow_save = Event()
    record_event, recommend = events.record_event, lists.recommend

    def pause_before_event_commit(conn, event_id, fields, version):
        record_event(conn, event_id, fields, version)
        if event_id == pending["event_id"]:
            inserted.set()
            assert allow_commit.wait(5)

    def pause_after_feedback_read(*args):
        result = recommend(*args)
        read.set()
        assert allow_save.wait(5)
        return result

    monkeypatch.setattr(events, "record_event", pause_before_event_commit)
    monkeypatch.setattr(lists, "recommend", pause_after_feedback_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        committing = pool.submit(send, client, pending)
        try:
            assert inserted.wait(5)
            returning = pool.submit(post_list, client, "feed", "before", feed_body)
            assert read.wait(5)
            allow_commit.set()
            assert committing.result().status_code == 204
            assert send(client, between_read_and_save).status_code == 204
            subsequent_action = event(entry, "watch", from_ms=48_000, to_ms=50_000,
                                      occurred_at=database_now())
            assert send(client, subsequent_action).status_code == 204
        finally:
            allow_commit.set()
            allow_save.set()
        first = returning.result().raise_for_status().json()

    first_replay = replay(first["request_id"])
    assert first_replay["decision"]["rule"] == "session_content"
    feedback = first_replay["decision"]["feedback"]
    assert feedback["visible_watch_event_ids"] == []
    assert first_replay["decision"]["weights"]["watch"] == 0
    first_read = datetime.fromisoformat(feedback["read_at"])
    late_pending, late_between = first_replay["late_feedback_events"]
    assert late_pending["event_id"] == pending["event_id"]
    assert late_between["event_id"] == between_read_and_save["event_id"]
    assert late_pending["received_at"] < first_read < late_between["received_at"]
    assert late_between["received_at"] < first_replay["created_at"]

    second = post_list(client, "feed", "after", feed_body).raise_for_status().json()
    second_replay = replay(second["request_id"])
    decision = second_replay["decision"]
    assert decision["feedback"]["visible_watch_event_ids"] == [
        pending["event_id"], between_read_and_save["event_id"], subsequent_action["event_id"],
    ]
    assert decision["feedback"]["actions"][0]["covered_ms"] == 13_000
    assert decision["weights"]["watch"] == 0.30
    assert second_replay["late_feedback_events"] == []
    assert post_list(client, "feed", "before", feed_body).raise_for_status().json() == first
    assert replay(first["request_id"]) == first_replay


def test_replay_still_reads_legacy_search_return(client):
    search = post_list(client, "search", "search", {"query": QUERY}).raise_for_status().json()
    feed = post_list(client, "feed", "legacy", {
        "source_request_id": search["request_id"],
    }).raise_for_status().json()
    request_id = feed["request_id"]
    with connect() as conn:
        conn.execute("""
            UPDATE result_lists SET decision = '{"rule":"search_return_default"}' WHERE id = %s
            """, (request_id,))
    seek = event(search["items"][0], "seek", from_ms=48_000, to_ms=35_000)
    assert send(client, seek).status_code == 204

    saved = replay(request_id)
    assert saved["decision"]["rule"] == "search_return_default"
    assert [item["entry_id"] for item in saved["items"]] == [item["entry_id"] for item in feed["items"]]
    assert [row["event_id"] for row in saved["late_rewatch_events"]] == [seek["event_id"]]

def test_counterfactual_uses_frozen_offer_and_keeps_actual_ledger_untouched(client):
    reply = fetch(client, "quoted-price", "装备包多少钱")
    [paid] = reply["items"]
    request_id = reply["request_id"]
    original = replay(request_id, compare=True)
    assert original["ledger"][0]["state"] == "reserved"
    comparison = original["strategy_comparison"]
    opening = comparison["opening_account"]["camp-kit-cpc"]
    assert opening["budget_cents"] == opening["available_cents"] == 300
    mixed = comparison["strategies"]["page_value"]
    organic = comparison["strategies"]["all_natural"]
    assert mixed["page"] == original["decision"]["mixing"]["selected"]
    assert mixed["simulated_reservation_cents"] == 100
    assert mixed["account_after"]["camp-kit-cpc"]["available_cents"] == 200
    assert organic["simulated_reservation_cents"] == 0
    assert organic["account_after"]["camp-kit-cpc"] == opening
    assert balances() == (200, 100, 0)

    with campaign_change("bid_cents = 280, enabled = false", "bid_cents = 100, enabled = true"):
        assert fetch(client, "quoted-price", "装备包多少钱") == reply
        exposure = event(paid, "impression")
        payment = click(paid)
        assert send(client, exposure, payment).status_code == 204
        updated = replay(request_id, compare=True)
        assert updated["strategy_comparison"] == comparison
        assert updated["decision"] == original["decision"] and updated["items"] == original["items"]
        assert updated["ledger"][0]["state"] == "settled"
        assert updated["ledger"][0]["billing_event_id"] == payment["event_id"]
        assert updated["ledger"][0]["amount_cents"] == 100
    assert balances() == (200, 0, 100)


def test_upgrade_keeps_legacy_paid_and_organic_placements_and_event_attribution(client, isolated_index_database):
    client.get("/").raise_for_status()
    session = client.cookies[COOKIE].split(".")[0]
    request_id = uuid4().hex
    creative = "camp-kit"
    entry_id = request_id + ":1"
    token = ad_token(session, entry_id, "B", creative)
    organic = {"entry_id": request_id + ":2", "video_id": "B", "title": "组合收纳包",
               "play_url": "/media/B.mp4", "start_ms": 0, "duration_ms": 15000}
    sponsored = {**organic, "entry_id": entry_id,
                 "ad": {"creative_id": creative, "label": "广告", "landing_url": "/sponsor", "token": token}}
    schema_path = Path(__file__).resolve().parents[1] / "short_video_platform" / "schema.sql"
    baseline = schema_path.read_text().split("CREATE TABLE IF NOT EXISTS ad_campaigns", 1)[0]
    with connect() as conn:
        conn.execute(baseline)
        conn.execute("""
            INSERT INTO result_lists (id, session_id, scene, query, idempotency_key, items, decision)
            VALUES (%s, %s, 'search', '装备包', 'legacy-paid', %s, '{"exposure_version":"visible-v1"}')
            """, (request_id, session, Jsonb([sponsored, organic])))
    initialize()
    initialize()

    legacy = fetch(client, "legacy-paid", "装备包")
    assert legacy["request_id"] == request_id
    paid, natural = legacy["items"]
    assert paid["ad"]["token"] == token and "campaign_id" not in paid["ad"]
    assert "ad" not in natural
    assert send(client, event(natural, "ad_click", ad_token=token)).status_code == 403
    assert send(client, event(paid, "impression"), event(paid, "ad_click", ad_token=token)).status_code == 204
    assert {row["type"] for row in stored_events(request_id)} == {"impression", "ad_click"}
    saved = replay(request_id, compare=True)
    assert saved["ledger"] == [] and saved["strategy_comparison"] is None
    assert saved["items"][0]["ad"] == {key: val for key, val in sponsored["ad"].items() if key != "token"}
    assert balances() == (300, 0, 0)

    fresh = post_list(client, "feed", "after-upgrade", {}).raise_for_status().json()
    assert fresh["request_id"] != request_id
    assert replay(fresh["request_id"])["decision"]["mixing"]["natural_snapshot"]
    assert fetch(client, "legacy-paid", "装备包") == legacy
