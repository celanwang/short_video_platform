from datetime import timedelta
import json
import os
import subprocess
import sys
from time import monotonic

import pytest
from playwright.sync_api import expect, sync_playwright

from short_video_platform import ad_ledger
from short_video_platform.identity import COOKIE
from short_video_platform.player.watch import overlap, watch_intervals
from short_video_platform.replay import replay
from test_ad_ledger import ledger
from test_events import event, stored_events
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


def first_presented_frame(page, result, low_ms, high_ms):
    result.evaluate("""button => {
        window.resultFrame = new Promise(resolve => {
            button.addEventListener('click', () => {
                const clicked = performance.now();
                const stage = document.querySelector('#stage');
                const previous = stage.querySelector('video');
                const observer = new MutationObserver(() => {
                    const video = stage.querySelector('video');
                    if (!video || video === previous) return;
                    observer.disconnect();
                    const capture = (_now, frame) => {
                        if (getComputedStyle(video).visibility !== 'visible') {
                            video.requestVideoFrameCallback(capture);
                            return;
                        }
                        resolve({media_ms: frame.mediaTime * 1000,
                                 click_to_frame_ms: frame.expectedDisplayTime - clicked});
                    };
                    video.requestVideoFrameCallback(capture);
                });
                observer.observe(stage, {childList: true});
            }, {once: true, capture: true});
        });
    }""")
    result.click()
    page.wait_for_function("""() => Promise.race([
        window.resultFrame.then(() => true), new Promise(resolve => setTimeout(() => resolve(false), 50))
    ])""", timeout=5000)
    frame = page.evaluate("window.resultFrame")
    assert low_ms <= frame["media_ms"] <= high_ms
    assert frame["click_to_frame_ms"] >= 0
    print(f"Chromium target frame: {frame}")
    return frame


def open_tutorial(page, fast=False):
    search = open_search(page)
    result = page.get_by_role("button", name="雨天先搭外帐 0:35")
    result.click()
    wait_position(page, 35, 35.9)
    if fast:
        page.locator("video").evaluate("(video) => { video.playbackRate = 8; }")
    return search


def test_purpose_result_plays_at_the_verified_segment(base_url, page):
    initial_feed(page, base_url)
    search = open_search(page, "怎样让内帐少淋一点")
    assert search["items"][0]["start_ms"] == 35_000
    page.get_by_role("button", name="雨天先搭外帐 0:35").click()
    wait_position(page, 35, 36)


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
    with page.expect_response(lambda r: r.url.endswith("/media/B.mp4") and r.ok) as c:
        initial = initial_feed(page, base_url)
    assert c.value.body()[4:8] == b"ftyp"
    initial_id = initial["request_id"]
    initial_entry = initial["items"][0]["entry_id"]
    assert initial["items"][1]["video_id"] == "B"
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
    page.get_by_role("button", name="暂停").click()
    wait_rows(page, search_id, lambda rows: any(row["type"] == "seek" for row in rows))
    refreshed = return_to_feed(page, search)

    expect(page.locator("#next-title")).to_have_text(refreshed["items"][0]["title"])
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
    assert decided["decision"]["rule"] == "session_content"
    feedback = decided["decision"]["feedback"]
    assert seek["id"] in feedback["visible_event_ids"]
    ordered = sorted(rows, key=lambda row: (row["occurred_at"], row["received_at"], row["id"]))
    _, rewatched = watch_intervals(ordered)
    assert feedback["actions"][0]["rewatch_ms"] == overlap(rewatched, 35000, 48000)
    assert "C" in decided["decision"]["natural_order"]
    assert "C" not in feedback["seen_video_ids"]
    assert all("ad" not in item for item in decided["items"])
    print(f"Confirmed rewatch replay: {refreshed['request_id']} ({seek['id']})")

    next_button = page.get_by_role("button", name="下一条 →")
    next_button.click()
    expect(page.locator("h1")).to_have_text(refreshed["items"][0]["title"])
    assert current_entry(page) == refreshed["items"][0]["entry_id"]
    rows = wait_rows(page, refreshed["request_id"],
                     lambda rows: any(r["type"] == "impression" for r in rows))
    assert {(row["position"], row["type"]) for row in rows} == {(1, "impression")}

    price = open_search(page, "这套装备包多少钱")
    refreshed = return_to_feed(page, price)
    ad_index = next(index for index, item in enumerate(refreshed["items"]) if item.get("ad"))
    for _ in range(ad_index + 1):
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
    wait_rows(page, refreshed["request_id"],
              lambda rows: any(row["position"] == ad_position and row["type"] == "impression" for row in rows))
    with page.expect_popup() as landing:
        page.get_by_role("link", name="查看商品 ↗").click()
    expect(landing.value.get_by_role("heading")).to_have_text("山径营地装备包")
    rows = wait_rows(page, refreshed["request_id"], lambda rows: any(r["type"] == "ad_click" for r in rows))
    [click] = [row for row in rows if row["type"] == "ad_click"]
    assert click["position"] == ad_position
    [payment] = replay_cli(refreshed["request_id"])["ledger"]
    assert payment["state"] == "settled" and payment["amount_cents"] == 100
    assert payment["billing_event_id"] == click["id"]
    print(f"Chromium CPC settled: {refreshed['request_id']} position {ad_position}, "
          f"{payment['amount_cents']} cents ({payment['billing_event_id']})")


