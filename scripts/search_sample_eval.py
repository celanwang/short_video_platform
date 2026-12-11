"""Evaluate independent, timed search labels against a prepared local video index."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from scripts.session_eval import BASELINE, ROOT

from short_video_platform.db import connect
from short_video_platform.search.index import INDEX_FORMAT, active_generation, documents
from short_video_platform.search.evaluation import load_examples
from short_video_platform.search.query import prepare
from short_video_platform.search.service import search_catalog
from short_video_platform.search.vespa_client import namespace


def evaluate(examples_path, domain, source_kind, split):
    label_hash = sha256(Path(examples_path).read_bytes()).hexdigest()
    examples = [ex for ex in load_examples(examples_path) if ex.split == split]
    if not examples:
        raise ValueError(f"no {split} examples in {examples_path}")

    cases = []
    with connect() as conn:
        # Keep labels, indexed identities and evidence on one catalog snapshot.
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        index = active_generation(conn, namespace())
        videos = conn.execute("SELECT * FROM videos WHERE is_visible ORDER BY id").fetchall()
        indexed = list(documents(videos, index["evidence_level"]))
        # The publisher hashes this payload before embedding. Map raw hit IDs to
        # catalog intervals only if the same material is still being served.
        payload = [INDEX_FORMAT, index["evidence_level"], index["embedding_version"], indexed]
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        if sha256(canonical).hexdigest() != index["fingerprint"]:
            raise ValueError("catalog differs from the active index; rebuild the ordinary video index first")
        durations = {v["id"]: v["duration_ms"] for v in videos}
        docs = {f["search_id"]: {"video_id": f["video_id"], "segment_ms": [
            f.get("start_ms", 0), f.get("end_ms", f["duration_ms"]),
        ]} for _, f in indexed}
        if len(docs) != len(indexed):
            raise ValueError("ambiguous document IDs in the indexed catalog")

        for ex in examples:
            for answer in ex.answers:
                if answer.video_id not in durations or answer.answer_ms[1] > durations[answer.video_id]:
                    raise ValueError(f"{ex.id}: answer outside visible catalog: {answer.video_id}")

            # Labels never enter retrieval. This calls the baseline natural-search
            # path, without creating list rows or charging an advertising account.
            _, choices, decision = search_catalog(conn, prepare(ex.query))
            natural = [{
                "video_id": choice.video_id,
                "start_ms": choice.start_ms,
                "segment_ms": [choice.search_evidence["start_ms"], choice.search_evidence["end_ms"]],
            } for choice in choices]
            candidates = [docs[k] for k in decision["candidate_ids"] if k in docs]
            unmapped = [k for k in decision["candidate_ids"] if k not in docs]
            cases.append({
                "id": ex.id, "domain": domain, "split": ex.split, "source_kind": source_kind,
                "query_group": ex.group,
                "search": {
                    "query": ex.query, "answers": [a.model_dump(mode="json") for a in ex.answers],
                    "items": natural,
                    "candidate_video_ids": None if unmapped else sorted({c["video_id"] for c in candidates}),
                    "candidate_segments": None if unmapped else candidates,
                    "verified_segments": natural,
                    "verified_video_ids": [choice.video_id for choice in choices],
                    "unmapped_candidate_ids": unmapped,
                    "scan": decision["recall"]["scan"], "recall_mode": decision["recall"]["used"],
                    "index_generation": decision["index"]["generation"],
                    "index_fingerprint": decision["index"]["fingerprint"],
                },
            })
    if sha256(Path(examples_path).read_bytes()).hexdigest() != label_hash:
        raise ValueError("label file changed during evaluation")
    return {
        "schema_version": 1, "baseline": BASELINE, "evaluation": "standalone_natural_search",
        "labels_sha256": label_hash, "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("examples", type=Path, help="labelled queries.jsonl for one domain and source kind")
    parser.add_argument("--domain", required=True)
    parser.add_argument("--source-kind", required=True, choices=("real", "synthetic"))
    parser.add_argument("--split", choices=("development", "holdout"), default="development")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.source_kind == "synthetic" and args.split != "development":
        parser.error("synthetic development samples belong in the development split")
    subprocess.run(["git", "diff", "--quiet", BASELINE, "--", "short_video_platform"], cwd=ROOT, check=True)
    if args.output.resolve() == args.examples.resolve():
        parser.error("output must be separate from input labels")
    try:
        raw = evaluate(args.examples, args.domain, args.source_kind, args.split)
    except ValueError as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
