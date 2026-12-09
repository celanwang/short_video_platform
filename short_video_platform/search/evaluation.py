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
