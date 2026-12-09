from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import httpx

from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay
from short_video_platform.search.vespa_client import Vespa
from test_lists import post_list


ACTION = "雨天怎么先搭外帐"
WHOLE = "完整的雨天搭帐教程"
WIND = "这款帐篷能扛几级风"


def test_search_freezes_evidence_and_distinguishes_index_failure(client, monkeypatch):
    original = post_list(client, "search", "action", {"query": ACTION}).raise_for_status().json()
    assert [(item["video_id"], item["start_ms"]) for item in original["items"]] == [("A", 35_000)]
    decision = replay(original["request_id"])
    evidence = decision["items"][0]["evidence"]
    assert (evidence["start_ms"], evidence["end_ms"]) == (35_000, 48_000)
    assert evidence["fields"]["transcript"]
    assert decision["items"][0]["content_version"] > 0
    assert decision["decision"]["index"]["generation"]
    whole = post_list(client, "search", "whole", {"query": WHOLE}).raise_for_status().json()
    assert whole["items"][0]["video_id"] == "A" and whole["items"][0]["start_ms"] == 0
    none = post_list(client, "search", "no-answer", {"query": WIND}).raise_for_status().json()
    assert none["items"] == []
    assert replay(none["request_id"])["decision"]["status"] == "no_answer"
    duration = post_list(client, "search", "duration", {"query": ACTION + "，少于一分钟"})
    assert duration.raise_for_status().json()["items"] == []
    params = replay(duration.json()["request_id"])["decision"]["query_plan"]
    assert params["max_duration_ms"] == 59_999

    with monkeypatch.context() as patch:
        patch.setenv("VESPA_URL", "http://127.0.0.1:1")
        failed = post_list(client, "search", "can-retry", {"query": ACTION})
        assert failed.status_code == 503
        assert failed.headers["Retry-After"] == "1"
        detail = failed.json()["detail"]
        assert detail["code"] == "search_unavailable"
        assert replay(detail["request_id"])["decision"]["status"] == "index_unavailable"
        assert post_list(client, "search", "action", {"query": ACTION}).json() == original
    recovered = post_list(client, "search", "can-retry", {"query": ACTION}).raise_for_status().json()
    assert recovered["items"][0]["start_ms"] == 35_000


def test_concurrent_search_uses_one_retrieval(client, monkeypatch):
    client.get("/").raise_for_status()
    cookie = client.cookies[COOKIE]
    barrier, lock = Barrier(8), Lock()
    searched, calls = Vespa.search, []

    def track(vespa, *args, **kwargs):
        with lock:
            calls.append(args)
        return searched(vespa, *args, **kwargs)

    monkeypatch.setattr(Vespa, "search", track)

    def send(_):
        with httpx.Client(base_url=client.base_url, cookies={COOKIE: cookie}) as same_session:
            barrier.wait(timeout=5)
            return post_list(same_session, "search", "parallel", {"query": ACTION}).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(send, range(8)))
    assert results == [results[0]] * 8
    assert len(calls) == 1
