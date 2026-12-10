import pytest

from short_video_platform.mixing import compare_pages, placement_value
from short_video_platform.replay import replay
from test_advertising import fetch
from test_lists import post_list


def fixed_page(a, b, c, click, order, *, positions=(1, 2)):
    natural = {"A": placement_value("A", 35000, a), "C": placement_value("C", 7900, c)}
    return {"page_size": 2, "paid_positions": positions, "position_weights": [1, 0.6],
            "natural": [natural[video] for video in order],
            "paid": [placement_value("B", 2500, b, campaign_id="camp-kit-cpc",
                                     bid_cents=100, click_probability=click)]}


@pytest.mark.parametrize("a,b,c,click,order,natural_score,ad_score,gain,best_ad,chosen", [
    (0.8, 0.4, 0.45, 0.06, "AC", 10.70, 11.12, 0.42, "AB", "AB"),
    (0.4, 0.63, 0.75, 0.11, "CA", 9.90, 13.00, 3.10, "BC", "BC"),
    (0.8, 0.4, 0.45, 0.02, "AC", 10.70, 10.64, -0.06, "AB", "AC"),
])
def test_fixed_page_replays(a, b, c, click, order, natural_score, ad_score, gain, best_ad, chosen):
    decision = compare_pages(fixed_page(a, b, c, click, order))
    highest = max(decision["options"], key=lambda option: option["score"])
    assert decision["natural"]["score"] == natural_score
    assert highest["score"] == ad_score
    assert highest["gain"] == gain
    assert [item["video_id"] for item in highest["items"]] == list(best_ad)
    assert [item["video_id"] for item in decision["selected"]["items"]] == list(chosen)
    for item in decision["selected"]["items"]:
        assert item["start_ms"] == {"A": 35000, "B": 2500, "C": 7900}[item["video_id"]]
    if chosen == "BC":
        assert highest["shifted"] == [{"video_id": "C", "from": 1, "to": 2}]
        assert highest["removed_natural"] == ["A"]
    if chosen == order:
        assert highest["filter"] == "below_natural"


def test_changing_only_displaced_natural_item_changes_selection_and_tie_stays_natural():
    before = compare_pages(fixed_page(0.8, 0.4, 0.45, 0.06, "AC"))
    tied = compare_pages(fixed_page(0.8, 0.4, 0.52, 0.06, "AC"))
    better = compare_pages(fixed_page(0.8, 0.4, 0.53, 0.06, "AC"))
    assert before["selected"]["position"] == 2
    assert before["selected"]["removed_natural"] == ["C"]
    assert tied["selected"] == tied["natural"]
    assert tied["options"][1]["filter"] == "tied_natural"
    assert better["selected"] == better["natural"]


def test_position_adjusted_click_value_is_discounted_only_once():
    inputs = fixed_page(0.8, 0.4, 0.45, 0.02, "AC", positions=(2,))
    assert compare_pages(inputs)["selected"]["position"] is None
    inputs["paid"][0]["click_probability_is_position_adjusted"] = True
    assert compare_pages(inputs)["selected"]["score"] == 10.8


def test_real_search_and_feed_freeze_full_comparison(client):
    search = fetch(client, "priced-kit", "这套装备包多少钱")
    feed = post_list(client, "feed", "priced-return", {
        "source_request_id": search["request_id"],
    }).raise_for_status().json()
    for scene, reply in (("search", search), ("feed", feed)):
        saved = replay(reply["request_id"])
        mixing = saved["decision"]["mixing"]
        assert mixing["inputs"]["position_weights"][1] == {"search": 0.85, "feed": 0.60}[scene]
        assert [(item["video_id"], item["start_ms"]) for item in mixing["natural_snapshot"]] == [
            (item["video_id"], item["start_ms"]) for item in mixing["inputs"]["natural"]
        ]
        assert len({item["video_id"] for item in saved["items"]}) == len(saved["items"])
        assert len([item for item in saved["items"] if "ad" in item]) == 1
        assert compare_pages(mixing["inputs"])["selected"] == mixing["selected"]
        assert mixing["selected"]["gain"] > 0
