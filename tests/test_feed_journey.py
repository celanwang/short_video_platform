import json
from uuid import uuid4

from psycopg.types.json import Jsonb
import pytest
from playwright.sync_api import expect

from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.fixtures import generate_video
from short_video_platform.replay import replay
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_browser import (
    drag_to, first_presented_frame, initial_feed, open_search, return_to_feed, wait_position, wait_rows,
)
from test_events import stored_events
from test_feed_browser import continuation, expect_entry, reach_tail
from test_feed_pagination import extra_feed_videos, video_ids


ROPE = "journey-rope"
LOCK = "journey-slide-lock"
SAFETY = "journey-stake-safety"
ROPE_ACTION = "营绳收紧，滑扣回穿，锁住张力"


@pytest.fixture
def journey_catalog(base_url, monkeypatch):
    name = "feed-journey-" + uuid4().hex
    monkeypatch.setenv("SEARCH_NAMESPACE", name)
    rows = (
        ("journey-stake-gravel", "地钉固定：碎石", "D", "GRAVEL ANCHOR", []),
        ("journey-stake-sand", "地钉固定：沙地", "D", "SAND ANCHOR", []),
        ("journey-stake-soft", "地钉固定：松土", "D", "SOFT SOIL ANCHOR", []),
        (ROPE, "地钉 固定 营绳收紧练习", "R", "GUYLINE PRACTICE", [ROPE_ACTION]),
        (LOCK, "滑扣回穿锁定张力", "R", "SLIDING BUCKLE", [ROPE_ACTION]),
        (SAFETY, "地钉 风向安全巡查", "D", "WIND SAFETY", []),
        ("journey-drain", "高处选址观察", "C", "DRAINAGE CHECK", []),
        ("journey-pack", "营具收纳步骤", "B", "PACKING CAMP", []),
    )
    try:
        with connect() as conn:
            for video_id, title, graphic, heading, segments in rows:
                key = f"{name}-{video_id}.mp4"
                generate_video(graphic, key, 18000, heading=heading)
                conn.execute("""
                    INSERT INTO videos (id, title, duration_ms, media_key, segments)
                    VALUES (%s, %s, 18000, %s, %s)
                    """, (video_id, title, key, Jsonb([{
                        "id": "guyline", "start_ms": 4000, "end_ms": 14000, "action": action,
                    } for action in segments])))
        with connect() as conn:
            index_catalog(conn)
        yield
    finally:
        with connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ANY(%s)", ([row[0] for row in rows],))
            conn.execute("DELETE FROM search_indexes WHERE namespace = %s", (name,))
        with Vespa(timeout=10) as vespa:
            vespa.remove_inactive(name, None)
        for path in media_dir().glob(f"{name}-*.mp4"):
            path.unlink()


def wait_exposure(page, item):
    request_id, position = item["entry_id"].split(":")
    wait_rows(page, request_id, lambda rows: any(
        row["type"] == "impression" and row["position"] == int(position) for row in rows
    ))


def open_next_page(page, previous):
    parent = previous["request_id"]
    with page.expect_response(lambda r: r.ok and continuation(r.request) == parent) as following:
        page.locator("#next").click()
    response = following.value.json()
    if response["items"]:
        expect_entry(page, response["items"][0])
    return response, following.value.request.headers["idempotency-key"]


def run_journey(page, url, rewatch):
    initial = initial_feed(page, url)
    current = initial["items"][0]
    assert current["video_id"] == "A"
    wait_exposure(page, current)
    position = page.locator("video").evaluate("v => v.currentTime")
    search = open_search(page, "地钉怎么固定")
    item = search["items"][0]
    assert (item["video_id"], item["start_ms"]) == ("D", 4000)
    first_presented_frame(page, page.get_by_role("button", name="地钉操作特写 0:04"), 3933, 4133)
    wait_exposure(page, item)
    returned = return_to_feed(page, search)
    expect_entry(page, current)
    wait_position(page, position - 0.3, position + 0.85)
    assert "D" not in video_ids(returned)
    assert returned["items"][-1]["video_id"] == ROPE, video_ids(returned)

    for tile in returned["items"]:
        page.locator("#next").click()
        expect_entry(page, tile)
        wait_exposure(page, tile)

    rope = returned["items"][-1]
    if rewatch:
        page.locator("video").evaluate("v => { v.playbackRate = 4; }")
        wait_position(page, 14, 14.5)
        page.get_by_role("button", name="暂停").click()
        drag_to(page, 4)
        wait_position(page, 3.85, 4.15)
        page.get_by_role("button", name="播放").click()
        wait_position(page, 10, 10.5)
    else:
        assert page.locator("video").evaluate("v => v.currentTime") < 4

    following, key = open_next_page(page, returned)
    saved = replay(following["request_id"])
    assert saved["source_request_id"] == search["request_id"]
    assert saved["previous_feed_request_id"] == returned["request_id"]
    feedback = saved["decision"]["feedback"]
    rope_actions = [action for action in feedback["actions"] if action["entry_id"] == rope["entry_id"]]
    covered, repeated = 0, 0
    if rewatch:
        [action] = rope_actions
        covered, repeated = action["covered_ms"], action["rewatch_ms"]
        assert covered == 10000 and 5750 <= repeated <= 6600
        assert len(action["event_ids"]) >= 2
        assert set(action["event_ids"]) <= set(feedback["visible_watch_event_ids"])
        assert set(action["event_ids"]) <= {row["id"] for row in stored_events(returned["request_id"])}
    else:
        assert not rope_actions

    active = {current["video_id"], item["video_id"], *video_ids(returned)}
    pages = [video_ids(initial), video_ids(returned), video_ids(following)]
    if rewatch:
        previous = returned
        keys = set()
        while following["items"]:
            following_saved = replay(following["request_id"])
            assert active <= set(following_saved["decision"]["feedback"]["seen_video_ids"])
            assert not active.intersection(video_ids(following))
            active.update(video_ids(following))
            keys.add(key)
            for i, tile in enumerate(following["items"]):
                if i:
                    page.locator("#next").click()
                expect_entry(page, tile)
                wait_exposure(page, tile)
            assert following_saved["previous_feed_request_id"] == previous["request_id"]
            assert following_saved["source_request_id"] == search["request_id"]
            previous = following
            following, key = open_next_page(page, previous)
            pages.append(video_ids(following))
        assert len(keys | {key}) == 3
        assert len(active) == 12
        assert replay(following["request_id"])["previous_feed_request_id"] == previous["request_id"]
        expect(page.locator("#next")).to_be_disabled()

    assert {row["position"] for row in stored_events(initial["request_id"]) if row["type"] == "impression"} == {1}
    return saved, {"pages": pages, "covered_ms": covered, "rewatch_ms": repeated,
                   "watch_event_ids": rope_actions[0]["event_ids"] if rope_actions else []}


