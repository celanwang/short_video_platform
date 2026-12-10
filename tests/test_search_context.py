from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from time import perf_counter, sleep

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.context import grounded_rewrite
from short_video_platform.search.index import index_catalog
from short_video_platform.search.query import prepare
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


AMBIGUOUS = "刚才那个怎么固定"
EXPLICIT = "地钉怎么固定帐篷"
SWITCH_TOPIC = "这个装备包多少钱"
WITH_LIMIT = AMBIGUOUS + "，三分钟以内"


def stake_entry(client):
    feed = post_list(client, "feed", "context-source", {}).raise_for_status().json()
    return next(item for item in feed["items"] if item["video_id"] == "D")


def search(client, key, query, entry):
    return post_list(client, "search", key, {
        "query": query, "source_entry_id": entry["entry_id"],
    }).raise_for_status().json()


def watch(entry, *, offset=0):
    now = datetime.now(UTC) + timedelta(seconds=offset)
    return event(entry, "watch", from_ms=4000, to_ms=10000, occurred_at=now.isoformat())


def test_context_uses_only_committed_watches_and_freezes_snapshot(client):
    entry = stake_entry(client)
    pending = watch(entry)
    future = watch(entry, offset=300)
    seek = event(entry, "seek", from_ms=10_000, to_ms=4_000)
    assert send(client, future, seek).status_code == 204
    request_id, position = entry["entry_id"].split(":")
    with connect() as txn:
        txn.execute("""
            INSERT INTO player_events (id, request_id, position, type, from_ms, to_ms, occurred_at)
            VALUES (%s, %s, %s, 'watch', %s, %s, %s)
            """, (pending["event_id"], request_id, int(position), pending["from_ms"],
                  pending["to_ms"], pending["occurred_at"]))
        unconfirmed = search(client, "pending-context", AMBIGUOUS, entry)
        assert unconfirmed["items"] == []
        old = replay(unconfirmed["request_id"])["decision"]["query_plan"]
        assert old["context"]["visible_watches"] == []
    assert search(client, "pending-context", AMBIGUOUS, entry) == unconfirmed

    confirmed = search(client, "confirmed-context", AMBIGUOUS, entry)
    assert (confirmed["items"][0]["video_id"], confirmed["items"][0]["start_ms"]) == ("D", 4000)
    plan = replay(confirmed["request_id"])["decision"]["query_plan"]
    assert plan["context"]["watch"]["event_id"] == pending["event_id"]
    assert [row["event_id"] for row in plan["context"]["visible_watches"]] == [pending["event_id"]]
    assert replay(unconfirmed["request_id"])["decision"]["query_plan"] == old


def test_context_accepts_a_confirmed_watch_with_small_client_clock_offset(client):
    entry = stake_entry(client)
    client_clock = datetime.fromisoformat(database_now()) + timedelta(milliseconds=180)
    watched = event(entry, "watch", from_ms=4000, to_ms=10000, occurred_at=client_clock.isoformat())
    assert send(client, watched).status_code == 204

    result = search(client, "clock-offset", AMBIGUOUS, entry)
    context = replay(result["request_id"])["decision"]["query_plan"]["context"]
    assert context["watch"]["event_id"] == watched["event_id"]
    assert result["items"][0]["start_ms"] == 4000


