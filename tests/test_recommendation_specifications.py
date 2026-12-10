from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest

from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_events import event, send
from test_recommendation_replay import submit
from test_replay import database_now


REFERENCE = "刚才那款能抗几级风"
EXPLICIT = "雪谷帐篷能抗几级风"


@pytest.fixture
def spec_videos(client, monkeypatch):
    namespace = "feed-specifications-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", namespace)
    monkeypatch.setenv("SEARCH_CONTEXT", "source")
    catalog = {
        "origin": ("独立规格示范", "雪谷帐篷防风等级为五级。", 4000),
        "second": ("雪谷帐篷实测", "雪谷帐篷可抗五级风。", 5000),
        "question": ("露营实测提问", "雪谷帐篷防风等级为五级吗？尚未公布。", 5000),
        "title": ("白岭帐篷可抗九级风", "展示包装外观。", 5000),
        "ambiguous": ("双款露营装备", "雪谷帐篷可抗五级风。北峰帐篷可抗六级风。", 4000),
        "north": ("北峰款规格示范", "北峰帐篷防风等级为六级。", 4000),
    }
    ids = {name: f"feed-spec-{name}" for name in catalog}
    with connect() as conn, conn.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO videos (id, title, media_key, duration_ms, segments)
            VALUES (%s, %s, 'D.mp4', 18000, %s)
            """, [(ids[name], title, Jsonb([{
                "id": name, "start_ms": start, "end_ms": 15000, "text": text,
            }])) for name, (title, text, start) in catalog.items()])
    try:
        with connect() as conn:
            index_catalog(conn)
        yield ids
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s::text[])", (list(ids.values()),))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (namespace,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(namespace, None)


def watch(client, entry):
    watched = event(entry, "watch", from_ms=4000, to_ms=9000, occurred_at=database_now())
    assert send(client, watched).status_code == 204
    return watched["event_id"]


def find(client, title, video_id):
    source = submit(client, "search", uuid4().hex, query=title)
    return next(item for item in source["items"] if item["video_id"] == video_id)


def search_and_feed(client, query, entry=None):
    body = {"query": query, **({"source_entry_id": entry["entry_id"]} if entry else {})}
    search = submit(client, "search", uuid4().hex, **body)
    feed = submit(client, "feed", uuid4().hex, source_request_id=search["request_id"])
    return replay(search["request_id"]), replay(feed["request_id"])


def test_referenced_specification_ranks_verified_clip_before_question(client, spec_videos):
    entry = find(client, "独立规格示范", spec_videos["origin"])
    event_id = watch(client, entry)
    decisions = []
    for query in (REFERENCE, EXPLICIT):
        search, feed = search_and_feed(client, query, entry)
        plan = search["decision"]["query_plan"]
        assert plan["specification_subject"] == "雪谷帐篷"
        assert (spec_videos["second"], 5000) in [
            (item["video_id"], item["start_ms"]) for item in search["items"]
        ]
        assert spec_videos["question"] not in [item["video_id"] for item in search["items"]]
        decision = feed["decision"]
        candidate = decision["candidates"][spec_videos["second"]]
        question = decision["candidates"][spec_videos["question"]]
        print(f"{query} original={candidate['scores']['original']} watch={candidate['scores']['watch']} "
              f"question_watch={question['scores']['watch']} order={decision['natural_order']}")
        decisions.append((decision, candidate, question))
    for decision, candidate, question in decisions:
        assert candidate["scores"]["original"] > 0
        assert question["scores"]["original"] == 0
        order = decision["natural_order"]
        assert order.index(spec_videos["second"]) < order.index(spec_videos["question"])
        proof = candidate["original_evidence"]["specifications"]["wind_rating"]
        assert (proof["subject"], proof["value"], proof["unit"], proof["text"]) == (
            "雪谷帐篷", 5, "级", "雪谷帐篷可抗五级风",
        )
        assert proof["field"] == "transcript"
        assert candidate["original_evidence"]["segment_id"] == "second"
        assert candidate["original_evidence"]["start_ms"] == 5000
    referenced, explicit = decisions[0][0], decisions[1][0]
    assert referenced["source"]["specification_subject"] == explicit["source"]["specification_subject"] == "雪谷帐篷"
    assert referenced["source"]["specification_subject_watch_event_id"] == event_id
    assert explicit["source"]["specification_subject_watch_event_id"] is None
    assert decisions[0][1]["scores"]["watch"] == decisions[1][1]["scores"]["watch"]
    assert decisions[0][2]["scores"]["watch"] == decisions[1][2]["scores"]["watch"]


def test_title_only_specification_has_no_feed_fact_score(client, spec_videos):
    search, feed = search_and_feed(client, "白岭帐篷能抗几级风")
    assert search["items"] == []
    candidate = feed["decision"]["candidates"][spec_videos["title"]]
    assert candidate["scores"]["original"] == 0
    assert candidate["original_evidence"] is None


def test_later_watch_does_not_reassign_old_search_subject(client, spec_videos):
    origin = find(client, "独立规格示范", spec_videos["origin"])
    origin_watch = watch(client, origin)
    search, before = search_and_feed(client, REFERENCE, origin)
    north = find(client, "北峰款规格示范", spec_videos["north"])
    north_watch = watch(client, north)

    key = uuid4().hex
    feed = submit(client, "feed", key, source_request_id=search["request_id"])
    assert submit(client, "feed", key, source_request_id=search["request_id"]) == feed
    decision = replay(feed["request_id"])["decision"]
    assert north_watch in decision["feedback"]["visible_watch_event_ids"]
    assert decision["source"]["specification_subject"] == "雪谷帐篷"
    assert decision["source"]["specification_subject_watch_event_id"] == origin_watch
    clip = spec_videos["second"]
    before_clip = before["decision"]["candidates"][clip]
    assert decision["candidates"][clip]["original_evidence"] == before_clip["original_evidence"]
    assert decision["candidates"][spec_videos["north"]]["scores"]["original"] == 0
    assert replay(search["request_id"])["decision"] == search["decision"]
    assert replay(before["request_id"])["decision"] == before["decision"]

    new_search, new_feed = search_and_feed(client, REFERENCE, north)
    assert new_search["decision"]["query_plan"]["specification_subject"] == "北峰帐篷"
    assert new_feed["decision"]["source"]["specification_subject_watch_event_id"] == north_watch


def test_ambiguous_search_stays_unresolved_after_a_confirmed_watch(client, spec_videos):
    ambiguous = find(client, "双款露营装备", spec_videos["ambiguous"])
    watch(client, ambiguous)
    search, _ = search_and_feed(client, REFERENCE, ambiguous)
    assert search["decision"]["query_plan"]["specification_subject"] is None
    assert search["items"] == []

    origin = find(client, "独立规格示范", spec_videos["origin"])
    late_watch = watch(client, origin)
    feed = submit(client, "feed", uuid4().hex, source_request_id=search["request_id"])
    decision = replay(feed["request_id"])["decision"]
    assert late_watch in decision["feedback"]["visible_watch_event_ids"]
    assert decision["source"]["specification_subject"] is None
    scored = [candidate for candidate in decision["candidates"].values() if "scores" in candidate]
    assert scored and all(candidate["scores"]["original"] == 0 for candidate in scored)


@pytest.mark.parametrize("query, expected", [(REFERENCE, None), (EXPLICIT, "雪谷帐篷")])
def test_legacy_search_only_uses_an_explicit_specification_subject(client, spec_videos, query, expected):
    origin = find(client, "独立规格示范", spec_videos["origin"])
    watch(client, origin)
    search, _ = search_and_feed(client, query, origin)
    request_id = search["request_id"]
    with connect() as conn:
        conn.execute("""
            UPDATE result_lists SET decision = decision #- '{query_plan,specification_subject}' WHERE id = %s
            """, (request_id,))
    feed = submit(client, "feed", uuid4().hex, source_request_id=request_id)
    decision = replay(feed["request_id"])["decision"]
    assert decision["source"]["specification_subject"] == expected
    candidate = decision["candidates"][spec_videos["second"]]
    assert bool(candidate["original_evidence"]) == bool(expected)
    assert (candidate["scores"]["original"] > 0) == bool(expected)


@pytest.mark.parametrize("unavailable", ["new_version", "media_missing"])
def test_unavailable_anchor_cannot_substantiate_a_frozen_reference(client, spec_videos, unavailable):
    media = media_dir() / f"feed-spec-{uuid4().hex}.mp4"
    origin_id = spec_videos["origin"]
    try:
        if unavailable == "media_missing":
            media.hardlink_to(media_dir() / "D.mp4")
            with connect() as conn:
                conn.execute("UPDATE videos SET media_key = %s WHERE id = %s", (media.name, origin_id))
                index_catalog(conn)
        origin = find(client, "独立规格示范", origin_id)
        watch(client, origin)
        search, before = search_and_feed(client, REFERENCE, origin)
        clip = spec_videos["second"]
        assert before["decision"]["candidates"][clip]["scores"]["original"] > 0

        if unavailable == "media_missing":
            media.unlink()
        else:
            with connect() as conn:
                conn.execute("UPDATE videos SET description = '新版本' WHERE id = %s", (origin_id,))

        feed = submit(client, "feed", uuid4().hex, source_request_id=search["request_id"])
        decision = replay(feed["request_id"])["decision"]
        assert decision["source"]["search_specification_subject"] == "雪谷帐篷"
        assert decision["source"]["specification_subject"] is None
        assert decision["candidates"][clip]["original_evidence"] is None
        assert decision["candidates"][clip]["scores"]["original"] == 0
        assert replay(before["request_id"])["decision"] == before["decision"]
    finally:
        media.unlink(missing_ok=True)


def test_candidate_must_still_supply_its_own_evidence(client, spec_videos):
    origin = find(client, "独立规格示范", spec_videos["origin"])
    watch(client, origin)
    search, before = search_and_feed(client, REFERENCE, origin)
    clip = spec_videos["second"]
    assert before["decision"]["candidates"][clip]["original_evidence"]["start_ms"] == 5000

    with connect() as conn:
        conn.execute("UPDATE videos SET segments = '[]' WHERE id = %s", (clip,))
        index_catalog(conn)

    feed = submit(client, "feed", uuid4().hex, source_request_id=search["request_id"])
    decision = replay(feed["request_id"])["decision"]
    assert decision["source"]["specification_subject"] == "雪谷帐篷"
    assert decision["candidates"][clip]["original_evidence"] is None
    assert decision["candidates"][clip]["scores"]["original"] == 0
    assert replay(before["request_id"])["decision"] == before["decision"]