def test_feed_journey_next_page_uses_new_chromium_watch_on_fixed_candidates(base_url, browser, page, journey_catalog):
    no_watch, control = run_journey(page, base_url, rewatch=False)
    with_feedback = browser.new_page(viewport={"width": 1180, "height": 860})
    try:
        watched, treatment = run_journey(with_feedback, base_url, rewatch=True)
    finally:
        with_feedback.context.close()

    def scored(decision):
        return {vid: row["scores"] for vid, row in decision["candidates"].items() if "scores" in row}

    before, after = no_watch["decision"], watched["decision"]
    before_scores, after_scores = scored(before), scored(after)
    assert before_scores.keys() == after_scores.keys()
    assert before["natural_order"][0] == SAFETY and after["natural_order"][0] == LOCK
    assert control["pages"][2][0] == SAFETY and treatment["pages"][2][0] == LOCK
    assert before_scores[LOCK]["watch"] == 0 < after_scores[LOCK]["watch"]
    assert before_scores[LOCK]["original"] == after_scores[LOCK]["original"]
    assert before_scores[SAFETY]["original"] == after_scores[SAFETY]["original"]
    assert after["candidates"][LOCK]["watch_evidence"]["segment_id"] == "guyline"
    for saved, report, scores in ((no_watch, control, before_scores), (watched, treatment, after_scores)):
        print(json.dumps({**report, "request_id": saved["request_id"],
                          "previous_feed_request_id": saved["previous_feed_request_id"],
                          "source_request_id": saved["source_request_id"], "candidate_ids": sorted(scores),
                          "scores": {vid: scores[vid] for vid in (SAFETY, LOCK)}}, ensure_ascii=False))


def test_continuation_times_out_with_confirmed_state_then_accepts_same_event(base_url, page, extra_feed_videos):
    initial = initial_feed(page, base_url)
    reach_tail(page, initial)
    current = initial["items"][-1]
    wait_exposure(page, current)
    blocked = []
    target_ids = set()
    block = True

    def stall_watch(route):
        for event in route.request.post_data_json["events"]:
            if event["entry_id"] == current["entry_id"] and event["type"] == "watch":
                if block:
                    blocked.append(route)
                    target_ids.add(event["event_id"])
                    return
        route.continue_()

    page.route("**/events", stall_watch)
    fallback, _ = open_next_page(page, initial)
    expect(page.locator("#status")).to_have_text("推荐已按服务端确认的事件更新。")
    saved = replay(fallback["request_id"])
    assert target_ids and not target_ids.intersection(saved["decision"]["feedback"]["visible_watch_event_ids"])
    assert not target_ids.intersection(row["id"] for row in stored_events(initial["request_id"]))

    block = False
    for route in blocked:
        route.abort()
    rows = wait_rows(page, initial["request_id"], lambda rows: target_ids <= {row["id"] for row in rows})
    assert sum(row["id"] in target_ids for row in rows) == len(target_ids)
    repeated = replay(fallback["request_id"])
    assert repeated["decision"] == saved["decision"]
    assert target_ids <= {row["event_id"] for row in repeated["late_feedback_events"]}

    reach_tail(page, fallback)
    after, _ = open_next_page(page, fallback)
    assert target_ids <= set(replay(after["request_id"])["decision"]["feedback"]["visible_watch_event_ids"])
