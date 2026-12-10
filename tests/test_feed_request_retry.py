import pytest
from playwright.sync_api import expect

from short_video_platform.db import connect
from test_advertising import campaign_change
from test_browser import initial_feed, open_search, wait_position
from test_feed_browser import expect_entry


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


@pytest.mark.parametrize("dropped", [
    pytest.param(1, id="automatic"),
    pytest.param(2, id="manual", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="manual return retry creates a new list",
    )),
])
def test_return_retry_delivers_the_original_paid_entry(base_url, page, dropped):
    with campaign_change("scenes = ARRAY['feed'], budget_cents = 100",
                         "scenes = ARRAY['search','feed'], budget_cents = 300"):
        initial = initial_feed(page, base_url)
        original = initial["items"][0]
        assert original["video_id"] == "A"
        search = open_search(page, PRICE_QUERY)
        assert all("ad" not in item for item in search["items"])
        attempts = fetch_with_lost_replies(page, dropped)

        if dropped == 2:
            page.locator("#back").click()
            expect(page.locator("#refresh")).to_be_visible()
            expect_entry(page, original)
            assert attempts[0] == attempts[1]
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
