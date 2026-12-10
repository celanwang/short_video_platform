import pytest

from short_video_platform.replay import replay
from short_video_platform.search.query import prepare
from short_video_platform.search.ranking import match_candidates
from test_browser import browser, initial_feed, open_search, page, wait_position
from test_lists import post_list


@pytest.mark.parametrize("query", [
    "怎样让内帐少淋一点",
    "先盖哪一层可以保护里面不被雨水打湿",
])
def test_purpose_search_returns_demonstrated_action_with_snapshot(client, query):
    result = post_list(client, "search", "dry", {"query": query}).raise_for_status().json()
    assert [(item["video_id"], item["start_ms"]) for item in result["items"]][:1] == [("A", 35_000)]
    saved = replay(result["request_id"])
    assert saved["decision"]["query_plan"]["original"] == query
    assert saved["items"][0]["evidence"]["verification"]["method"] == "action_outcome"
    assert saved["items"][0]["evidence"]["end_ms"] == 48_000
    too_long = post_list(client, "search", "dry-duration", {"query": query + "，少于一分钟"})
    assert too_long.raise_for_status().json()["items"] == []


def test_purpose_gate_requires_outcome_beyond_the_repeated_object():
    plan = prepare("怎样让壶盖耐高温")
    wrong = {
        "search_id": "s:flask:fit", "video_id": "flask", "segment_id": "fit",
        "duration_ms": 25_000, "start_ms": 15_000, "end_ms": 22_000,
        "title": "水壶维护", "transcript": "把密封圈装进壶盖",
        "action": "压平密封圈，以防壶盖漏水",
        "score": 2.0, "channels": {"lexical": {"rank": 1, "score": 2.0}}, "fusion_score": 0.0,
    }
    assert not match_candidates(plan, [wrong], "lexical")


def test_purpose_result_plays_at_the_verified_segment(base_url, page):
    initial_feed(page, base_url)
    search = open_search(page, "怎样让内帐少淋一点")
    assert search["items"][0]["start_ms"] == 35_000
    page.get_by_role("button", name="雨天先搭外帐 0:35").click()
    wait_position(page, 35, 36)
