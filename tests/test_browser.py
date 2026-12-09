import json
import os
import subprocess
import sys
from time import monotonic

import pytest
from playwright.sync_api import expect, sync_playwright

from short_video_platform.replay import replay
from test_events import stored_events
from test_lists import QUERY


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        channel = os.environ.get("PLAYWRIGHT_CHANNEL")
        browser = playwright.chromium.launch(channel=channel)
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1180, "height": 860})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    yield page
    context.close()
    assert not errors, errors


def initial_feed(page, base_url):
    with page.expect_response(lambda r: r.url.endswith("/feed") and r.ok) as initial:
        page.goto(base_url)
    return initial.value.json()


def current_entry(page):
    return page.locator("#stage").get_attribute("data-entry-id")


def wait_position(page, low, high):
    page.wait_for_function(
        """([low, high]) => {
            const video = document.querySelector("video");
            return video && !video.seeking && video.currentTime >= low && video.currentTime <= high;
        }""",
        arg=[low, high],
    )


def open_search(page, query=QUERY):
    page.get_by_role("searchbox", name="搜索片段").fill(query)
    with page.expect_response(lambda r: r.url.endswith("/search") and r.ok) as search:
        page.get_by_role("button", name="搜索", exact=True).click()
    return search.value.json()


def open_tutorial(page, fast=False):
    search = open_search(page)
    result = page.get_by_role("button", name="雨天先搭外帐 0:35")
    result.click()
    wait_position(page, 35, 35.9)
    if fast:
        page.locator("video").evaluate("(video) => { video.playbackRate = 8; }")
    return search


def drag_to(page, seconds):
    video = page.locator("video")
    start, duration = video.evaluate("(v) => [v.currentTime, v.duration]")
    box = page.get_by_role("slider", name="播放进度").bounding_box()
    y = box["y"] + box["height"] / 2
    # Chromium's thumb has a radius of about 8px. Keep pointer targets centered.
    left, width = box["x"] + 8, box["width"] - 16
    page.mouse.move(left + width * start / duration, y)
    page.mouse.down()
    page.mouse.move(left + width * seconds / duration, y, steps=12)
    page.mouse.up()


def rewatch(page):
    wait_position(page, 47.9, 48.8)
    drag_to(page, 35)
    wait_position(page, 34.4, 35.6)


def return_to_feed(page, search):
    with page.expect_response(
        lambda r: r.url.endswith("/feed") and r.ok
        and r.request.post_data_json.get("source_request_id") == search["request_id"]
    ) as refreshed:
        page.get_by_role("button", name="返回推荐流").click()
    return refreshed.value.json()


def wait_rows(page, request_id, condition):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        rows = stored_events(request_id)
        if condition(rows):
            return rows
        # Pump browser network callbacks while waiting for PostgreSQL to see the commit.
        page.wait_for_timeout(40)
    pytest.fail(f"Expected events for {request_id}, got {rows}")


def replay_cli(request_id):
    run = subprocess.run(
        [sys.executable, "-m", "short_video_platform", "replay", request_id],
        check=True, capture_output=True, text=True,
    )
    return json.loads(run.stdout)