def test_paid_feed_prefetch_then_exit_releases_without_an_impression(base_url, page, monkeypatch):
    monkeypatch.setattr(ad_ledger, "RESERVATION_WINDOW", timedelta(seconds=2))
    initial_feed(page, base_url)
    search = open_search(page, "这套装备包多少钱")
    with page.expect_response(lambda response: response.url.endswith("/media/B.mp4") and response.ok):
        feed = return_to_feed(page, search)
    [paid] = [item for item in feed["items"] if item.get("ad")]
    assert feed["items"][0] == paid
    assert paid["entry_id"] != current_entry(page)
    request_id = feed["request_id"]
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", paid["entry_id"])
    assert ledger(request_id)["state"] == "reserved"
    page.goto(base_url + "/sponsor")
    deadline = monotonic() + 8
    while ledger(request_id)["state"] != "released" and monotonic() < deadline:
        page.wait_for_timeout(50)
    current = ledger(request_id)
    assert current["state"] == "released"
    assert current["exposure_event_id"] is None and current["billing_event_id"] is None
    assert stored_events(request_id) == []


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
    assert before["decision"]["rule"] == "session_content"
    assert before["late_feedback_events"] == []

    allow_delivery = True
    rows = wait_rows(page, search["request_id"], lambda rows: any(r["type"] == "seek" for r in rows))
    [seek] = [row for row in rows if row["type"] == "seek"]
    assert seek_attempts == [seek["id"], seek["id"]]
    after = replay_cli(fallback["request_id"])
    assert after["decision"] == before["decision"]
    assert after["items"] == before["items"]
    assert [event["event_id"] for event in after["late_feedback_events"] if event["type"] == "seek"] == [
        seek["id"],
    ]
    print(f"Late rewatch replay: {fallback['request_id']} ({seek['id']})")
    expect(page.locator("#next-title")).to_have_text("外帐搭法对比")


def test_search_marks_sponsored_placement_before_playback(base_url, page):
    initial_feed(page, base_url)
    search = open_search(page, "装备包多少钱")
    [sponsored] = search["items"]
    assert sponsored["video_id"] == "B"
    results = page.locator("#results li")
    expect(results).to_have_count(1)
    expect(results.nth(0).locator(".ad")).to_have_text(sponsored["ad"]["label"])
    expect(results.nth(0).locator(".ad")).to_be_visible()
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", "")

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

    page.route("**/media/B.mp4", hold_prefetch)
    page.on("requestfailed", lambda request: failures.append(request.url))
    initial = initial_feed(page, base_url)
    expect(page.locator("#next-title")).to_have_text(initial["items"][1]["title"])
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
    expect(page.locator("#next-title")).to_have_text(new["items"][0]["title"])
    assert old_list[0][1].json()["items"][0]["video_id"] == "C"

    stale_route, stale_response = old_list[0]
    with page.expect_response(
        lambda r: r.url.endswith("/feed")
        and r.request.post_data_json.get("source_request_id") == first["request_id"]
    ):
        stale_route.fulfill(response=stale_response)
    # The original byte fetch was already canceled when leaving the initial feed.
    assert any(url.endswith("/media/B.mp4") for url in failures)
    old_prefetch[0][0].fulfill(response=old_prefetch[0][1])

    expect(page.locator("#stage")).to_have_attribute("data-entry-id", original)
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", new["items"][0]["entry_id"])
    page.get_by_role("button", name="下一条 →").click()
    assert current_entry(page) == new["items"][0]["entry_id"]
    rows = wait_rows(page, new["request_id"], lambda rows: any(r["type"] == "impression" for r in rows))
    assert {(row["position"], row["type"]) for row in rows} == {(1, "impression")}


