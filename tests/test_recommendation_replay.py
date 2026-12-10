from datetime import datetime, timedelta
import json
from math import ceil
from time import perf_counter
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.db import connect
from short_video_platform.recommendation import VERSION, candidate_pool
from short_video_platform.replay import replay
from short_video_platform.search import context
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_lists import post_list
from test_replay import database_now


@pytest.fixture
def feed_catalog(client, monkeypatch):
    name = "feed-eval-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    ids = {
        "rope": "new-rope-" + uuid4().hex,
        "box": "box-latch",
        "price": "gear-receipt",
        "unpriced": "gear-no-price",
        "missing": "missing-media",
        "hidden": "hidden-stake",
        "stale": "old-stake-copy",
    }
    fixtures = (
        ("rope", "不同地面怎么固定营绳", "D.mp4", True, "松土和硬地的营绳固定方法",
         "将营钉敲入地面，把拉绳挂上地钉并拉紧，固定帐篷的拉绳"),
        ("box", "收纳箱固定", "B.mp4", True, "用卡扣固定收纳箱", "固定扣具"),
        ("price", "露营装备售价对比", "C.mp4", True, "这套装备售价 199 元，组合装 219 元", ""),
        ("unpriced", "这套装备多少钱", "B.mp4", True, "介绍装备价格但没有公布售价", ""),
        ("missing", "用地钉固定营绳", "missing.mp4", True, "固定拉绳", "敲地钉"),
        ("hidden", "地钉固定教程", "D.mp4", False, "地钉固定", "挂营绳"),
        ("stale", "固定地钉样例", "D.mp4", True, "敲入地钉", "挂营绳"),
    )
    with connect() as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO videos
                (id, title, media_key, duration_ms, is_visible, description, segments)
            VALUES (%s, %s, %s, 15000, %s, %s, %s)
            """, [(ids[key], title, media, visible, text,
                    Jsonb([{"id": "action", "start_ms": 0, "end_ms": 14_000,
                            "text": text, "action": action}]))
                   for key, title, media, visible, text, action in fixtures])
    try:
        with connect() as conn:
            index_catalog(conn)
        with connect() as conn:
            conn.execute("UPDATE videos SET description = '普通营地记录' WHERE id = %s",
                         (ids["stale"],))
        yield ids
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (list(ids.values()),))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (name,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(name, None)


def submit(client, scene, key, **body):
    return post_list(client, scene, key, body).raise_for_status().json()


def offered_item(client, initial, video_id, query):
    item = next((item for item in initial["items"] if item["video_id"] == video_id), None)
    if item is not None:
        return item
    results = submit(client, "search", f"fixture-{video_id}", query=query)
    return next(item for item in results["items"] if item["video_id"] == video_id)


def stake_session(client, repeat):
    # The same source action and exact media chronology in each held-out variant.
    client.cookies.clear()
    initial = submit(client, "feed", "initial")
    stake = offered_item(client, initial, "D", "地钉怎么固定帐篷")
    before = datetime.fromisoformat(database_now()) - timedelta(minutes=1)
    records = [
        event(stake, "impression", occurred_at=before.isoformat()),
        event(stake, "watch", from_ms=4000, to_ms=14000,
              occurred_at=(before + timedelta(seconds=10)).isoformat()),
        event(stake, "seek", from_ms=14000, to_ms=4000,
              occurred_at=(before + timedelta(seconds=11)).isoformat()),
    ]
    if repeat:
        records.append(event(stake, "watch", from_ms=4000, to_ms=10000,
                             occurred_at=(before + timedelta(seconds=17)).isoformat()))
    assert send(client, *records).status_code == 204
    assert send(client, *records).status_code == 204
    return initial, stake, [row["event_id"] for row in records if row["type"] == "watch"]


def ordering(snapshot, fixed_ids, mode):
    candidates = snapshot["decision"]["candidates"]
    weights = {"base": {"base": 1}, "original": {"original": 1},
               "watch": {"watch": 1}, "combined": snapshot["decision"]["weights"]}[mode]
    return sorted(fixed_ids, key=lambda vid: (
        -sum(candidates[vid]["scores"][name] * weight for name, weight in weights.items()), vid,
    ))


def test_fixed_candidate_session_replays(client, feed_catalog, monkeypatch):
    ids = feed_catalog
    fixed = [ids[name] for name in ("rope", "box", "price")]
    model_calls = []

    def model_rewrite(path, payload, **options):
        model_calls.append(payload)
        return {"version": "fixture-rewrite-v1", "query": "地钉 固定 帐篷"}

    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.setenv("SEARCH_REWRITE_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(context, "model_request", model_rewrite)

    assessments = []
    snapshots = {}
    for case, repeat, original, acceptable in (
        ("drag-only", False, "刚才那个怎么固定", {ids["rope"], ids["box"]}),
        ("watch-and-fix", True, "刚才那个怎么固定", {ids["rope"]}),
        ("watch-and-price", True, "这套装备多少钱", {ids["price"]}),
    ):
        _, stake, expected_watches = stake_session(client, repeat)
        prior = submit(client, "search", "initial-question", query="刚才那个怎么固定",
                       source_entry_id=stake["entry_id"])
        search = prior if original == "刚才那个怎么固定" else submit(
            client, "search", "price-question", query=original, source_entry_id=stake["entry_id"],
        )
        assert replay(prior["request_id"])["decision"]["query_plan"]["rewrite"]["status"] == "used"
        before = perf_counter()
        calls_before = len(model_calls)
        feed = submit(client, "feed", "returned", source_request_id=search["request_id"])
        latency = (perf_counter() - before) * 1000
        saved = replay(feed["request_id"])
        assert len(model_calls) == calls_before
        assert submit(client, "feed", "returned", source_request_id=search["request_id"]) == feed
        assert replay(feed["request_id"]) == saved
        assert len(model_calls) == calls_before
        snapshots[case] = saved
        decision = saved["decision"]
        assert decision["source"]["request_id"] == search["request_id"]
        assert decision["source"]["original"] == original
        assert decision["source"]["current_video_id"] == "D"
        assert decision["version"] == VERSION
        assert decision["index"]["generation"]
        assert decision["feedback"]["seen_video_ids"] == ["D"]
        assert decision["feedback"]["visible_watch_event_ids"] == expected_watches
        [action] = decision["feedback"]["actions"]
        assert action["event_ids"] == expected_watches
        assert (action["covered_ms"], action["rewatch_ms"]) == (10_000, 6_000 if repeat else 0)
        assert decision["candidates"]["D"]["filter"] in {"already_exposed", "current_video"}
        assert decision["candidates"][ids["missing"]]["filter"] == "media_unavailable"
        assert decision["candidates"][ids["hidden"]]["filter"] == "hidden"
        assert any(hit["filter"] == "stale_version" for hits in decision["channels"].values()
                   for hit in hits if hit["video_id"] == ids["stale"])
        assert decision["candidates"]["C"]["filter"] not in {"already_exposed", "current_video"}
        assert "watch" in decision["candidates"][ids["rope"]]["sources"]
        if case == "watch-and-price":
            assert decision["source"]["rewrite"] is None
            assert decision["channels"]["rewrite"] == []
            assert decision["feedback"]["referenced_visible_watch_event_ids"] == []
            price_evidence = decision["candidates"][ids["price"]]["original_evidence"]
            assert "199 元" in price_evidence["text"]
            assert decision["candidates"][ids["unpriced"]]["scores"]["original"] == 0
        else:
            assert decision["source"]["rewrite"]["status"] == "used"
            assert decision["source"]["rewrite_watch_event_id"] in expected_watches
            assert set(decision["feedback"]["referenced_visible_watch_event_ids"]) == set(expected_watches)

        ablations = {mode: ordering(saved, fixed, mode) for mode in ("base", "original", "watch", "combined")}
        natural = decision["natural_order"]
        assessments.append({
            "case": case, "request_id": feed["request_id"], "fixed_candidate_orders": ablations,
            "covered_ms": action["covered_ms"], "rewatch_ms": action["rewatch_ms"],
            "contributions": {vid: decision["candidates"][vid]["contributions"] for vid in fixed},
            "accepted_video_ids": sorted(acceptable), "natural_queue": natural,
            "hit_at_3": bool(acceptable.intersection(natural[:3])),
            "top_1": natural[0] in acceptable, "feed_ms": round(latency, 2),
        })
        assert natural[0] in acceptable
        assert all(item["video_id"] != "D" for item in feed["items"])

    drag, fix, price = [snapshots[case] for case in ("drag-only", "watch-and-fix", "watch-and-price")]
    assert ordering(fix, fixed, "original")[0] == ids["box"]
    assert ordering(fix, fixed, "watch")[0] == ids["rope"]
    assert ordering(fix, fixed, "combined")[0] == ids["rope"]
    assert ordering(price, fixed, "combined")[0] == ids["price"]
    assert (fix["decision"]["candidates"][ids["rope"]]["scores"]["watch"] >
            drag["decision"]["candidates"][ids["rope"]]["scores"]["watch"])
    assert (fix["decision"]["candidates"][ids["rope"]]["scores"]["watch"] ==
            price["decision"]["candidates"][ids["rope"]]["scores"]["watch"])

    latencies = sorted(row["feed_ms"] for row in assessments)
    print(json.dumps({
        "evaluation_groups": 1, "sessions": len(assessments), "k": 3,
        "hit_at_k": sum(row["hit_at_3"] for row in assessments),
        "top_1": sum(row["top_1"] for row in assessments),
        "feed_p95_ms": latencies[ceil(0.95 * len(latencies)) - 1], "cases": assessments,
    }, ensure_ascii=False))


def test_empty_search_can_use_watch_without_rewriting_scores(client, feed_catalog, monkeypatch):
    initial, stake, _ = stake_session(client, repeat=True)
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    empty = submit(client, "search", "empty", query="木星潮汐余震", source_entry_id=stake["entry_id"])
    assert empty["items"] == []
    fed = submit(client, "feed", "empty-return", source_request_id=empty["request_id"])
    replayed = replay(fed["request_id"])["decision"]
    assert replayed["source"]["original"] == "木星潮汐余震"
    assert replayed["natural_order"][0] == feed_catalog["rope"]
    assert replayed["candidates"][feed_catalog["rope"]]["scores"]["original"] == 0.0

    query = "刚才那个怎么固定"
    plain = submit(client, "search", "plain", query=query, source_entry_id=stake["entry_id"])
    monkeypatch.setenv("SEARCH_CONTEXT", "rewrite")
    monkeypatch.setenv("SEARCH_REWRITE_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(context, "model_request", lambda *args, **kwargs: {
        "version": "fixture-rewrite-v1", "query": "地钉 固定 帐篷",
    })
    expanded = submit(client, "search", "expanded", query=query, source_entry_id=stake["entry_id"])
    ordinary = submit(client, "feed", "plain-return", source_request_id=plain["request_id"])
    augmented = submit(client, "feed", "expanded-return", source_request_id=expanded["request_id"])
    without, with_rewrite = [replay(result["request_id"])["decision"] for result in (ordinary, augmented)]
    assert not without["channels"]["rewrite"] and with_rewrite["channels"]["rewrite"]
    for key in without["candidates"].keys() & with_rewrite["candidates"].keys():
        left, right = without["candidates"][key], with_rewrite["candidates"][key]
        if "scores" in left and "scores" in right:
            assert left["scores"] == right["scores"] and left["total"] == right["total"]

    comparison = offered_item(client, initial, "C", "高低外帐搭法对比")
    assert "C" not in with_rewrite["feedback"]["seen_video_ids"]
    assert with_rewrite["candidates"]["C"]["sources"]
    assert send(client, event(comparison, "impression")).status_code == 204
    repeated = submit(client, "feed", "expanded-after-exposure", source_request_id=expanded["request_id"])
    assert all(item["video_id"] != "C" for item in repeated["items"])
    exclusion = replay(repeated["request_id"])["decision"]["candidates"]["C"]
    assert exclusion["filter"] == "already_exposed"


def test_rewrite_candidate_uses_the_existing_budget():
    hits = {
        "original": [{"video_id": "fixed", "filter": None}],
        "watch": [{"video_id": "rope", "filter": None}],
        "rewrite": [{"video_id": "stale", "filter": "stale_version"},
                    {"video_id": "extra", "filter": None}],
    }
    base = ["fixed", "rope", "baseline"]
    assert candidate_pool({**hits, "rewrite": []}, base, limit=3) == ["fixed", "rope", "baseline"]
    assert candidate_pool(hits, base, limit=3) == ["fixed", "rope", "extra"]