def test_camping_journey_and_ad_click(base_url, page):
    with page.expect_response(lambda r: r.url.endswith("/media/C.mp4") and r.ok) as c:
        initial = initial_feed(page, base_url)
    assert c.value.body()[4:8] == b"ftyp"
    initial_id = initial["request_id"]
    initial_entry = initial["items"][0]["entry_id"]
    assert initial["items"][1]["video_id"] == "C"
    wait_position(page, 1.1, 3)
    page.get_by_role("button", name="暂停").click()
    restore_ms = page.locator("video").evaluate("(v) => v.currentTime")
    rows = wait_rows(page, initial_id, lambda rows: any(r["type"] == "impression" for r in rows))
    assert all(row["position"] == 1 for row in rows)

    search = open_tutorial(page)
    search_id = search["request_id"]
    assert current_entry(page) == search["items"][0]["entry_id"]
    assert page.locator("video").evaluate("(v) => v.duration") > 48
    before = wait_rows(page, search_id, lambda rows: any(r["type"] == "impression" for r in rows))
    assert all(row["type"] != "seek" for row in before)
    rewatch(page)
    refreshed = return_to_feed(page, search)

    expect(page.locator("#next-title")).to_have_text("地钉操作特写")
    assert current_entry(page) == initial_entry
    wait_position(page, restore_ms - 0.08, restore_ms + 0.08)
    assert page.locator("video").evaluate("(v) => v.paused")
    rows = stored_events(search_id)
    seeks = [row for row in rows if row["type"] == "seek"]
    assert len(seeks) == 1
    [seek] = seeks
    assert 47_800 <= seek["from_ms"] <= 48_900
    assert 34_400 <= seek["to_ms"] <= 35_600
    watches = [row for row in rows if row["type"] == "watch"]
    assert 35_000 <= watches[0]["from_ms"] <= 35_300
    assert watches[0]["to_ms"] == seek["from_ms"]
    assert all(w["from_ms"] < w["to_ms"] for w in watches)
    assert sum(w["to_ms"] - w["from_ms"] for w in watches) < 14_200

    decided = replay_cli(refreshed["request_id"])
    assert decided["decision"]["rule"] == "tutorial_rewatch"
    assert decided["decision"]["rewatch_event_id"] == seek["id"]
    assert decided["items"][0]["video_id"] == "D"
    assert decided["items"][-1]["ad"]["creative_id"] == "camp-kit"
    print(f"Confirmed rewatch replay: {refreshed['request_id']} ({seek['id']})")

    next_button = page.get_by_role("button", name="下一条 →")
    next_button.click()
    expect(page.locator("h1")).to_have_text("地钉操作特写")
    assert current_entry(page) == refreshed["items"][0]["entry_id"]
    rows = wait_rows(page, refreshed["request_id"],
                     lambda rows: any(r["type"] == "impression" for r in rows))
    assert {(row["position"], row["type"]) for row in rows} == {(1, "impression")}

    ad_index = next(index for index, item in enumerate(refreshed["items"]) if item.get("ad"))
    for _ in range(ad_index):
        next_button.click()
    expect(page.locator("#ad")).to_have_text("广告")
    expect(page.locator("#ad")).to_be_visible()
    wait_position(page, 0.3, 3)
    page.get_by_role("button", name="暂停").click()
    page.get_by_role("slider", name="播放进度").press("End")
    wait_position(page, 14.99, 15)
    ad_position = int(current_entry(page).split(":")[1])
    rows = wait_rows(page, refreshed["request_id"],
                     lambda rows: any(r["position"] == ad_position and r["type"] == "seek"
                                      for r in rows))
    assert not {r["type"] for r in rows if r["position"] == ad_position} & {"ad_click", "ended"}
    drag_to(page, 14)
    wait_position(page, 13.4, 14.6)
    page.get_by_role("button", name="播放").click()
    wait_rows(page, refreshed["request_id"],
              lambda rows: any(r["position"] == ad_position and r["type"] == "ended" for r in rows))
    with page.expect_popup() as landing:
        page.get_by_role("link", name="查看商品 ↗").click()
    expect(landing.value.get_by_role("heading")).to_have_text("山径营地装备包")
    rows = wait_rows(page, refreshed["request_id"], lambda rows: any(r["type"] == "ad_click" for r in rows))
    [click] = [row for row in rows if row["type"] == "ad_click"]
    assert click["position"] == ad_position


