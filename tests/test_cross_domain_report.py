from copy import deepcopy

import pytest

from scripts.cross_domain_report import build_report, markdown


def observation():
    return {
        "id": "coffee-fold-1", "domain": "coffee", "source_kind": "synthetic", "split": "development",
        "pair_id": "fold", "branch": "control",
        "search": {"query": "滤纸怎么折", "answers": [
            {"video_id": "A", "answer_ms": [6000, 12000], "start_ms": [5000, 7000]},
            {"video_id": "C", "answer_ms": [1000, 4000], "start_ms": [900, 2000]},
        ], "items": [{"video_id": "C", "start_ms": 1500, "segment_ms": [1500, 4000]}],
            "candidate_video_ids": ["A", "C"], "verified_video_ids": ["C"]},
        "recommendation": {"acceptable_video_ids": ["T"],
                           "orders": {"original": ["L", "T"], "watch": ["T", "L"], "combined": ["T", "L"]}},
        "ads": {"recalled_campaign_ids": ["k"], "eligible_campaign_ids": ["k"],
                "natural_first": {"video_id": "T", "start_ms": 0}, "items": [
                    {"video_id": "T", "start_ms": 0, "campaign_id": "k"}],
                "reserved_campaign_ids": ["k"], "allowed_campaign_ids": []},
    }


def report(*rows):
    return build_report({"schema_version": 1, "baseline": "3da18b2", "cases": rows})


def test_report_counts_failures_and_real_request_denominators():
    control = observation()
    treatment = deepcopy(control)
    treatment.update(id="coffee-fold-2", branch="treatment")
    treatment["search"].update(answers=None, items=[])
    treatment["ads"].update(items=[{"video_id": "T", "start_ms": 0}], reserved_campaign_ids=[])
    result = report(control, treatment)
    [group] = result["groups"]
    assert group["cases"] == 2 and group["distinct_queries"] == 1
    metric = group["metrics"]
    assert metric["search_first_playable"] == {"numerator": 1, "denominator": 1, "rate": 1}
    assert metric["search_first_segment"]["numerator"] == 1
    assert metric["search_false_return"]["denominator"] == 0
    assert metric["original_hit_1"]["rate"] == 0 and metric["original_hit_3"]["rate"] == 1
    assert metric["combined_hit_1"]["rate"] == metric["watch_hit_1"]["rate"] == 1
    assert metric["organic_first_preserved"]["rate"] == 0.5
    assert metric["ads_wrong_hold"]["denominator"] == metric["ads_wrong_hold"]["numerator"] == 1
    assert metric["ads_wrong_display"]["rate"] == 0.5
    assert group["failures"][0]["issues"] == ["unapproved_ad", "unapproved_reservation"]
    assert group["pairs"][0]["same_candidate_pool"]
    assert "N/A (0/0)" in markdown(result)


def test_real_search_holdout_is_separate_and_unanswerable_is_scored():
    real = {"id": "bike-none", "domain": "bike", "source_kind": "real", "split": "holdout",
            "search": {"query": "水壶型号", "answers": [],
                       "items": [{"video_id": "T", "start_ms": 0}]}}
    groups = report(observation(), real)["groups"]
    assert len(groups) == 2
    bike = next(g for g in groups if g["domain"] == "bike")
    assert bike["metrics"]["search_false_return"]["rate"] == 1
    assert bike["metrics"]["combined_hit_3"]["rate"] is None
    assert bike["metrics"]["ads_absent"]["rate"] is None
    assert bike["pairs"] == []
    assert bike["failures"][0]["issues"] == ["unanswerable_returned"]


