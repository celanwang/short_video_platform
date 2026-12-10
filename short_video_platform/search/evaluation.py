import json
from pathlib import Path

from pydantic import BaseModel, Field, model_validator


class Answer(BaseModel):
    video_id: str = Field(min_length=1)
    answer_ms: tuple[int, int]
    start_ms: tuple[int, int]

    @model_validator(mode="after")
    def validate_ranges(self):
        left, right = self.answer_ms
        earliest, latest = self.start_ms
        if not (0 <= left < right and 0 <= earliest <= latest < right):
            raise ValueError("invalid answer interval or playback start range")
        return self


class Example(BaseModel):
    id: str
    group: str
    split: str
    query: str
    answers: list[Answer]


def load_examples(path=None):
    path = path or Path(__file__).with_name("evaluation") / "queries.jsonl"
    examples, groups, ids = [], {}, set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        example = Example.model_validate(json.loads(line))
        if example.id in ids or example.split not in {"development", "holdout"}:
            raise ValueError(f"invalid sample ID or split: {example.id}")
        if groups.setdefault(example.group, example.split) != example.split:
            raise ValueError(f"paraphrase group crosses splits: {example.group}")
        ids.add(example.id)
        examples.append(example)
    return examples


def candidate_satisfies(hit, answer):
    if hit["video_id"] != answer.video_id:
        return False
    left, right = hit.get("start_ms", 0), hit.get("end_ms", hit["duration_ms"])
    expected_left, expected_right = answer.answer_ms
    intersection = max(0, min(right, expected_right) - max(left, expected_left))
    union = max(right, expected_right) - min(left, expected_left)
    return 2 * intersection >= union


def candidate_summary(hit):
    return {
        "id": hit["search_id"], "video_id": hit["video_id"], "version": hit["content_version"],
        "interval_ms": [hit.get("start_ms", 0), hit.get("end_ms", hit["duration_ms"])],
        "channels": hit["channels"],
    }


def measure(rows):
    from math import ceil

    answerable = [row for row in rows if row["answerable"]]
    unanswered = [row for row in rows if not row["answerable"]]
    latencies = sorted(duration for row in rows for duration in row["latencies_ms"])
    return {
        "samples": len(rows),
        "answerable": len(answerable),
        "unanswerable": len(unanswered),
        "answer_in_candidates": sum(row["candidate_found"] for row in answerable),
        "answer_passed_filter": sum(row["answer_passed_filter"] for row in answerable),
        "directly_playable_first": sum(row["first_playable"] for row in answerable),
        "first_video_right_start_wrong": sum(row["first_video_only"] for row in answerable),
        "false_returns": sum(row["first"] is not None for row in unanswered),
        "latency_samples": len(latencies),
        "p95_ms": round(latencies[ceil(0.95 * len(latencies)) - 1], 2) if latencies else None,
    }


def example_row(example, hits, matches, top):
    matching_first = [
        answer for answer in example.answers if top and top.hit["video_id"] == answer.video_id
    ]
    playable = any(answer.start_ms[0] <= top.start_ms <= answer.start_ms[1]
                   for answer in matching_first)
    return {
        "id": example.id, "query": example.query, "split": example.split,
        "answerable": bool(example.answers),
        "candidate_found": any(candidate_satisfies(hit, answer)
                               for hit in hits for answer in example.answers),
        "answer_passed_filter": any(candidate_satisfies(match.hit, answer)
                                    for match in matches for answer in example.answers),
        "first_playable": playable, "first_video_only": bool(matching_first) and not playable,
        "first": {"video_id": top.hit["video_id"], "start_ms": top.start_ms} if top else None,
        "answers": [answer.model_dump(mode="json") for answer in example.answers],
        "candidates": [candidate_summary(hit) for hit in hits],
        "admitted": [match.hit["search_id"] for match in matches],
        "verification": {match.hit["search_id"]: match.evidence["verification"]
                         for match in matches if "verification" in match.evidence},
        "latencies_ms": [],
    }


def run_evaluation(conn, modes, *, limit, repeats, reranking=False, split=None,
                   verifiers=("action",)):
    from time import perf_counter

    from .models import RERANKER
    from .query import prepare
    from .ranking import MODEL_LOGIT_THRESHOLD, best_per_video, match_candidates, rank_matches
    from .recall import retrieve

    examples = [example for example in load_examples() if split is None or example.split == split]
    report = {"budget": limit, "repeats": repeats, "index": None, "strategies": {}}
    if "model" in verifiers:
        report["verification_model"] = {"version": RERANKER.version, "min_logit": MODEL_LOGIT_THRESHOLD}

    for mode in modes:
        strategies = {}
        for verifier in verifiers:
            name = mode + (f":{verifier}" if verifiers != ("action",) else "")
            strategies[(verifier, False)] = name
            if reranking:
                strategies[(verifier, True)] = name + "+rerank"
        rows = {name: {} for name in strategies.values()}
        for _ in range(repeats):
            for example in examples:
                plan = prepare(example.query)
                started = perf_counter()
                recalled = retrieve(conn, plan, limit=limit, mode=mode)
                recall_ms = (perf_counter() - started) * 1000
                if recalled.degradations:
                    raise RuntimeError(f"{mode} evaluation degraded: {recalled.degradations}")
                report["index"] = recalled.index
                for verifier in verifiers:
                    started = perf_counter()
                    matches = match_candidates(plan, recalled.hits, recalled.actual, verifier=verifier)
                    filter_ms = (perf_counter() - started) * 1000
                    for enabled in (False, True) if reranking else (False,):
                        started = perf_counter()
                        ranked, details = rank_matches(plan, matches, enabled)
                        if "degradation" in details:
                            raise RuntimeError(f"reranker evaluation degraded: {details['degradation']}")
                        top = next(iter(best_per_video(ranked)), None)
                        elapsed = recall_ms + filter_ms + (perf_counter() - started) * 1000
                        evaluated = rows[strategies[(verifier, enabled)]]
                        if example.id not in evaluated:
                            evaluated[example.id] = example_row(example, recalled.hits, matches, top)
                        evaluated[example.id]["latencies_ms"].append(round(elapsed, 3))

        for strategy, evaluated in rows.items():
            samples = list(evaluated.values())
            report["strategies"][strategy] = {
                "all": measure(samples),
                "development": measure([row for row in samples if row["split"] == "development"]),
                "holdout": measure([row for row in samples if row["split"] == "holdout"]),
                "examples": samples,
            }
    return report