def test_timed_out_report_retries_same_event_after_fallback(base_url, page):
    initial_feed(page, base_url)
    search = open_tutorial(page, fast=True)
    seek_attempts = []
    failures = []
    allow_delivery = False

    def intercept(route):
        seek_ids = [event["event_id"] for event in route.request.post_data_json["events"]
                    if event["type"] == "seek"]
        if seek_ids:
            seek_attempts.extend(seek_ids)
            if not allow_delivery:
                return
        route.continue_()

    page.route("**/events", intercept)
    page.on("requestfailed", lambda request: failures.append(request.url))
    rewatch(page)
    fallback = return_to_feed(page, search)
    expect(page.locator("#next-title")).to_have_text("外帐搭法对比")
    assert fallback["items"][0]["video_id"] == "C"
    assert len(seek_attempts) == 1
    assert any(url.endswith("/events") for url in failures)
    assert not any(r["type"] == "seek" for r in stored_events(search["request_id"]))
    before = replay_cli(fallback["request_id"])
    assert before["decision"]["rule"] == "search_return_default"
    assert before["late_rewatch_events"] == []

    allow_delivery = True
    rows = wait_rows(page, search["request_id"], lambda rows: any(r["type"] == "seek" for r in rows))
    [seek] = [row for row in rows if row["type"] == "seek"]
    assert seek_attempts == [seek["id"], seek["id"]]
    after = replay_cli(fallback["request_id"])
    assert after["decision"] == before["decision"]
    assert after["items"] == before["items"]
    assert [event["event_id"] for event in after["late_rewatch_events"]] == [seek["id"]]
    print(f"Late rewatch replay: {fallback['request_id']} ({seek['id']})")
    expect(page.locator("#next-title")).to_have_text("外帐搭法对比")


def test_search_marks_sponsored_placement_before_playback(base_url, page):
    initial_feed(page, base_url)
    search = open_search(page, "装备包")
    sponsored, organic = search["items"]
    assert sponsored["video_id"] == organic["video_id"] == "B"
    results = page.locator("#results li")
    expect(results).to_have_count(2)
    expect(results.nth(0).locator(".ad")).to_have_text(sponsored["ad"]["label"])
    expect(results.nth(0).locator(".ad")).to_be_visible()
    expect(results.nth(1).locator(".ad")).to_have_count(0)
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", "")

    results.nth(1).get_by_role("button").click()
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", organic["entry_id"])
    expect(page.locator("#ad")).to_be_hidden()
    expect(page.locator("#landing")).to_be_hidden()
    wait_position(page, 0.2, 2)

    results.nth(0).get_by_role("button").click()
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", sponsored["entry_id"])
    expect(page.locator("#ad")).to_be_visible()
    wait_position(page, 0.2, 2)
    page.get_by_role("button", name="暂停").click()
    rows = wait_rows(page, search["request_id"],
                     lambda rows: any(r["position"] == 1 and r["type"] == "watch" for r in rows))
    assert all(row["type"] != "ad_click" for row in rows)
    with page.expect_popup() as landing:
        page.get_by_role("link", name="查看商品 ↗").click()
    expect(landing.value.get_by_role("heading")).to_have_text("山径营地装备包")
    rows = wait_rows(page, search["request_id"],
                     lambda rows: any(row["type"] == "ad_click" for row in rows))
    assert [row["position"] for row in rows if row["type"] == "ad_click"] == [1]


