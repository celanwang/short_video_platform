"""Compare the product baseline or a clean candidate on the frozen real development pilot."""

import argparse
from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
import uvicorn

from scripts.cross_domain_report import build_report, markdown
from scripts.search_sample_eval import evaluate
from scripts.session_eval import BASELINE, ROOT
from short_video_platform.db import connect
from short_video_platform.replay import replay
from short_video_platform.search import service
from short_video_platform.search.index import index_catalog
from short_video_platform.search.vespa_client import Vespa

DATA = Path(__file__).resolve().parent
FROZEN = "181ec714be9cb83b7910a279261e9f6b8c2505e4"
INPUTS = tuple(f"samples/real_search_pilot/{file}" for file in ("catalog.json", "bike.jsonl", "coffee.jsonl"))
POLICY = {"SEARCH_RECALL": "lexical", "SEARCH_RERANK": "0", "SEARCH_CONTEXT": "source"}
CHAIN = "链条怎么上油"
PARAPHRASES = ("如何给车链补点润滑剂？", "传动链该怎样滴润滑油？")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def git_output(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def unchanged(ref, *paths):
    return subprocess.run(["git", "diff", "--quiet", ref, "--", *paths], cwd=ROOT).returncode == 0


def provenance(candidate):
    head = git_output("rev-parse", "HEAD")
    if not unchanged(FROZEN, *INPUTS):
        raise ValueError("pilot catalog or labels differ from the frozen sample")
    if candidate is None:
        untracked = git_output("ls-files", "--others", "--exclude-standard", "--", "short_video_platform")
        if untracked or not unchanged(BASELINE, "short_video_platform"):
            raise ValueError("product differs from baseline; use --candidate-commit with a clean checkout")
        mode, tested = "baseline", BASELINE
    else:
        if candidate != head or git_output("status", "--porcelain"):
            raise ValueError("--candidate-commit must be the full HEAD SHA of a clean checkout")
        mode, tested = "candidate", head
    return {"mode": mode, "tested_commit": tested, "checkout_commit": head,
            "frozen_inputs_commit": FROZEN, "config": dict(POLICY)}


def output_directory(output):
    if output.resolve().is_relative_to((ROOT / "var/p0-real/results").resolve()):
        raise ValueError("choose an output directory outside the preserved baseline results")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("output directory must be empty")


@contextmanager
def catalog(media, rows):
    # Create our own empty schema and index. Never load labels into the online catalog.
    name = "p0_" + uuid4().hex
    source = os.environ["DATABASE_URL"]
    with psycopg.connect(source, autocommit=True) as admin, TemporaryDirectory() as temp:
        (Path(temp) / "media-v1").symlink_to(media.resolve(), target_is_directory=True)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        env = dict(POLICY, DATABASE_URL=make_conninfo(source, options=f"-c search_path={name}"),
                   PLAYER_DATA_DIR=temp, SEARCH_NAMESPACE=name)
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


@contextmanager
def browser_service():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config("short_video_platform.app:app", log_level="warning"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 10
            while worker.is_alive() and not server.started and monotonic() < deadline:
                sleep(0.02)
            if not server.started:
                raise RuntimeError("pilot HTTP service did not start")
            yield url
        finally:
            server.should_exit = True
            worker.join(10)


def playback_checks(cases, *, candidate):
    from playwright.sync_api import sync_playwright

    from scripts.cross_domain_report import overlaps_answer
    from scripts.search_revision import search
    from short_video_platform.search.evaluation import Answer

    queries = [dict(row["search"], id=row["id"]) for row in cases]
    if candidate:
        chain = next(row for row in queries if row["query"] == CHAIN)
        queries.extend(dict(chain, id=f"bike-paraphrase-{i}", query=query)
                       for i, query in enumerate(PARAPHRASES, 1))
    checks = []
    with browser_service() as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
        for row in queries:
            checked = browser.new_page()
            with checked.expect_response(lambda response: response.url.endswith("/feed") and response.ok):
                checked.goto(url)
            result, _ = search(checked, row["query"])
            saved = replay(result["request_id"])
            items = [{"video_id": item["video_id"], "start_ms": item["start_ms"], "segment_ms": [
                item["evidence"]["start_ms"], item["evidence"]["end_ms"],
            ], "evidence": item["evidence"]} for item in saved["items"] if "ad" not in item]
            observed = [{key: item[key] for key in ("video_id", "start_ms", "segment_ms")} for item in items]
            paraphrase = row["query"] in PARAPHRASES
            if not paraphrase and observed != row["items"]:
                raise RuntimeError(f"HTTP result differs from the scored natural search for {row['id']}")
            if candidate and (paraphrase or row["query"] == CHAIN):
                answers = [Answer.model_validate(answer) for answer in row["answers"]]
                if not items or any(not overlaps_answer(item["video_id"], item["segment_ms"], [
                    answer for answer in answers if answer.start_ms[0] <= item["start_ms"] <= answer.start_ms[1]
                ]) for item in items):
                    raise RuntimeError(f"unexpected lubricant answer for {row['id']}")
            check = {"id": row["id"], "query": row["query"], "request_id": result["request_id"],
                     "status": saved["decision"]["status"], "items": items}
            if items:
                if any("ad" in item for item in result["items"]):
                    raise RuntimeError(f"unexpected sponsored result in the isolated pilot for {row['id']}")
                first = result["items"][0]
                ranged = checked.request.get(url + first["play_url"], headers={"Range": "bytes=0-15"})
                if ranged.status != 206:
                    raise RuntimeError(f"unexpected range response for {row['id']}: {ranged.status}")
                checked.locator("#results button").first.click()
                checked.wait_for_function("""([path, start]) => {
                    const video = document.querySelector('#stage video');
                    return video && video.currentSrc.endsWith(path) && !video.seeking && video.readyState >= 2
                        && video.currentTime >= start - 0.05 && video.currentTime < start + 1
                        && getComputedStyle(video).visibility === 'visible';
                }""", arg=[first["play_url"], first["start_ms"] / 1000], timeout=10000)
                check["playback"] = checked.locator("#stage video").evaluate("""v => ({
                    current_ms: Math.round(v.currentTime * 1000), width: v.videoWidth, ready_state: v.readyState,
                })""")
                check["playback"].update(range_status=ranged.status, play_url=first["play_url"])
            checks.append(check)
            checked.close()
        browser.close()
    return checks


def run(media, output, *, candidate=None, playback=False):
    revision = provenance(candidate)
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
        if plan.original == CHAIN:
            admitted = {m.hit["search_id"]: m.evidence.get("verification") for m in matches}
            trace.append({
                "scope": plan.scope,
                "hits": [{
                    "search_id": h["search_id"], "video_id": h["video_id"],
                    "segment_id": h.get("segment_id"), "action": h.get("action"),
                    "interval_ms": [h.get("start_ms", 0), h.get("end_ms", h["duration_ms"])],
                    "lexical_rank": h["channels"]["lexical"]["rank"],
                    "passed_verifier": h["search_id"] in admitted,
                    "verification": admitted.get(h["search_id"]),
                } for h in hits],
            })
        return matches

    output_directory(output)
    cases, hashes = [], {}
    with catalog(media, rows):
        with patch.object(service, "match_candidates", observe):
            for domain in ("coffee", "bike"):
                raw = evaluate(DATA / f"{domain}.jsonl", domain, "real", "development")
                hashes[domain] = raw["labels_sha256"]
                cases.extend(raw["cases"])
        if playback:
            save(output / "playback.json", playback_checks(cases, candidate=candidate is not None))
    raw = dict(schema_version=1, baseline=BASELINE, cases=cases, labels_sha256=hashes,
               provenance=revision, media_sha256={row["file"]: row["sha256"] for row in rows},
               catalog_sha256=sha256((DATA / "catalog.json").read_bytes()).hexdigest())
    report = build_report(raw)
    report["provenance"] = revision
    save(output / "observations.json", raw)
    save(output / "chain-trace.json", trace)
    save(output / "metrics.json", report)
    summary = (f"\n模式 `{revision['mode']}`，实际受测提交 `{revision['tested_commit']}`，"
               f"冻结样本 `{FROZEN}`。\n")
    (output / "report.md").write_text(markdown(report).replace("\n##", summary + "\n##", 1), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidate-commit", help="full SHA of the clean candidate checkout")
    parser.add_argument("--playback", action="store_true", help="verify HTTP search and Chromium playback")
    args = parser.parse_args()
    try:
        run(args.media, args.output, candidate=args.candidate_commit, playback=args.playback)
    except ValueError as exc:
        parser.error(str(exc))
