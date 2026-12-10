from playwright.sync_api import expect

from short_video_platform.replay import replay
from test_browser import initial_feed, open_search, wait_position
from test_events import stored_events
from test_feed_pagination import extra_feed_videos


def continuation(request):
    return request.url.endswith("/feed") and request.method == "POST" and (
        request.post_data_json or {}
    ).get("previous_feed_request_id")


def expect_entry(page, item):
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", item["entry_id"])


def reach_tail(page, initial):
    for item in initial["items"][1:]:
        page.locator("#next").click()
        expect_entry(page, item)
    expect(page.locator("#next-title")).to_have_text("继续加载推荐")


def test_continuation_reuses_key_after_lost_replies_and_keeps_playback(base_url, page, extra_feed_videos):
    initial = initial_feed(page, base_url)
    reach_tail(page, initial)
    current = initial["items"][-1]
    wait_position(page, 0.2, 2)
    page.locator("video").evaluate("video => { window.originalVideo = video; }")
    attempts = []

    def lose_two_replies(route):
        request = route.request
        if not continuation(request):
            route.continue_()
            return
        response = route.fetch()
        attempts.append((request.headers["idempotency-key"], request.post_data_json, response.json()))
        if len(attempts) <= 2:
            route.abort("timedout")
        else:
            route.fulfill(response=response)

    page.route("**/feed", lose_two_replies)
    page.locator("#next").click()
    expect(page.locator("#refresh")).to_be_visible()
    assert len(attempts) == 2
    expect_entry(page, current)
    expect(page.locator("#previous")).to_be_enabled()
    with page.expect_response(lambda r: continuation(r.request) and r.ok):
        page.locator("#refresh").click()
    expect(page.locator("#refresh")).to_be_hidden()
    assert len(attempts) == 3
    assert attempts[0] == attempts[1] == attempts[2]
    assert page.evaluate("document.querySelector('video') === window.originalVideo")
    page.wait_for_function("window.originalVideo.currentTime > 0.35 && !window.originalVideo.paused")

    _, body, result = attempts[0]
    assert body == {"previous_feed_request_id": initial["request_id"]}
    [first, *_] = result["items"]
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", first["entry_id"])
    page.locator("#next").click()
    expect_entry(page, first)
    page.locator("#previous").click()
    expect_entry(page, current)
    saved = replay(result["request_id"])
    assert saved["previous_feed_request_id"] == initial["request_id"]
    confirmed = saved["decision"]["feedback"]["visible_watch_event_ids"]
    assert any(row["id"] in confirmed and row["position"] == len(initial["items"])
               and row["to_ms"] > row["from_ms"] for row in stored_events(initial["request_id"]))


def test_continuation_late_reply_cannot_join_search_return_queue(base_url, page, extra_feed_videos):
    initial = initial_feed(page, base_url)
    reach_tail(page, initial)
    tail = initial["items"][-1]
    held = []

    def hold_first_continuation(route):
        if continuation(route.request) == initial["request_id"]:
            held.append((route, route.fetch()))
        else:
            route.continue_()

    page.route("**/feed", hold_first_continuation)
    with page.expect_request(continuation):
        page.locator("#next").click()
    expect(page.locator("#next-title")).to_have_text("正在加载更多推荐…")
    search = open_search(page)
    with page.expect_response(lambda r: r.url.endswith("/feed") and r.ok) as returned:
        page.locator("#back").click()
    refreshed = returned.value.json()
    assert returned.value.request.post_data_json == {"source_request_id": search["request_id"]}
    [route, response] = held[0]
    old = response.json()
    route.fulfill(response=response)
    assert old["request_id"] != refreshed["request_id"]
    first = refreshed["items"][0]
    expect_entry(page, tail)
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", first["entry_id"])
    page.locator("#next").click()
    expect_entry(page, first)


def test_natural_end_fetches_one_empty_page_and_disables_further_requests(base_url, page):
    initial = initial_feed(page, base_url)
    reach_tail(page, initial)
    requests = []
    page.on("request", lambda request: requests.append(request) if continuation(request) else None)
    video = page.locator("video")
    wait_position(page, 0.1, 2)
    with page.expect_response(lambda r: continuation(r.request) and r.ok) as exhausted:
        video.evaluate("video => { video.currentTime = video.duration - 0.4; }")
    assert exhausted.value.json()["items"] == []
    expect(page.locator("#next-title")).to_have_text("暂无待播视频")
    expect(page.locator("#next")).to_be_disabled()
    expect_entry(page, initial["items"][-1])
    page.locator("#previous").click()
    page.locator("#next").click()
    expect(page.locator("#next")).to_be_disabled()
    assert len(requests) == 1
