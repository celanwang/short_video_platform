from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.search.evaluation import load_examples, run_evaluation
from short_video_platform.search.index import index_catalog


def test_reports_recall_and_filter_separately_for_known_baseline_failures(base_url):
    assert not (media_dir() / "evaluation-G.mp4").exists()
    with connect() as conn:
        index_catalog(conn, evaluation=True)
        try:
            report = run_evaluation(conn, ("lexical",), limit=4, repeats=1, split="holdout",
                                    verifiers=("legacy", "action"))
        finally:
            conn.rollback()
            index_catalog(conn)

    assert report["budget"] == 4
    assert report["index"]["format"] == "camp-search-v2"
    assert report["index"]["generation"]
    rows = {row["id"]: row for row in report["strategies"]["lexical:legacy"]["examples"]}
    adopted = {row["id"]: row for row in report["strategies"]["lexical:action"]["examples"]}
    for key, row in rows.items():
        assert adopted[key]["candidates"] == row["candidates"]
    for key in ("dry-1", "dry-2"):
        row = rows[key]
        assert row["candidate_found"]
        assert not row["answer_passed_filter"]
        assert row["first"] is None
        hit = next(hit for hit in row["candidates"] if hit["id"] == "s:A:outer-first")
        assert hit["version"] > 0 and hit["interval_ms"] == [35_000, 48_000]
        assert hit["channels"]["lexical"]["rank"] == 1
        assert adopted[key]["answer_passed_filter"]
        assert adopted[key]["first"] == {"video_id": "A", "start_ms": 35_000}
    assert not rows["seal-purpose"]["answer_passed_filter"]
    assert adopted["seal-purpose"]["admitted"] == ["s:G:seat"]
    assert adopted["seal-purpose"]["first"] == {"video_id": "G", "start_ms": 15_000}
    hook = adopted["hook-purpose"]
    assert {entry["id"] for entry in hook["candidates"]} >= {"s:F:hook", "s:F:release"}
    assert "s:F:release" not in hook["admitted"]
    assert hook["first"] == {"video_id": "F", "start_ms": 18_000}
    assert adopted["bottle-price"]["first"] is None
    assert adopted["stake-wind"]["first"] is None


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
