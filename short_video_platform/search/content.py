from dataclasses import dataclass
from hashlib import sha256
import json


@dataclass(frozen=True)
class Segment:
    id: str
    start_ms: int
    end_ms: int
    transcript: str
    action: str

    @classmethod
    def from_record(cls, record):
        transcript = record.get("text", "")
        action = record.get("action", "")
        start, end = int(record["start_ms"]), int(record["end_ms"])
        legacy_key = json.dumps([start, end, transcript, action], ensure_ascii=False)
        return cls(record.get("id") or "legacy-" + sha256(legacy_key.encode()).hexdigest(),
                   start, end, transcript, action)
