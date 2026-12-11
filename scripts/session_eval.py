"""Run the frozen-policy paired HTTP benchmark in the repository's isolated test service."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

BASELINE = "3da18b230bedbc6d4f1195b6c19f0c42ba8e4b78"
ROOT = Path(__file__).resolve().parents[1]
DOMAINS = Path(__file__).with_name("session_cases") / "domains.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    # Both committed and working-tree changes to the decision code invalidate this baseline.
    subprocess.run(
        ["git", "diff", "--quiet", BASELINE, "--", "short_video_platform"], cwd=ROOT, check=True
    )
    domains = json.loads(DOMAINS.read_text())
    with TemporaryDirectory() as staging:
        env = {**os.environ, "SESSION_EVAL_EXPORT_DIR": staging}
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/test_session_eval.py"],
            cwd=ROOT,
            env=env,
            check=True,
        )
        cases = []
        for name in domains:
            cases.extend(json.loads((Path(staging) / f"{name}.json").read_text()))
        result = {
            "schema_version": 1,
            "baseline": BASELINE,
            "source_kind": "synthetic",
            "description": "Development scenarios with playable synthetic test cards and scripted events.",
            "cases": cases,
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=args.output.parent) as workspace:
            output = Path(workspace) / "observations.json"
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            output.replace(args.output)
    print(f"{len(cases)} paired branches saved to {args.output}")


if __name__ == "__main__":
    main()
