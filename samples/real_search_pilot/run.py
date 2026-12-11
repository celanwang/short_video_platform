"""Replay the two real development query sets on a private catalog and the frozen natural search path."""

import argparse
from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from scripts.cross_domain_report import build_report, markdown
from scripts.search_sample_eval import evaluate
from scripts.session_eval import BASELINE, ROOT
from short_video_platform.db import connect
from short_video_platform.search import service
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa

DATA = Path(__file__).resolve().parent


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@contextmanager
def catalog(media, rows):
    # Create our own empty schema and index. Never load labels into the online catalog.
    name = "p0_" + uuid4().hex
    source = os.environ["DATABASE_URL"]
    with psycopg.connect(source, autocommit=True) as admin, TemporaryDirectory() as temp:
        (Path(temp) / "media-v1").symlink_to(media.resolve(), target_is_directory=True)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        env = dict(DATABASE_URL=make_conninfo(source, options=f"-c search_path={name}"),
                   PLAYER_DATA_DIR=temp, SEARCH_NAMESPACE=name, SEARCH_RECALL="lexical", SEARCH_RERANK="0")
        try:
            with patch.dict(os.environ, env):
                with connect() as conn:
                    conn.execute((ROOT / "short_video_platform/schema.sql").read_text())
                    with conn.cursor() as cur:
                        cur.executemany("INSERT INTO videos (id,title,media_key,duration_ms,segments) "
                                        "VALUES (%s,%s,%s,%s,%s)", [
                            (v["video_id"], v["title"], v["file"], v["duration_ms"], Jsonb(v["segments"]))
                            for v in rows
                        ])
                with connect() as conn:
                    index_catalog(conn)
                yield
        finally:
            try:
                with Vespa(timeout=30) as vespa:
                    vespa.remove_inactive(name, None)
            finally:
                admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def run(media, output):
    subprocess.run(["git", "diff", "--quiet", BASELINE, "--", "short_video_platform"], cwd=ROOT, check=True)
    rows = json.loads((DATA / "catalog.json").read_text())
    for row in rows:
        with (media / row["file"]).open("rb") as stream:
            actual = file_digest(stream, "sha256").hexdigest()
        if actual != row["sha256"]:
            raise ValueError(f"Different media bytes: {row['file']}")

    trace = []
    original = service.match_candidates

    def observe(plan, hits, strategy):
        matches = original(plan, hits, strategy)
        if plan.original == "链条怎么上油":
            admitted = {m.hit["search_id"] for m in matches}
            trace.append({
                "scope": plan.scope,
                "hits": [{
                    "search_id": h["search_id"], "video_id": h["video_id"],
                    "segment_id": h.get("segment_id"), "action": h.get("action"),
                    "interval_ms": [h.get("start_ms", 0), h.get("end_ms", h["duration_ms"])],
                    "lexical_rank": h["channels"]["lexical"]["rank"],
                    "passed_verifier": h["search_id"] in admitted,
                } for h in hits],
            })
        return matches

    output.mkdir(parents=True, exist_ok=True)
    cases, hashes = [], {}
    with catalog(media, rows), patch.object(service, "match_candidates", observe):
        for domain in ("coffee", "bike"):
            raw = evaluate(DATA / f"{domain}.jsonl", domain, "real", "development")
            hashes[domain] = raw["labels_sha256"]
            cases.extend(raw["cases"])
    raw = dict(schema_version=1, baseline=BASELINE, cases=cases, labels_sha256=hashes,
               catalog_sha256=sha256((DATA / "catalog.json").read_bytes()).hexdigest())
    report = build_report(raw)
    save(output / "observations.json", raw)
    save(output / "chain-trace.json", trace)
    save(output / "metrics.json", report)
    (output / "report.md").write_text(markdown(report), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.media, args.output)