def test_late_list_and_prefetch_leave_new_queue_intact(base_url, page):
    old_prefetch = []
    old_list = []
    failures = []

    def hold_prefetch(route):
        if old_prefetch:
            route.continue_()
        else:
            old_prefetch.append((route, route.fetch()))

    page.route("**/media/C.mp4", hold_prefetch)
    page.on("requestfailed", lambda request: failures.append(request.url))
    initial = initial_feed(page, base_url)
    expect(page.locator("#next-title")).to_have_text("外帐搭法对比")
    wait_position(page, 0.25, 3)
    assert old_prefetch and old_prefetch[0][1].ok
    first = open_search(page)

    def delay_list(route):
        if route.request.post_data_json.get("source_request_id") == first["request_id"]:
            old_list.append((route, route.fetch()))
        else:
            route.continue_()

    page.route("**/feed", delay_list)
    original = initial["items"][0]["entry_id"]
    with page.expect_request(lambda r: r.url.endswith("/feed")):
        page.get_by_role("button", name="返回推荐流").click()
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", original)
    expect(page.locator("#next-title")).to_have_text("正在更新…")

    second = open_tutorial(page, fast=True)
    rewatch(page)
    new = return_to_feed(page, second)
    expect(page.locator("#next-title")).to_have_text("地钉操作特写")
    assert old_list[0][1].json()["items"][0]["video_id"] == "C"

    stale_route, stale_response = old_list[0]
    with page.expect_response(
        lambda r: r.url.endswith("/feed")
        and r.request.post_data_json.get("source_request_id") == first["request_id"]
    ):
        stale_route.fulfill(response=stale_response)
    # The original byte fetch was already canceled when leaving the initial feed.
    assert any(url.endswith("/media/C.mp4") for url in failures)
    old_prefetch[0][0].fulfill(response=old_prefetch[0][1])

    expect(page.locator("#stage")).to_have_attribute("data-entry-id", original)
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", new["items"][0]["entry_id"])
    page.get_by_role("button", name="下一条 →").click()
    assert current_entry(page) == new["items"][0]["entry_id"]
    rows = wait_rows(page, new["request_id"], lambda rows: any(r["type"] == "impression" for r in rows))
    assert {(row["position"], row["type"]) for row in rows} == {(1, "impression")}


def test_failed_feed_refresh_withholds_stale_tail_until_retry_succeeds(base_url, page):
    prefetched_c = []
    page.on("request", lambda request: prefetched_c.append(request.url)
            if request.url.endswith("/media/C.mp4") else None)
    with page.expect_response(lambda r: r.url.endswith("/media/C.mp4") and r.ok):
        initial = initial_feed(page, base_url)
    original_entry = initial["items"][0]["entry_id"]
    wait_position(page, 0.4, 3)
    page.get_by_role("button", name="暂停").click()
    original_position = page.locator("video").evaluate("(v) => v.currentTime")
    search = open_tutorial(page, fast=True)
    rewatch(page)

    allow_refresh = False
    failed_requests = []

    def fail_feed(route):
        if allow_refresh:
            route.continue_()
        else:
            failed_requests.append(route.request.post_data_json)
            route.fulfill(status=503, json={"detail": "temporarily unavailable"})

    page.route("**/feed", fail_feed)
    next_button = page.get_by_role("button", name="下一条 →")
    retry_button = page.get_by_role("button", name="重试获取推荐")
    page.get_by_role("button", name="返回推荐流").click()
    for failure_count in (2, 4):
        if failure_count == 4:
            retry_button.click()
        expect(retry_button).to_be_visible()
        expect(page.locator("#status")).to_have_text("未能获取推荐，请重试。")
        expect(next_button).to_be_disabled()
        expect(page.locator("#next-title")).to_have_attribute("data-entry-id", "")
        assert current_entry(page) == original_entry
        wait_position(page, original_position - 0.08, original_position + 0.08)
        assert page.locator("video").evaluate("(v) => v.paused")
        assert len(failed_requests) == failure_count
        assert len(prefetched_c) == 1
    assert failed_requests == [{"source_request_id": search["request_id"]}] * 4

    allow_refresh = True
    with page.expect_response(lambda r: r.url.endswith("/feed") and r.ok) as response:
        retry_button.click()
    refreshed = response.value.json()
    next_entry = refreshed["items"][0]["entry_id"]
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", next_entry)
    expect(next_button).to_be_enabled()
    assert current_entry(page) == original_entry
    next_button.click()
    assert current_entry(page) == next_entry
    expect(page.locator("#stage")).to_have_attribute("data-video-id", "D")
    rows = wait_rows(page, refreshed["request_id"],
                     lambda rows: any(row["type"] == "impression" for row in rows))
    assert {(row["position"], row["type"]) for row in rows} == {(1, "impression")}
    assert all(row["position"] == 1 for row in stored_events(initial["request_id"]))


