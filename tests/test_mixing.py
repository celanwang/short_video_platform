import pytest

from short_video_platform.mixing import EXTRA_SLOT_COST, compare_pages, placement_value
from short_video_platform.replay import replay
from test_advertising import fetch
from test_lists import post_list


def fixed_page(a, b, c, click, order, *, positions=(1, 2)):
    natural = {"A": placement_value("A", 35000, a), "C": placement_value("C", 7900, c)}
    return {"page_size": 2, "paid_positions": positions, "position_weights": [1, 0.6],
            "extra_slot_cost": EXTRA_SLOT_COST,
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
        assert mixing["inputs"]["extra_slot_cost"] == 0.5
        assert [(item["video_id"], item["start_ms"]) for item in mixing["natural_snapshot"]] == [
            (item["video_id"], item["start_ms"]) for item in mixing["inputs"]["natural"]
        ]
        assert len({item["video_id"] for item in saved["items"]}) == len(saved["items"])
        assert len([item for item in saved["items"] if "ad" in item]) == 1
        assert compare_pages(mixing["inputs"])["selected"] == mixing["selected"]
        assert mixing["selected"]["gain"] > 0


@pytest.mark.parametrize("order,expected_baseline,weak_score,strong_score,strong_order", [
    ("", 0.0, 0.1, 8.5, "B"),
    ("A", 8.0, 8.06, 13.3, "BA"),
    ("AC", 10.7, 8.06, 13.3, "BA"),
])
def test_extra_slot_must_cover_its_cost(order, expected_baseline, weak_score, strong_score, strong_order):
    weak = fixed_page(0.8, 0.01, 0.45, 0, order)
    strong = fixed_page(0.8, 0.63, 0.45, 0.11, order)
    rejected = compare_pages(weak)
    best_weak = max((option for option in rejected["options"] if "score" in option),
                    key=lambda option: option["score"])
    extra_slots = int(len(order) < 2)
    cost = 0.5 * extra_slots
    assert rejected["selected"] == rejected["natural"]
    assert rejected["natural"]["score"] == expected_baseline
    assert best_weak["raw_score"] == weak_score
    assert best_weak["added_slots"] == extra_slots
    assert best_weak["extra_slot_cost"] == cost
    assert best_weak["score"] == pytest.approx(weak_score - cost)
    assert best_weak["filter"] == ("below_append_cost" if cost else "below_natural")

    selected = compare_pages(strong)["selected"]
    assert selected["raw_score"] == strong_score
    assert selected["score"] == pytest.approx(strong_score - cost)
    assert [item["video_id"] for item in selected["items"]] == list(strong_order)


def test_short_page_replacement_does_not_add_a_slot():
    inputs = fixed_page(0.8, 0.8, 0.45, 0.01, "A")
    inputs["paid"][0]["video_id"] = "A"
    result = compare_pages(inputs)
    assert result["selected"]["score"] == 8.2
    assert result["selected"]["added_slots"] == 0
    assert result["selected"]["extra_slot_cost"] == 0
    assert [item["video_id"] for item in result["selected"]["items"]] == ["A"]


def test_exact_cost_keeps_natural_and_legacy_replay_keeps_its_previous_selection():
    saved = fixed_page(0.8, 0.01, 0.45, 0.0, "A")
    del saved["extra_slot_cost"]
    before = compare_pages(saved)["selected"]
    assert before["score"] == 8.06 and "raw_score" not in before
    tied = fixed_page(0.8, 0.05, 0.45, 0.0, "", positions=(1,))
    result = compare_pages(tied)
    assert result["options"][0]["filter"] == "tied_natural"
    assert result["selected"] == result["natural"]