def test_failed_feed_refresh_withholds_stale_tail_until_retry_succeeds(base_url, page):
    prefetched_b = []
    page.on("request", lambda request: prefetched_b.append(request.url)
            if request.url.endswith("/media/B.mp4") else None)
    with page.expect_response(lambda r: r.url.endswith("/media/B.mp4") and r.ok):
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
        assert len(prefetched_b) == 1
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
    expect(page.locator("#stage")).to_have_attribute("data-video-id", refreshed["items"][0]["video_id"])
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
    first_presented_frame(page, page.get_by_role("button", name="雨天先搭外帐 0:35"), 34933, 35133)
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
    initial = initial_feed(page, base_url)
    wait_position(page, 0.3, 2)
    page.get_by_role("button", name="暂停").click()
    restore_position = page.locator("video").evaluate("(v) => v.currentTime")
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

    refreshed = return_to_feed(page, followup)
    assert current_entry(page) == initial["items"][0]["entry_id"]
    wait_position(page, restore_position - 0.08, restore_position + 0.08)
    assert all(item["video_id"] != "A" for item in refreshed["items"])
    decision = replay(refreshed["request_id"])["decision"]
    assert decision["source"]["current_video_id"] == "A"
    assert adopted in decision["feedback"]["referenced_visible_watch_event_ids"]
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", refreshed["items"][0]["entry_id"])


@pytest.fixture
def delivery(page, base_url):
    # Use the real signed session and entries, without autoplay adding unrelated events.
    page.goto(base_url + "/sponsor")
    bootstrap = page.request.get(base_url)
    assert bootstrap.ok
    scope = page.evaluate(
        """html => {
            const doc = new DOMParser().parseFromString(html, "text/html");
            return JSON.parse(doc.querySelector("#player-settings").textContent).outbox_scope;
        }""",
        bootstrap.text(),
    )
    response = page.request.post(base_url + "/feed", headers={"Idempotency-Key": "outbox"}, data={})
    assert response.ok
    return scope, response.json()["items"][0]


def open_outbox(page, scope, legacy_pending=None):
    page.evaluate(
        """async ([scope, legacy]) => {
            const {Outbox} = await import("/assets/outbox.js");
            if (legacy) sessionStorage.setItem("video-player:events:" + scope, JSON.stringify(legacy));
            window.outboxStatus = "";
            window.outbox = new Outbox(scope, text => { window.outboxStatus = text; });
        }""",
        [scope, legacy_pending],
    )


def journal(page, scope):
    return page.evaluate(
        """scope => JSON.parse(sessionStorage.getItem("video-player:events:" + scope))""",
        scope,
    )


def enqueue(page, payload):
    page.evaluate("""record => window.outbox.add(
        {entry_id: record.entry_id}, record.type, record
    )""", payload)


def test_422_isolated_then_new_event_delivered(page, delivery):
    scope, entry = delivery
    request_id = entry["entry_id"].split(":")[0]
    open_outbox(page, scope)
    bad = event(entry, "watch", from_ms=1_000, to_ms=500)
    enqueue(page, bad)
    with page.expect_response(lambda response: response.url.endswith("/events")) as rejected:
        assert page.evaluate("window.outbox.sendBatch()")
    assert rejected.value.status == 422
    assert stored_events(request_id) == []
    saved = journal(page, scope)
    assert saved["pending"] == []
    assert saved["quarantined"] == [{
        "event": bad, "status": 422, "detail": "Invalid playback interval direction or length",
    }]

    good = event(entry, "watch", from_ms=1_000, to_ms=1_500)
    enqueue(page, good)
    assert page.evaluate("window.outbox.flushBeforeList()")
    assert [row["id"] for row in stored_events(request_id)] == [good["event_id"]]
    page.reload()
    open_outbox(page, scope)
    assert page.evaluate("window.outboxStatus") == "已隔离 1 条无效事件。"
    assert journal(page, scope) == saved


