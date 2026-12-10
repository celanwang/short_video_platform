from short_video_platform.db import connect
from short_video_platform.search.evaluation import load_examples, run_evaluation


def test_reports_recall_and_filter_separately_for_known_baseline_failures(base_url):
    with connect() as conn:
        report = run_evaluation(conn, ("lexical",), limit=4, repeats=1, split="holdout")

    assert report["budget"] == 4
    assert report["index"]["format"] == "camp-search-v2"
    assert report["index"]["generation"]
    rows = {row["id"]: row for row in report["strategies"]["lexical"]["examples"]}
    for key in ("dry-1", "dry-2"):
        row = rows[key]
        assert row["candidate_found"]
        assert not row["answer_passed_filter"]
        assert row["first"] is None
        hit = next(hit for hit in row["candidates"] if hit["id"] == "s:A:outer-first")
        assert hit["version"] > 0 and hit["interval_ms"] == [35_000, 48_000]
        assert hit["channels"]["lexical"]["rank"] == 1


def test_new_holdout_groups_share_action_and_start_labels():
    examples = load_examples()
    for group, video, expected_start in (
        ("stake-hook", "F", (17_000, 19_000)), ("bottle-seal", "G", (14_000, 16_000)),
    ):
        variants = [example for example in examples if example.group == group]
        assert len(variants) == 3
        assert all(example.split == "holdout" for example in variants)
        assert {answer.video_id for example in variants for answer in example.answers} == {video}
        assert {answer.start_ms for example in variants for answer in example.answers} == {expected_start}