@pytest.mark.parametrize(("items", "candidates", "verified", "issue"), [
    ([], ["D"], [], "not_recalled"),
    ([], ["A"], [], "not_retained_after_recall"),
    ([], ["A"], None, "missing_or_displaced_answer"),
    ([{"video_id": "D", "start_ms": 0}], ["A"], ["A"], "not_ranked_first"),
    ([{"video_id": "C", "start_ms": 8000}], ["C"], ["C"], "wrong_start"),
    ([{"video_id": "C", "start_ms": 1000, "segment_ms": [8000, 9000]}],
     ["C"], ["C"], "wrong_evidence_for_playback_start"),
])
def test_search_failure_stage(items, candidates, verified, issue):
    row = observation()
    row["search"].update(items=items, candidate_video_ids=candidates, verified_video_ids=verified)
    assert report(row)["groups"][0]["failures"][0]["issues"][0] == issue


def test_rejects_changed_within_arm_ablation_set_and_split_pair():
    invalid = observation()
    invalid["recommendation"]["orders"]["watch"].remove("L")
    with pytest.raises(ValueError, match="same distinct"):
        report(invalid)
    holdout = observation()
    holdout.update(id="other", branch="treatment", split="holdout")
    with pytest.raises(ValueError, match="crosses splits"):
        report(observation(), holdout)


def test_flags_different_pools_between_arms():
    other = observation()
    other.update(id="other", branch="treatment")
    for order in other["recommendation"]["orders"].values():
        order.append("X")
    assert not report(observation(), other)["groups"][0]["pairs"][0]["same_candidate_pool"]


def test_segment_recall_uses_interval_even_for_matching_video():
    row = observation()
    row["search"].update(items=[], candidate_segments=[{"video_id": "C", "segment_ms": [12000, 14000]}])
    group = report(row)["groups"][0]
    assert group["metrics"]["search_recall"]["rate"] == 1
    assert group["metrics"]["segment_recall"]["rate"] == 0
    assert group["metrics"]["segment_retained"]["denominator"] == 0
    assert group["failures"][0]["issues"][0] == "answer_segment_not_recalled"


def test_expected_ad_eligibility_separate_from_winning_a_slot():
    row = observation()
    row["ads"].update(expected_eligible_campaign_ids=["k"], allowed_campaign_ids=["k"], items=[],
                      eligible_campaign_ids=["k"], reserved_campaign_ids=[])
    group = report(row)["groups"][0]
    assert group["metrics"]["ads_expected_eligible"]["rate"] == 1
    assert group["metrics"]["ads_absent"]["rate"] == 1
    assert group["metrics"]["ads_wrong_hold_page"]["rate"] == 0
    assert group["metrics"]["ads_wrong_hold"]["denominator"] == 0
    assert not group["failures"]
    row["ads"]["eligible_campaign_ids"] = []
    assert report(row)["groups"][0]["failures"][0]["issues"] == ["expected_ad_ineligible"]


def test_online_ranking_can_differ_from_fixed_pool_comparison():
    row = observation()
    row["recommendation"].update(candidates=[{"video_id": v} for v in ("L", "T", "Z")],
                                 natural_order=["Z", "T", "L"])
    group = report(row)["groups"][0]
    assert group["metrics"]["online_hit_1"]["rate"] == 0
    assert group["metrics"]["combined_hit_1"]["rate"] == 1
    assert group["metrics"]["online_hit_3"]["rate"] == 1
    arm = group["pairs"][0]["arms"]["control"]
    assert arm["actual_pool_size"] == 3 and len(arm["pool"]) == 2
    assert arm["online_natural_first"] == "Z" and arm["top"]["combined"] == "T"


def test_start_and_evidence_must_match_the_same_annotated_answer():
    row = observation()
    row["search"].update(
        answers=[{"video_id": "C", "start_ms": [0, 100], "answer_ms": [0, 2000]},
                 {"video_id": "C", "start_ms": [5000, 5200], "answer_ms": [5000, 8000]}],
        items=[{"video_id": "C", "start_ms": 10, "segment_ms": [5000, 8000]}],
    )
    group = report(row)["groups"][0]
    assert group["metrics"]["search_first_playable"]["rate"] == 1
    assert group["metrics"]["search_first_segment"]["rate"] == 1
    assert group["metrics"]["search_grounded_start"]["rate"] == 0
    assert "wrong_evidence_for_playback_start" in group["failures"][0]["issues"]
