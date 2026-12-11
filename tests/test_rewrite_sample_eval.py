"""Replay identical watched entries across the three supported search context modes."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from conftest import database_schema
from scripts.rewrite_sample_eval import compare
from short_video_platform.__main__ import initialize
from short_video_platform.catalog import media_dir
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search import models
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa
from test_session_eval import TOPICS, get_origin, record, seed_topic, submit


def count_rewrite_calls(monkeypatch, provider):
    transport = models.model_request
    calls = []
    monkeypatch.delenv("SEARCH_REWRITE_URL", raising=False)
    if provider == "fixture":
        monkeypatch.setenv("DASHSCOPE_API_KEY", "offline-fixture")
    elif provider != "bailian" or not os.environ.get("DASHSCOPE_API_KEY"):
        pytest.fail("select fixture or explicitly configure the bailian provider")

    def counted(path, payload, **options):
        assert path == "/chat/completions"
        assert not calls, "this development domain allows one model call"
        calls.append(path)
        if provider == "bailian":
            return transport(path, payload, **options)
        # The deterministic double reads only the same evidence that the model receives.
        text = payload["messages"][1]["content"]
        transcript = text.split("\n字幕：", 1)[1].split("\n动作：", 1)[0]
        return {"model": "offline-copy-transcript", "choices": [
            {"message": {"content": transcript.removeprefix("商品：")}},
        ]}

    monkeypatch.setattr(models, "model_request", counted)
    return calls


def run_search(client, origin, case_id, query, mode, calls, target, monkeypatch):
    monkeypatch.setenv("SEARCH_CONTEXT", mode)
    before = len(calls)
    result = submit(client, "search", f"{case_id}-{mode}", query=query, source_entry_id=origin["entry_id"])
    decision = replay(result["request_id"])["decision"]
    plan = decision["query_plan"]
    first = next((item for item in result["items"] if "ad" not in item), None)
    first = {key: first[key] for key in ("video_id", "start_ms")} if first else None
    context = plan["context"] or {}
    return {
        "request_id": result["request_id"], "model_calls": len(calls) - before,
        "context_status": context.get("status"), "watch_id": context.get("watch", {}).get("event_id"),
        "rewrite": plan["rewrite"], "retrieval": plan["retrieval"], "verification": plan["verification"],
        "candidate_ids": decision["candidate_ids"], "scan": decision["recall"]["scan"],
        "index_fingerprint": decision["index"]["fingerprint"], "first": first,
        "first_start_correct": bool(first and first["video_id"] == target["video_id"]
                                    and target["start_ms"][0] <= first["start_ms"] <= target["start_ms"][1]),
    }


@pytest.mark.parametrize("domain", list(TOPICS))
def test_compare_rewrites(domain, client, monkeypatch):
    topic = TOPICS[domain]
    provider = os.environ.get("REWRITE_EVAL_PROVIDER", "fixture")
    name = "rewrite-" + uuid4().hex
    calls = count_rewrite_calls(monkeypatch, provider)
    with database_schema(), TemporaryDirectory(dir=media_dir()) as directory:
        monkeypatch.setenv("SEARCH_NAMESPACE", name)
        monkeypatch.setenv("SEARCH_CONTEXT", "source")
        monkeypatch.setenv("SEARCH_RECALL", "lexical")
        monkeypatch.setenv("SEARCH_RERANK", "0")
        initialize()
        try:
            with connect() as conn:
                seed_topic(conn, domain, topic, Path(directory))
                index_catalog(conn)
            origin = get_origin(client, domain, topic)
            record(client, origin, "impression")
            watch_id = record(client, origin, "watch", from_ms=6500, to_ms=10500)
            cases = []
            for kind, query, target, starts in (
                ("reference", "刚才那个多少钱", "quote", [3500, 4500]),
                ("new_topic", "换个话题，" + topic["switch_action"], "different", [500, 1500]),
            ):
                expected = {"video_id": f"{domain}-{target}", "start_ms": starts}
                arms = {mode: run_search(client, origin, kind, query, mode, calls, expected, monkeypatch)
                        for mode in ("off", "source", "rewrite")}
                source, rewrite = arms["source"], arms["rewrite"]
                assert len({arm["index_fingerprint"] for arm in arms.values()}) == 1
                assert len({arm["scan"]["candidate_limit"] for arm in arms.values()}) == 1
                assert not arms["off"]["model_calls"] and not source["model_calls"]
                assert rewrite["verification"] == source["verification"]
                assert rewrite["model_calls"] == int(kind == "reference")
                if kind == "reference":
                    assert source["watch_id"] == rewrite["watch_id"] == watch_id
                    assert rewrite["rewrite"]["status"] in {"used", "fallback"}
                    if provider == "fixture":
                        assert rewrite["rewrite"]["status"] == "used"
                else:
                    assert source["context_status"] == rewrite["context_status"] == "standalone_query"
                    assert source["watch_id"] is None and rewrite["watch_id"] is None
                    assert rewrite["rewrite"] is None
                cases.append({
                    "domain": domain, "kind": kind, "query": query, "source_entry_id": origin["entry_id"],
                    "watch": {"event_id": watch_id, "video_id": origin["video_id"], "interval_ms": [6500, 10500]},
                    "target": expected, "arms": arms, "delta": compare(arms),
                })
            if output := os.environ.get("REWRITE_EVAL_DIR"):
                (Path(output) / f"{domain}.json").write_text(json.dumps(cases, ensure_ascii=False))
        finally:
            with Vespa(timeout=30) as vespa:
                vespa.remove_inactive(name, None)


def test_candidate_and_start_deltas_separate_additions_from_displacement():
    arms = {
        "off": {"candidate_ids": ["a"], "first_start_correct": False},
        "source": {"candidate_ids": ["a", "b"], "first_start_correct": True},
        "rewrite": {"candidate_ids": ["a", "c"], "first_start_correct": False},
    }
    diff = compare(arms)
    assert diff["source_to_rewrite"] == {
        "added_candidates": ["c"], "removed_candidates": ["b"], "first_start_correct_delta": -1,
    }
    assert diff["off_to_source"]["first_start_correct_delta"] == 1
    assert diff["off_to_rewrite"]["first_start_correct_delta"] == 0
