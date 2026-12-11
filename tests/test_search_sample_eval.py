import json

import pytest

from scripts.cross_domain_report import build_report
from scripts.search_sample_eval import evaluate
from short_video_platform.db import connect


def test_independent_search_labels_use_natural_index_without_holds(client, tmp_path):
    path = tmp_path / "labels.jsonl"
    row = {
        "id": "stake", "query": "地钉怎么固定帐篷", "group": "stake", "split": "development",
        "answers": [{"video_id": "D", "answer_ms": [4000, 14000], "start_ms": [3900, 4100]}],
    }
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n")
    with connect() as conn:
        before = conn.execute("SELECT count(*) AS n FROM result_lists").fetchone()
    raw = evaluate(path, "camping", "synthetic", "development")
    assert len(raw["cases"]) == 1
    search = raw["cases"][0]["search"]
    assert search["items"][0]["video_id"] == "D"
    assert search["items"][0]["start_ms"] == 4000
    assert "D" in search["candidate_video_ids"] and search["index_fingerprint"]
    [group] = build_report(raw)["groups"]
    assert group["metrics"]["search_first_playable"]["numerator"] == 1
    assert group["metrics"]["ads_first"]["denominator"] == 0
    with connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM result_lists").fetchone() == before
        assert conn.execute("SELECT count(*) AS n FROM ad_ledger").fetchone()["n"] == 0

    row["answers"][0]["answer_ms"][1] = 999999
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n")
    with pytest.raises(ValueError, match="outside visible catalog"):
        evaluate(path, "camping", "synthetic", "development")
