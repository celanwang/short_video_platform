"""Run with pytest -s to print repeatable local /feed measurements."""

from collections import defaultdict
import json
from math import ceil
import os
from statistics import median
from time import perf_counter
from uuid import uuid4

from short_video_platform import lists, recommendation
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_recommendation_replay import submit


def test_feed_latency_and_snapshot_growth(client, monkeypatch):
    name = "feed-scale-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    monkeypatch.setenv("SEARCH_CONTEXT", "off")
    measured = defaultdict(float)

    def measure(module, method, label=None):
        original = getattr(module, method)

        def call(*args, **kwargs):
            start = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                measured[label or method] += (perf_counter() - start) * 1000

        monkeypatch.setattr(module, method, call)

    measure(lists, "recommend")
    measure(lists, "save_list")
    for method in ("confirmed_feedback", "eligible_catalog", "retrieve_channels", "score_candidate",
                   "cold_start_pool"):
        if hasattr(recommendation, method):
            measure(recommendation, method)

    sample_count = 20
    prefix = f"scale-{uuid4().hex[:8]}"
    new_ids = [f"{prefix}-{number:04}" for number in range(256)]
    media = media_dir()
    media_paths = [media / f"{vid}.mp4" for vid in new_ids]
    results = []
    try:
        for tier in ("seed", "expanded"):
            if tier == "expanded":
                topics = ("天文望远镜调焦", "海边潮汐记录", "城市骑行", "咖啡器具清洁",
                          "团体合唱排练", "春季播种", "机械键盘组装", "露营路线地图")
                # Distinct paths exercise the catalog checks without copying 256 clips.
                for fixture in media_paths:
                    os.link(media / "C.mp4", fixture)
                with connect() as conn, conn.cursor() as cursor:
                    cursor.executemany("""
                        INSERT INTO videos (id, title, media_key, duration_ms, description)
                        VALUES (%s, %s, %s, 22000, %s)
                        """, [(vid, f"{topics[i % len(topics)]}第{i}期",
                                media_paths[i].name,
                                topics[i % len(topics)] + "，介绍准备清单、注意事项和使用步骤")
                               for i, vid in enumerate(new_ids)])
            with connect() as conn:
                index_catalog(conn)
                catalog_size = conn.execute("SELECT count(*) AS n FROM videos").fetchone()["n"]
            client.cookies.clear()
            initial = submit(client, "feed", f"{tier}-origin")
            origin = next(item for item in initial["items"] if item["video_id"] == "A")
            assert send(client, event(origin, "watch", from_ms=35000, to_ms=48000)).status_code == 204
            search = submit(client, "search", f"{tier}-search", query="雨天怎么搭外帐",
                            source_entry_id=origin["entry_id"])
            watched_session = dict(client.cookies)

            for mode, body in (("cold", {}), ("watch", {"source_request_id": search["request_id"]})):
                client.cookies.clear()
                if mode == "watch":
                    client.cookies.update(watched_session)
                samples, snapshot_ids = [], []
                for run in range(sample_count + 3):
                    measured.clear()
                    start = perf_counter()
                    response = submit(client, "feed", f"{tier}-{mode}-{run}", **body)
                    elapsed = (perf_counter() - start) * 1000
                    if run >= 3:
                        samples.append({**measured, "http": elapsed})
                        snapshot_ids.append(response["request_id"])
                with connect() as conn:
                    sizes = conn.execute("""
                        SELECT octet_length(decision::text) + octet_length(items::text) AS logical,
                               pg_column_size(decision) + pg_column_size(items) AS stored
                        FROM result_lists WHERE id = ANY(%s::text[])
                        """, (snapshot_ids,)).fetchall()
                assert len(sizes) == sample_count
                results.append({
                    "catalog": catalog_size, "mode": mode, "samples": sample_count,
                    "http_p95_ms": round(sorted(row["http"] for row in samples)[ceil(.95 * sample_count)-1], 2),
                    "median_ms": {label: round(median(row.get(label, 0) for row in samples), 2)
                                  for label in samples[0]},
                    "snapshot_json_bytes": int(median(row["logical"] for row in sizes)),
                    "snapshot_stored_bytes": int(median(row["stored"] for row in sizes)),
                })
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (new_ids,))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (name,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(name, None)
        for fixture in media_paths:
            fixture.unlink(missing_ok=True)

    print("FEED_SCALING " + json.dumps(results, ensure_ascii=False))
