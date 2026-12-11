from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform import lists
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search import context
from short_video_platform.search.models import ModelUnavailable
from test_events import event, send
from test_lists import post_list
from test_replay import database_now
from test_search_context import WITH_LIMIT, stake_entry, watch


@pytest.mark.parametrize("rewrite_status", ["used", "fallback"])
def test_index_failure_freezes_the_plan_and_reuses_it_on_retry(client, monkeypatch, rewrite_status):
    entry = stake_entry(client)
    watched = watch(entry, offset=-1)
    assert send(client, watched).status_code == 204
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.setenv("SEARCH_REWRITE_URL", "http://127.0.0.1:1")
    calls, submitted = [], []
    search_catalog = lists.search_catalog

    def rewrite(path, body, **kwargs):
        calls.append(body)
        if rewrite_status == "fallback":
            raise ModelUnavailable("model_timeout")
        return {"version": "test-local", "query": "地钉"}

    def observe(conn, plan, media_check):
        snapshot = plan.snapshot()
        submitted.append({**snapshot, "facts": list(snapshot["facts"])})
        return search_catalog(conn, plan, media_check)

    monkeypatch.setattr(context, "model_request", rewrite)
    monkeypatch.setattr(lists, "search_catalog", observe)
    body = {"query": WITH_LIMIT, "source_entry_id": entry["entry_id"]}
    key = "index-interruption"
    with monkeypatch.context() as offline:
        offline.setenv("VESPA_URL", "http://127.0.0.1:1")
        failed = post_list(client, "search", key, body)
        assert failed.status_code == 503 and failed.headers["Retry-After"] == "1"
        detail = failed.json()["detail"]
        assert detail["code"] == "search_unavailable"
        saved = replay(detail["request_id"])
        plan = saved["decision"]["query_plan"]
        assert saved["decision"]["status"] == "index_unavailable"
        assert submitted == [plan] and len(calls) == 1
        assert plan["context"]["watch"]["event_id"] == watched["event_id"]
        assert plan["context"]["status"] == "used" and plan["max_duration_ms"] == 180_000
        assert plan["rewrite"] == (
            {"status": "used", "query": "地钉", "model": "test-local"} if rewrite_status == "used" else
            {"status": "fallback", "reason": "model_timeout"}
        )
        assert saved["items"] == saved["ledger"] == []

        later = event(entry, "seek", from_ms=10000, to_ms=15000, occurred_at=database_now())
        assert send(client, later).status_code == 204
        repeat = post_list(client, "search", key, body)
        assert repeat.status_code == 503
        second_id = repeat.json()["detail"]["request_id"]
        assert second_id != saved["request_id"]
        assert replay(second_id)["decision"]["query_plan"] == plan
        assert post_list(client, "search", key, {**body, "query": "别的问题"}).status_code == 409
        assert submitted == [plan, plan] and len(calls) == 1

    recovered = post_list(client, "search", key, body).raise_for_status().json()
    assert recovered["items"][0]["video_id"] == "D" and recovered["items"][0]["start_ms"] == 4000
    assert replay(recovered["request_id"])["decision"]["query_plan"] == plan
    assert post_list(client, "search", key, body).json() == recovered
    assert submitted == [plan, plan, plan] and len(calls) == 1
    assert replay(saved["request_id"]) == saved
    fresh = post_list(client, "search", "new-lookup", body).raise_for_status().json()
    fresh_plan = replay(fresh["request_id"])["decision"]["query_plan"]
    assert fresh_plan["context"]["latest_seek"]["event_id"] == later["event_id"]
    assert fresh_plan["context"]["status"] == "no_watched_evidence" and fresh_plan["rewrite"] is None


def test_old_failure_can_still_be_replayed_without_claiming_a_retry_key(client):
    entry = stake_entry(client)
    old_id = uuid4().hex
    decision = {"status": "index_unavailable", "query_plan": {"original": WITH_LIMIT}, "reason": "old failure"}
    with connect() as conn:
        conn.execute("""
            INSERT INTO search_failures (id, query, source_entry_id, decision) VALUES (%s, %s, %s, %s)
            """, (old_id, WITH_LIMIT, entry["entry_id"], Jsonb(decision)))
    old = replay(old_id)
    assert old["decision"] == decision and old["items"] == old["ledger"] == []

    explicit = post_list(client, "search", "new-key", {"query": "地钉怎么固定帐篷"}).raise_for_status().json()
    assert explicit["items"][0]["video_id"] == "D"
    assert replay(old_id) == old