def test_source_uses_distinct_evidence_from_the_same_generic_title(client, monkeypatch):
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    video_id = "workshop"
    segments = [
        {"id": "brake", "start_ms": 1000, "end_ms": 8000,
         "text": "锁紧刹车拉索", "action": "把刹车拉索卡进线束"},
        {"id": "battery", "start_ms": 32_000, "end_ms": 40_000,
         "text": "扣住电池仓", "action": "用夹扣固定电池仓盖"},
    ]
    with connect() as conn:
        conn.execute("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, '周末工坊记录', 'workshop.mp4', 45000, %s)
            """, (video_id, Jsonb(segments)))
    try:
        with connect() as conn:
            index_catalog(conn)
        source = (
            post_list(client, "search", "workshop-source", {"query": "周末工坊记录"})
            .raise_for_status().json()["items"][0]
        )
        assert source["video_id"] == video_id and source["start_ms"] == 0
        without_watch = search(client, "workshop-unconfirmed", AMBIGUOUS, source)
        assert not without_watch["items"]

        request_ids = []
        for segment in segments:
            viewed = event(source, "watch", from_ms=segment["start_ms"], to_ms=segment["end_ms"],
                           occurred_at=datetime.now(UTC).isoformat())
            assert send(client, viewed).status_code == 204
            result = search(client, segment["id"], AMBIGUOUS, source)
            assert [(item["video_id"], item["start_ms"]) for item in result["items"]][:1] == [
                (video_id, segment["start_ms"]),
            ]
            request_ids.append(result["request_id"])
            saved = replay(result["request_id"])
            plan = saved["decision"]["query_plan"]
            assert plan["original"] == AMBIGUOUS
            assert segment["text"] in plan["retrieval"]
            assert segment["action"] in plan["verification"]
            assert plan["context"]["watch"]["event_id"] == viewed["event_id"]
            assert plan["context"]["evidence"]["segment_id"] == segment["id"]
            picked = saved["items"][0]["evidence"]
            assert picked["segment_id"] == segment["id"] and picked["context_term_overlap"]

        assert replay(request_ids[0])["items"][0]["start_ms"] == segments[0]["start_ms"]
        standalone = search(client, "workshop-standalone", EXPLICIT, source)
        assert [(item["video_id"], item["start_ms"]) for item in standalone["items"]][:1] == [
            ("D", 4000),
        ]
        switched = search(client, "workshop-switch", SWITCH_TOPIC, source)
        assert [item["video_id"] for item in switched["items"] if item.get("ad")] == ["B"]
        assert all(item.get("ad") for item in switched["items"])
        assert replay(switched["request_id"])["decision"]["query_plan"]["context"]["status"] == "standalone_query"
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = %s", (video_id,))
        with connect() as conn:
            index_catalog(conn)


def test_context_comparison_with_stub_and_timeout(client, monkeypatch):
    entry = stake_entry(client)
    assert send(client, watch(entry)).status_code == 204

    def rewrite(path, payload, **kwargs):
        assert path == "/rewrite"
        assert payload["query"] == WITH_LIMIT
        assert payload["title"] == "地钉操作特写"
        return {"query": "敲入地钉 固定帐篷", "version": "test-stub"}

    monkeypatch.setattr("short_video_platform.search.context.model_request", rewrite)
    monkeypatch.setenv("SEARCH_REWRITE_URL", "http://stub.invalid")
    for mode in ("off", "source", "rewrite"):
        monkeypatch.setenv("SEARCH_CONTEXT", mode)
        for label, query in (("follow-up", WITH_LIMIT), ("explicit", EXPLICIT), ("new-topic", SWITCH_TOPIC)):
            result = search(client, f"{mode}-{label}", query, entry)
            plan = replay(result["request_id"])["decision"]["query_plan"]
            assert plan["original"] == query
            expected_stake = label == "explicit" or (label == "follow-up" and mode != "off")
            if expected_stake:
                assert (result["items"][0]["video_id"], result["items"][0]["start_ms"]) == ("D", 4000)
            elif label == "new-topic":
                assert all(item.get("ad") for item in result["items"])
            else:
                assert result["items"] == []
            assert (plan["rewrite"] is not None) == (mode == "rewrite" and label == "follow-up")
            if label == "follow-up":
                assert plan["max_duration_ms"] == 180_000
            if plan["rewrite"]:
                assert plan["rewrite"] == {
                    "query": "敲入地钉 固定帐篷", "model": "test-stub", "status": "used",
                }
    switched = search(client, "explicit-topic-change", "刚才的地钉看完了，这个装备包多少钱", entry)
    assert all(item.get("ad") for item in switched["items"])
    assert replay(switched["request_id"])["decision"]["query_plan"]["context"]["status"] == "standalone_query"
    monkeypatch.delenv("SEARCH_REWRITE_URL")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    base = search(client, "no-rewriter", WITH_LIMIT, entry)
    status = replay(base["request_id"])["decision"]["query_plan"]["rewrite"]
    assert status == {"status": "fallback", "reason": "rewrite_not_configured"}


def test_bailian_rewrite_uses_watched_evidence_and_handles_empty_response(client, monkeypatch):
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "https://bailian.invalid/compatible-mode/v1")
    monkeypatch.setenv("SEARCH_REWRITE_TIMEOUT_SECONDS", "4")
    entry = stake_entry(client)
    assert send(client, watch(entry)).status_code == 204

    response = {"model": "qwen3.8-flash-served", "choices": [
        {"message": {"content": "Q45 敲入地钉 固定帐篷"}},
    ]}
    calls = []

    def complete(path, payload, *, timeout, url, headers):
        assert path == "/chat/completions"
        assert url == "https://bailian.invalid/compatible-mode/v1"
        assert headers == {"Authorization": "Bearer test-key"}
        assert timeout == 4
        assert payload["model"] == "qwen3.8-flash"
        assert payload["enable_thinking"] is False
        assert WITH_LIMIT in payload["messages"][1]["content"]
        assert "地钉操作特写" in payload["messages"][1]["content"]
        assert "敲入地钉" in payload["messages"][1]["content"]
        calls.append(payload)
        return response

    monkeypatch.setattr("short_video_platform.search.models.model_request", complete)
    result = search(client, "bailian-rewrite", WITH_LIMIT, entry)
    plan = replay(result["request_id"])["decision"]["query_plan"]
    assert plan["max_duration_ms"] == 180_000
    assert plan["rewrite"] == {
        "status": "used", "provider": "dashscope", "model": "dashscope/qwen3.8-flash",
        "served_model": "qwen3.8-flash-served", "query": "敲入地钉 固定帐篷",
    }
    assert plan["original"] == WITH_LIMIT
    assert plan["context"]["watch"]["event_id"]
    assert plan["context"]["evidence"]["transcript"] in plan["verification"]
    assert plan["retrieval"].endswith(plan["rewrite"]["query"])
    switched = search(client, "bailian-switch", "刚才的地钉看完了，这个装备包多少钱", entry)
    plan = replay(switched["request_id"])["decision"]["query_plan"]
    assert [item["video_id"] for item in switched["items"] if item.get("ad")] == ["B"]
    assert all(item.get("ad") for item in switched["items"])
    assert plan["rewrite"] is None
    assert plan["context"]["status"] == "standalone_query" and len(calls) == 1

    response["choices"].clear()
    fallback = search(client, "bailian-empty", WITH_LIMIT, entry)
    assert (fallback["items"][0]["video_id"], fallback["items"][0]["start_ms"]) == ("D", 4000)
    plan = replay(fallback["request_id"])["decision"]["query_plan"]
    assert plan["rewrite"] == {
        "status": "fallback", "reason": "invalid_rewrite_response",
        "provider": "dashscope", "model": "dashscope/qwen3.8-flash",
    }


@pytest.mark.parametrize("provider", ("local", "dashscope"))
def test_http_rewrite_timeout_preserves_verified_source_search(client, monkeypatch, provider):
    class SlowRewrite(BaseHTTPRequestHandler):
        def do_POST(self):
            sleep(0.2)
            self.send_error(408)

        def log_message(self, *args):
            pass

    entry = stake_entry(client)
    assert send(client, watch(entry)).status_code == 204
    with ThreadingHTTPServer(("127.0.0.1", 0), SlowRewrite) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
        monkeypatch.setenv("SEARCH_REWRITE_TIMEOUT_SECONDS", "0.03")
        url = f"http://127.0.0.1:{server.server_port}"
        expected_identity = {}
        if provider == "local":
            monkeypatch.setenv("SEARCH_REWRITE_URL", url)
        else:
            monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
            monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
            monkeypatch.setenv("DASHSCOPE_BASE_URL", url + "/compatible-mode/v1")
            expected_identity = {"provider": "dashscope", "model": "dashscope/qwen3.8-flash"}
        try:
            result = search(client, "real-timeout", WITH_LIMIT, entry)
        finally:
            server.shutdown()
            thread.join()
    assert result["items"][0]["start_ms"] == 4000
    plan = replay(result["request_id"])["decision"]["query_plan"]
    assert plan["rewrite"] == {**expected_identity, "status": "fallback", "reason": "model_timeout"}
    assert plan["max_duration_ms"] == 180_000


def test_rewriter_drops_invented_model_numbers_and_rejects_time_or_relaxed_limits():
    plan = prepare(WITH_LIMIT)
    context = {"title": "合金型号 Q45", "evidence": {"transcript": "敲入地钉", "action": "拉紧营绳"}}
    assert grounded_rewrite(plan, context, "型号 Q45 敲入地钉") == "敲入地钉"
    assert grounded_rewrite(plan, context, "型号 Q45 敲入地钉 42 秒") == ""
    assert grounded_rewrite(plan, context, "敲入地钉 五分钟以内") == ""


@pytest.mark.skipif(not os.environ.get("SEARCH_REAL_REWRITE_TEST_URL"), reason="optional local model")
def test_real_generator_side_by_side(client, monkeypatch):
    entry = stake_entry(client)
    assert send(client, watch(entry)).status_code == 204
    monkeypatch.setenv("SEARCH_REWRITE_URL", os.environ["SEARCH_REAL_REWRITE_TEST_URL"])
    monkeypatch.setenv("SEARCH_REWRITE_TIMEOUT_SECONDS", "4")
    for mode in ("off", "source", "rewrite"):
        monkeypatch.setenv("SEARCH_CONTEXT", mode)
        for label, query in (("follow-up", AMBIGUOUS), ("explicit", EXPLICIT), ("new-topic", SWITCH_TOPIC)):
            start = perf_counter()
            result = search(client, f"real-{mode}-{label}", query, entry)
            elapsed = round((perf_counter() - start) * 1000, 1)
            plan = replay(result["request_id"])["decision"]["query_plan"]
            seen = [(row["video_id"], row["start_ms"]) for row in result["items"] if not row.get("ad")]
            print(mode, label, elapsed, seen, plan["rewrite"])
            assert seen[:1] == ([("D", 4000)] if label == "explicit" or (
                label == "follow-up" and mode != "off"
            ) else [])
            if mode == "rewrite" and label == "follow-up":
                assert plan["rewrite"]["model"].startswith("Qwen/")
                assert plan["rewrite"]["status"] == "used"
            else:
                assert plan["rewrite"] is None


@pytest.mark.skipif(os.environ.get("SEARCH_TEST_BAILIAN") != "1", reason="optional live Bailian service")
def test_live_bailian_source_query_switch_and_deadline(client, monkeypatch):
    assert os.environ.get("DASHSCOPE_API_KEY")
    monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.setenv("SEARCH_REWRITE_TIMEOUT_SECONDS", "4")
    entry = stake_entry(client)
    watched = watch(entry, offset=-2)
    assert send(client, watched).status_code == 204

    started = perf_counter()
    followed = search(client, "live-followup", WITH_LIMIT, entry)
    elapsed_ms = round((perf_counter() - started) * 1000)
    snapshot = replay(followed["request_id"])["decision"]["query_plan"]
    print("Bailian", elapsed_ms, snapshot["rewrite"])
    assert (followed["items"][0]["video_id"], followed["items"][0]["start_ms"]) == ("D", 4000)
    assert snapshot["rewrite"]["status"] == "used"
    assert snapshot["rewrite"]["provider"] == "dashscope"
    assert snapshot["rewrite"]["model"] == "dashscope/qwen3.8-flash"
    assert snapshot["original"] == WITH_LIMIT and snapshot["max_duration_ms"] == 180_000
    assert snapshot["context"]["watch"]["event_id"] == watched["event_id"]

    switched = search(client, "live-switch", SWITCH_TOPIC, entry)
    switch_plan = replay(switched["request_id"])["decision"]["query_plan"]
    assert [item["video_id"] for item in switched["items"] if item.get("ad")] == ["B"]
    assert all(item.get("ad") for item in switched["items"]) and switch_plan["rewrite"] is None

    monkeypatch.setenv("SEARCH_REWRITE_TIMEOUT_SECONDS", "0.001")
    timed_out = search(client, "live-timeout", WITH_LIMIT, entry)
    timeout_plan = replay(timed_out["request_id"])["decision"]["query_plan"]
    assert timed_out["items"][0]["start_ms"] == 4000
    assert timeout_plan["rewrite"] == {
        "status": "fallback", "reason": "model_timeout",
        "provider": "dashscope", "model": "dashscope/qwen3.8-flash",
    }
    assert search(client, "live-followup", WITH_LIMIT, entry) == followed
    assert replay(followed["request_id"])["decision"]["query_plan"] == snapshot
