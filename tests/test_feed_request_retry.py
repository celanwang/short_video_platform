import json

import pytest
from playwright.sync_api import expect

from short_video_platform.db import connect
from short_video_platform.replay import replay
from test_advertising import campaign_change
from test_browser import initial_feed, open_search, wait_position, wait_rows
from test_feed_browser import continuation, expect_entry
from test_feed_pagination import extra_feed_videos


PRICE_QUERY = "山径营地装备包多少钱"


def successful_feed(response):
    return response.request.method == "POST" and response.url.endswith("/feed") and response.ok


def fetch_with_lost_replies(page, count):
    attempts = []

    def intercept(route):
        request = route.request
        response = route.fetch()
        assert response.ok
        attempts.append((request.headers["idempotency-key"], request.post_data_json, response.json()))
        if len(attempts) <= count:
            route.abort("timedout")
        else:
            route.fulfill(response=response)

    page.route("**/feed", intercept)
    return attempts


def reservation_rows():
    with connect() as conn:
        return conn.execute("""
            SELECT request_id, position, state, amount_cents FROM ad_ledger
            WHERE campaign_id = 'camp-kit-cpc' ORDER BY request_id, position
            """).fetchall()


@pytest.mark.parametrize("dropped", [1, 2], ids=["automatic", "manual"])
def test_return_retry_delivers_the_original_paid_entry(base_url, page, extra_feed_videos, dropped):
    with campaign_change("scenes = ARRAY['feed'], budget_cents = 100",
                         "scenes = ARRAY['search','feed'], budget_cents = 300"):
        initial = initial_feed(page, base_url)
        original = initial["items"][0]
        assert original["video_id"] == "A"
        wait_position(page, 0.3, 2)
        page.locator("#play").click()
        position = page.locator("video").evaluate("v => v.currentTime")
        search = open_search(page, PRICE_QUERY)
        assert all("ad" not in item for item in search["items"])
        attempts = fetch_with_lost_replies(page, dropped)

        if dropped == 2:
            page.locator("#back").click()
            expect(page.locator("#refresh")).to_be_visible()
            expect_entry(page, original)
            assert attempts[0] == attempts[1]
            wait_position(page, position - 0.08, position + 0.08)
            page.locator("video").evaluate("v => { window.restoredVideo = v; }")
            expect(page.locator("#next")).to_be_disabled()
            button = page.locator("#refresh")
        else:
            button = page.locator("#back")
        with page.expect_response(successful_feed) as delivered:
            button.click()

        first_key, body, frozen = attempts[0]
        request_id = frozen["request_id"]
        paid = frozen["items"][0]
        assert paid["video_id"] == "B" and paid["ad"]["token"]
        assert body == {"source_request_id": search["request_id"]}
        assert reservation_rows() == [{"request_id": request_id, "position": 1,
                                        "state": "reserved", "amount_cents": 100}]
        assert attempts == [(first_key, body, frozen)] * (dropped + 1)
        assert delivered.value.json() == frozen
        expect(page.locator("#next-title")).to_have_attribute("data-entry-id", paid["entry_id"])
        assert page.locator("video").evaluate("v => v.paused")
        wait_position(page, position - 0.08, position + 0.08)
        if dropped == 2:
            assert page.locator("video").evaluate("v => v === window.restoredVideo")

        with connect() as conn:
            [saved] = conn.execute("""
                SELECT id, idempotency_key, items FROM result_lists
                WHERE scene = 'feed' AND source_request_id = %s AND previous_feed_request_id IS NULL
                """, (search["request_id"],)).fetchall()
        assert saved["id"] == request_id and saved["idempotency_key"] == first_key
        assert saved["items"][0]["ad"]["token"] == paid["ad"]["token"]

        page.locator("#next").click()
        expect_entry(page, paid)
        expect(page.locator("#ad")).to_have_text(paid["ad"]["label"])
        page.locator("#previous").click()
        expect_entry(page, original)
        page.locator("#next").click()
        expect_entry(page, paid)
        wait_rows(page, request_id, lambda rows: any(row["type"] == "impression" for row in rows))

        for item in frozen["items"][1:]:
            page.locator("#next").click()
            expect_entry(page, item)
        with page.expect_response(lambda r: r.ok and continuation(r.request) == request_id) as following:
            page.locator("#next").click()
        next_page = following.value.json()
        assert following.value.request.headers["idempotency-key"] != first_key
        assert next_page["items"]
        expect_entry(page, next_page["items"][0])
        successor = replay(next_page["request_id"])
        assert successor["previous_feed_request_id"] == request_id
        assert successor["source_request_id"] == search["request_id"]
        assert reservation_rows() == [{"request_id": request_id, "position": 1,
                                        "state": "reserved", "amount_cents": 100}]

        for _ in frozen["items"]:
            page.locator("#previous").click()
        expect_entry(page, paid)
        with page.expect_request(lambda r: r.url.endswith("/events") and r.method == "POST" and any(
            event["type"] == "ad_click" for event in r.post_data_json["events"]
        )) as click_batch, page.expect_popup():
            page.locator("#landing").click()
        [click] = [event for event in click_batch.value.post_data_json["events"] if event["type"] == "ad_click"]
        assert click["entry_id"] == paid["entry_id"] and click["ad_token"] == paid["ad"]["token"]
        wait_rows(page, request_id, lambda rows: any(row["id"] == click["event_id"] for row in rows))
        assert reservation_rows() == [{"request_id": request_id, "position": 1,
                                        "state": "settled", "amount_cents": 100}]
        print("FEED_RETRY " + json.dumps({"attempts": len(attempts) - 1, "request_id": request_id,
                                       "entry_id": paid["entry_id"], "continuation_parent": successor["previous_feed_request_id"],
                                       "ledger_rows": 1, "reservation_cents": 100, "settled_cents": 100}))