def test_mixed_batch_rolls_back_then_delivers_only_valid_records(page, delivery):
    scope, entry = delivery
    request_id = entry["entry_id"].split(":")[0]
    first = event(entry, "watch", from_ms=0, to_ms=1_000)
    unknown_entry = event({"entry_id": request_id + ":999"}, "ended")
    bad_ad = event(entry, "ad_click", ad_token="invalid")
    last = event(entry, "seek", from_ms=2_000, to_ms=1_000)
    attempts = []

    def observe(route):
        response = route.fetch()
        records = route.request.post_data_json["events"]
        attempts.append((response.status, [record["event_id"] for record in records]))
        if len(attempts) == 1:
            assert response.status == 404
            assert stored_events(request_id) == []
        route.fulfill(response=response)

    page.route("**/events", observe)
    records = [first, unknown_entry, bad_ad, last]
    open_outbox(page, scope, legacy_pending=records)
    assert page.evaluate("window.outbox.flushBeforeList()")

    assert attempts[0] == (404, [record["event_id"] for record in records])
    assert {(status, tuple(ids)) for status, ids in attempts if len(ids) == 1} >= {
        (404, (unknown_entry["event_id"],)), (403, (bad_ad["event_id"],)),
    }
    assert [row["id"] for row in stored_events(request_id)] == [first["event_id"], last["event_id"]]
    saved = journal(page, scope)
    assert saved["pending"] == []
    assert [(row["status"], row["event"]["event_id"]) for row in saved["quarantined"]] == [
        (404, unknown_entry["event_id"]), (403, bad_ad["event_id"]),
    ]
    assert "ad_token" not in saved["quarantined"][1]["event"]


def test_rate_limit_preserves_the_narrowed_batch_across_reload(page, delivery):
    scope, entry = delivery
    request_id = entry["entry_id"].split(":")[0]
    first = event(entry, "watch", from_ms=0, to_ms=1_000)
    bad = event(entry, "watch", from_ms=1_000, to_ms=1_000)
    last = event(entry, "ended")
    attempts = []

    def limit_once(route):
        attempts.append(route.request.post_data_json["events"])
        if len(attempts) == 2:
            route.fulfill(status=429)
        else:
            route.continue_()

    page.route("**/events", limit_once)
    open_outbox(page, scope, legacy_pending=[first, bad, last])
    assert not page.evaluate("window.outbox.flushBeforeList()")
    assert journal(page, scope) == {
        "pending": [first, bad, last], "quarantined": [], "batchLimit": 2,
    }
    assert stored_events(request_id) == []

    page.reload()
    open_outbox(page, scope)
    assert page.evaluate("window.outbox.flushBeforeList()")
    assert attempts[:3] == [[first, bad, last], [first, bad], [first, bad]]
    assert [row["id"] for row in stored_events(request_id)] == [first["event_id"], last["event_id"]]
    assert [row["event"] for row in journal(page, scope)["quarantined"]] == [bad]


def test_committed_upload_with_lost_response_survives_reload(page, base_url, delivery):
    scope, entry = delivery
    request_id = entry["entry_id"].split(":")[0]
    record = event(entry, "watch", from_ms=3_000, to_ms=4_000)
    attempts = []

    def carries_record(request):
        return request.url.endswith("/events") and any(
            item["event_id"] == record["event_id"] for item in request.post_data_json["events"]
        )

    def lose_first_response(route):
        if not carries_record(route.request):
            route.continue_()
            return
        attempts.append(route.request.post_data_json["events"])
        if len(attempts) == 1:
            assert route.fetch().status == 204
            # Leave the browser's request unanswered until its own timer aborts it.
        else:
            route.continue_()

    page.route("**/events", lose_first_response)
    open_outbox(page, scope)
    enqueue(page, record)
    with page.expect_event("requestfailed", predicate=carries_record):
        assert not page.evaluate("window.outbox.sendBatch(400)")
    before_retry = stored_events(request_id)
    assert [row["id"] for row in before_retry] == [record["event_id"]]
    assert journal(page, scope)["pending"] == [record]
    assert journal(page, scope)["quarantined"] == []

    page.reload()
    with page.expect_response(lambda response: carries_record(response.request)) as retried:
        page.goto(base_url)
    assert retried.value.status == 204
    page.wait_for_function(
        """scope => !JSON.parse(sessionStorage.getItem("video-player:events:" + scope)).pending.length""",
        arg=scope,
    )
    assert attempts == [[record], [record]]
    assert stored_events(request_id) == before_retry


