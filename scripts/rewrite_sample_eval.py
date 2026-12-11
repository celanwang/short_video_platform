"""Compare raw, watch-grounded and rewritten search on the same development sessions."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from scripts.session_eval import BASELINE, DOMAINS, ROOT


def compare(arms):
    def delta(before, after):
        left, right = arms[before], arms[after]
        a, b = set(left["candidate_ids"]), set(right["candidate_ids"])
        return {
            "added_candidates": sorted(b - a), "removed_candidates": sorted(a - b),
            "first_start_correct_delta": int(right["first_start_correct"]) - int(left["first_start_correct"]),
        }

    return {f"{before}_to_{after}": delta(before, after) for before, after in (
        ("off", "source"), ("source", "rewrite"), ("off", "rewrite"),
    )}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("fixture", "bailian"), default="fixture",
                        help="fixture makes no external model calls; bailian calls at most once per domain")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.provider == "bailian" and not os.environ.get("DASHSCOPE_API_KEY"):
        parser.error("bailian requires DASHSCOPE_API_KEY")
    subprocess.run(["git", "diff", "--quiet", BASELINE, "--", "short_video_platform"], cwd=ROOT, check=True)
    with TemporaryDirectory() as staging:
        env = {**os.environ, "REWRITE_EVAL_DIR": staging, "REWRITE_EVAL_PROVIDER": args.provider}
        subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_rewrite_sample_eval.py"],
                       cwd=ROOT, env=env, check=True)
        cases = []
        for domain in json.loads(DOMAINS.read_text()):
            cases.extend(json.loads((Path(staging) / f"{domain}.json").read_text()))
    result = {
        "baseline": BASELINE, "source_kind": "synthetic", "split": "development",
        "provider": args.provider, "cases": cases,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent) as directory:
        saved = Path(directory) / "result.json"
        saved.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        saved.replace(args.output)
    print(f"{len(cases)} queries, {args.provider} rewrite, results saved to {args.output}")


if __name__ == "__main__":
    main()