def test_exposure_visibility_and_watch_interruptions(base_url, page):
    page.add_init_script("""
        let fixtureHidden = true;
        Object.defineProperty(document, 'hidden', {get: () => fixtureHidden});
        window.reportFixtureVisible = () => {
            fixtureHidden = false;
            document.dispatchEvent(new Event('visibilitychange'));
        };
    """)
    request_id = initial_feed(page, base_url)["request_id"]
    wait_position(page, 1.3, 3)
    assert stored_events(request_id) == []
    page.locator("#stage").evaluate("(node) => { node.style.transform = 'translateY(80vh)'; }")
    foreground = page.locator("video").evaluate("""(v) => {
        window.reportFixtureVisible();
        return v.currentTime;
    }""")
    wait_position(page, foreground + 1.2, foreground + 3)
    assert stored_events(request_id) == []
    page.locator("#stage").evaluate("(node) => { node.style.transform = ''; }")
    wait_rows(page, request_id, lambda rows: any(r["type"] == "impression" for r in rows))

    waiting = page.locator("video").evaluate("""(v) => {
        v.dispatchEvent(new Event('waiting'));
        return v.currentTime;
    }""")
    wait_position(page, waiting + 0.5, waiting + 2)
    playing = page.locator("video").evaluate("""(v) => {
        v.dispatchEvent(new Event('playing'));
        return v.currentTime;
    }""")
    wait_position(page, playing + 0.25, playing + 2)
    page.get_by_role("button", name="下一条 →").click()
    rows = wait_rows(page, request_id, lambda rows: sum(r["type"] == "watch" for r in rows) >= 2)
    watches = [row for row in rows if row["type"] == "watch"]
    assert len(watches) == 2
    assert abs(watches[0]["from_ms"] - round(foreground * 1000)) <= 40
    assert abs(watches[0]["to_ms"] - round(waiting * 1000)) <= 40
    assert abs(watches[1]["from_ms"] - round(playing * 1000)) <= 40
    assert sum(row["type"] == "impression" and row["position"] == 1 for row in rows) == 1


def test_search_plays_action_and_whole_tutorial_and_displays_no_answer(base_url, page):
    initial_feed(page, base_url)
    action = open_search(page, "雨天怎么先搭外帐")
    assert [(item["video_id"], item["start_ms"]) for item in action["items"]] == [("A", 35000)]
    page.get_by_role("button", name="雨天先搭外帐 0:35").click()
    wait_position(page, 35, 35.9)
    assert all(row["type"] != "seek" for row in stored_events(action["request_id"]))

    whole = open_search(page, "完整的雨天搭帐教程")
    assert (whole["items"][0]["video_id"], whole["items"][0]["start_ms"]) == ("A", 0)
    page.get_by_role("button", name="雨天先搭外帐 0:00").click()
    wait_position(page, 0.15, 1)
    missing = open_search(page, "这款帐篷能扛几级风")
    assert missing["items"] == []
    expect(page.locator("#status")).to_have_text("没有找到相关片段。")


def test_followup_uses_confirmed_watch_from_current_search_result(base_url, page):
    initial_feed(page, base_url)
    first = open_search(page, "地钉怎么固定帐篷")
    stake = first["items"][0]
    assert stake["video_id"] == "D"
    page.get_by_role("button", name="地钉操作特写 0:04").click()
    wait_position(page, 4.5, 6.0)
    followup = open_search(page, "刚才那个怎么固定")
    assert (followup["items"][0]["video_id"], followup["items"][0]["start_ms"]) == ("D", 4_000)
    saved = replay(followup["request_id"])
    assert saved["source_entry_id"] == stake["entry_id"]
    adopted = saved["decision"]["query_plan"]["context"]["watch"]["event_id"]
    assert any(row["id"] == adopted and row["type"] == "watch"
               for row in stored_events(first["request_id"]))