@pytest.mark.parametrize("cookie_renewed", [False, True], ids=["missing-cookie", "renewed-cookie"])
def test_401_pauses_old_scope_and_fresh_session_delivers(page, base_url, delivery, cookie_renewed):
    scope, entry = delivery
    request_id = entry["entry_id"].split(":")[0]
    open_outbox(page, scope)
    records = [event(entry, "watch", from_ms="invalid", to_ms=100), event(entry, "ended")]
    attempts = []

    def observe(request):
        if request.url.endswith("/events"):
            attempts.extend(request.post_data_json["events"])

    page.on("request", observe)
    page.context.clear_cookies(name=COOKIE)
    if cookie_renewed:
        assert page.request.get(base_url).ok
    for record in records:
        enqueue(page, record)
    with page.expect_response(lambda response: response.url.endswith("/events")) as denied:
        assert not page.evaluate("window.outbox.flushBeforeList()")
    assert denied.value.status == 401
    extra = event(entry, "seek", from_ms=4_000, to_ms=2_000)
    enqueue(page, extra)
    assert not page.evaluate("window.outbox.sendBatch()")
    assert attempts == records
    assert "会话已失效" in page.evaluate("window.outboxStatus")
    old_journal = journal(page, scope)
    assert old_journal["pending"] == [*records, extra]
    assert old_journal["quarantined"] == []
    assert stored_events(request_id) == []

    with page.expect_response(lambda response: response.url.endswith("/feed") and response.ok) as feed:
        page.goto(base_url)
    fresh_request_id = feed.value.json()["request_id"]
    fresh_scope = page.evaluate(
        "JSON.parse(document.querySelector('#player-settings').textContent).outbox_scope"
    )
    assert fresh_scope != scope
    expect(page.locator("#event-status")).to_be_hidden()
    wait_rows(page, fresh_request_id, lambda rows: any(row["type"] == "impression" for row in rows))
    assert journal(page, scope) == old_journal
    assert stored_events(request_id) == []


def move_video_outside_viewport(page, outside):
    return page.locator("video").evaluate("""(video, outside) => new Promise(resolve => {
        const observer = new IntersectionObserver(([entry]) => {
            if ((entry.intersectionRatio === 0) !== outside) return;
            observer.disconnect();
            resolve(video.currentTime);
        });
        observer.observe(video);
        video.parentElement.style.transform = outside ? 'translateY(120vh)' : '';
    })""", outside)


def test_watch_excludes_playback_outside_the_viewport(base_url, page):
    request_id = initial_feed(page, base_url)["request_id"]
    wait_position(page, 0.5, 2)
    left = move_video_outside_viewport(page, True)
    assert page.locator("video").evaluate("""v =>
        document.visibilityState === 'visible' && !v.paused &&
        v.getBoundingClientRect().top >= innerHeight
    """)
    wait_position(page, left + 1.2, left + 2.5)
    returned = move_video_outside_viewport(page, False)
    wait_position(page, returned + 0.4, returned + 2)
    page.get_by_role("button", name="暂停").click()
    rows = wait_rows(page, request_id, lambda rows: sum(row["type"] == "watch" for row in rows) >= 2)
    watches = [row for row in rows if row["type"] == "watch"]
    assert len(watches) == 2
    assert abs(watches[0]["to_ms"] - round(left * 1000)) <= 100
    assert abs(watches[1]["from_ms"] - round(returned * 1000)) <= 100
    assert watches[1]["from_ms"] - watches[0]["to_ms"] >= 1_000


@pytest.mark.parametrize("repeat", [False, True], ids=["seek-and-leave", "play-after-seek"])
def test_stake_coverage_counts_only_played_overlap(base_url, page, repeat):
    initial_feed(page, base_url)
    search = open_search(page, "地钉怎么固定帐篷")
    item = search["items"][0]
    assert (item["video_id"], item["start_ms"]) == ("D", 4_000)
    first_presented_frame(page, page.get_by_role("button", name="地钉操作特写 0:04"), 3933, 4133)
    page.locator("video").evaluate("(v) => { v.playbackRate = 4; }")
    wait_position(page, 14, 14.4)
    page.get_by_role("button", name="暂停").click()
    drag_to(page, 4)
    wait_position(page, 3.85, 4.15)

    if repeat:
        page.get_by_role("button", name="播放").click()
        wait_position(page, 10, 10.3)
        page.get_by_role("button", name="暂停").click()
    return_to_feed(page, search)

    rows = [row for row in stored_events(search["request_id"]) if row["type"] in {"watch", "seek"}]
    [seek_index] = [i for i, row in enumerate(rows) if row["type"] == "seek"]
    assert seek_index > 0
    assert bool(rows[seek_index + 1:]) is repeat
    seek = rows[seek_index]
    assert seek["from_ms"] >= 14_000 and 3850 <= seek["to_ms"] <= 4150
    coverage, replayed = watch_intervals(rows)
    covered_ms = overlap(coverage, 4000, 14000)
    repeat_ms = overlap(replayed, 4000, 14000)
    print(f"Chromium stake action: {covered_ms} ms coverage, {repeat_ms} ms rewatch")
    assert 9800 <= covered_ms <= 10000
    if repeat:
        assert 5750 <= repeat_ms <= 6300
    else:
        assert repeat_ms == 0
