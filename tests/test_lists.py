from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx

from short_video_platform.db import connect
from short_video_platform.identity import COOKIE
from short_video_platform.replay import replay

QUERY = "雨天怎么搭外帐"


def post_list(client, scene, key, body):
    return client.post(f"/{scene}", headers={"Idempotency-Key": key}, json=body)


def test_search_contract_and_source_session(client):
    assert client.post("/feed", json={}).status_code == 422
    initial = post_list(client, "feed", "same-key", {}).raise_for_status().json()
    assert [item["video_id"] for item in initial["items"]] == ["A", "B", "C", "D"]
    assert all("ad" not in item for item in initial["items"])
    source = initial["items"][0]["entry_id"]
    assert source == f"{initial['request_id']}:1"
    body = {"query": QUERY, "source_entry_id": source}
    search = post_list(client, "search", "same-key", body).raise_for_status().json()
    assert search["items"] == [{
        "video_id": "A",
        "entry_id": f"{search['request_id']}:1",
        "title": "雨天先搭外帐",
        "play_url": "/media/A.mp4",
        "start_ms": 35_000,
    }]
    assert post_list(client, "search", "same-key", body).json() == search
    assert post_list(client, "search", "same-key", {"query": "changed"}).status_code == 409
    assert post_list(client, "search", "no-matches", {"query": "desk"}).json()["items"] == []
    assert post_list(client, "feed", "same-key", {
        "source_request_id": search["request_id"],
    }).status_code == 409
    assert post_list(client, "feed", "bad-scene", {
        "source_request_id": initial["request_id"],
    }).status_code == 422
    with httpx.Client(base_url=str(client.base_url)) as other:
        assert post_list(other, "search", "bad-source", body).status_code == 404
        assert post_list(other, "feed", "from-other", {
            "source_request_id": search["request_id"],
        }).status_code == 404

    with connect() as conn:
        saved = conn.execute("SELECT * FROM result_lists WHERE id = %s",
                             (search["request_id"],)).fetchone()
    assert saved["source_entry_id"] == source
    assert saved["items"][0]["duration_ms"] == 60_000


def test_concurrent_idempotent_search_freezes_ad_token_and_order(client):
    assert client.get("/").status_code == 200
    cookie = client.cookies[COOKIE]
    barrier = Barrier(8)

    def request(_):
        with httpx.Client(base_url=str(client.base_url), cookies={COOKIE: cookie}) as same_session:
            barrier.wait(timeout=5)
            return post_list(same_session, "search", "parallel", {"query": "装备包多少钱"}).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(request, range(8)))
    assert all(reply == replies[0] for reply in replies)
    assert len(replies[0]["items"][0]["ad"]["token"]) == 64
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM result_lists WHERE session_id = %s AND idempotency_key = 'parallel'",
            (cookie.split(".")[0],),
        ).fetchall()
    assert rows == [{"id": replies[0]["request_id"]}]


def test_feed_keeps_natural_candidates_when_vespa_is_unavailable(client, monkeypatch):
    initial = post_list(client, "feed", "first", {}).raise_for_status().json()
    search = post_list(client, "search", "query", {
        "query": QUERY, "source_entry_id": initial["items"][0]["entry_id"],
    }).raise_for_status().json()

    monkeypatch.setenv("VESPA_URL", "http://127.0.0.1:1")
    fresh = post_list(client, "feed", "return", {
        "source_request_id": search["request_id"],
    }).raise_for_status().json()
    assert fresh["items"]
    assert all(item["video_id"] != "A" for item in fresh["items"])
    decision = replay(fresh["request_id"])["decision"]
    assert "index" in decision["channel_failures"]
    assert all(decision["candidates"][vid]["sources"] == ["base"] for vid in decision["natural_order"])