def test_first_feed_retries_same_page_and_reload_starts_a_new_request(base_url, page):
    attempts = fetch_with_lost_replies(page, 2)
    page.goto(base_url)
    expect(page.locator("#refresh")).to_be_visible()
    expect(page.locator("#stage")).to_have_attribute("data-entry-id", "")
    expect(page.locator("#next")).to_be_disabled()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    with page.expect_response(successful_feed) as recovered:
        page.locator("#refresh").click()
    first = recovered.value.json()
    assert attempts == [(attempts[0][0], {}, first)] * 3
    expect_entry(page, first["items"][0])
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", first["items"][1]["entry_id"])

    with page.expect_response(successful_feed) as reloaded:
        page.reload()
    second = reloaded.value.json()
    assert len(attempts) == 4 and attempts[-1][1:] == ({}, second)
    assert attempts[-1][0] != attempts[0][0] and second["request_id"] != first["request_id"]
    expect_entry(page, second["items"][0])


@pytest.mark.parametrize("search_fails", [False, True], ids=["new-search", "search-and-return-fail"])
def test_new_search_supersedes_pending_return_retry(base_url, page, search_fails):
    initial = initial_feed(page, base_url)
    original = initial["items"][0]
    wait_position(page, 0.3, 2)
    page.locator("#play").click()
    position = page.locator("video").evaluate("v => v.currentTime")
    old_search = open_search(page)
    old_body = {"source_request_id": old_search["request_id"]}
    old_keys, next_attempts, held = [], [], []

    def handle_feed(route):
        request = route.request
        body, key = request.post_data_json, request.headers["idempotency-key"]
        if body == old_body:
            old_keys.append(key)
            response = route.fetch()
            assert response.ok
            if len(old_keys) <= 2:
                route.abort("timedout")
            else:
                held.append((route, response))
        else:
            next_attempts.append((key, body))
            if search_fails and len(next_attempts) <= 2:
                route.fulfill(status=503)
            else:
                route.continue_()

    page.route("**/feed", handle_feed)
    page.locator("#back").click()
    expect(page.locator("#refresh")).to_be_visible()
    with page.expect_request(lambda r: r.url.endswith("/feed") and r.post_data_json == old_body):
        page.locator("#refresh").click()
    expect(page.locator("#next-title")).to_have_text("正在更新…")

    if search_fails:
        page.route("**/search", lambda route: route.fulfill(status=503))
        page.locator("#query").fill("地钉怎么固定")
        page.get_by_role("button", name="搜索", exact=True).click()
        expect(page.locator("#status")).to_have_text("搜索失败，请重试。")
        expected_body = {}
        page.locator("#back").click()
        expect(page.locator("#refresh")).to_be_visible()
        expect_entry(page, original)
        wait_position(page, position - 0.08, position + 0.08)
        button = page.locator("#refresh")
    else:
        new_search = open_search(page, "地钉怎么固定")
        expected_body = {"source_request_id": new_search["request_id"]}
        button = page.locator("#back")
    with page.expect_response(successful_feed) as returned:
        button.click()
    refreshed = returned.value.json()
    assert old_keys == [old_keys[0]] * 3
    assert next_attempts == [(next_attempts[0][0], expected_body)] * (3 if search_fails else 1)
    assert next_attempts[0][0] != old_keys[0]

    [(stale_route, stale_response)] = held
    assert stale_response.json()["request_id"] != refreshed["request_id"]
    with page.expect_response(lambda r: successful_feed(r) and r.request.post_data_json == old_body):
        stale_route.fulfill(response=stale_response)
    expect_entry(page, original)
    wait_position(page, position - 0.08, position + 0.08)
    assert page.locator("video").evaluate("v => v.paused")
    next_item = next(item for item in refreshed["items"] if item["video_id"] != original["video_id"])
    expect(page.locator("#next-title")).to_have_attribute("data-entry-id", next_item["entry_id"])
    page.locator("#next").click()
    expect_entry(page, next_item)
    page.locator("#previous").click()
    expect_entry(page, original)
