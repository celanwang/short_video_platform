from dataclasses import dataclass
import re

from .lexical import terms
from .query import supports_facts


_STOP = set(terms("完整 从头 全程 教程 一遍 怎么 怎样 如何 步骤 想看 这个 这款 相关"))
_PROCEDURE = re.compile(r"教程|搭(建|帐|外帐)|撑.{0,2}帐|入门|教学|步骤|演示")


@dataclass(frozen=True)
class Match:
    hit: dict
    evidence: dict
    score: float

    @property
    def start_ms(self):
        return self.evidence["start_ms"]


def match_candidates(plan, hits):
    query_terms = set(terms(plan.retrieval)) - _STOP
    matches = []
    for hit in hits:
        segment = "segment_id" in hit
        fields = {"transcript": hit.get("transcript", ""), "action": hit.get("action", "")}
        if not segment:
            fields = {"title": hit["title"], "description": hit.get("description", "")}
        evidence = " ".join(value for value in fields.values() if value)
        overlap = query_terms.intersection(terms(evidence))
        if not supports_facts(plan, evidence) or not overlap:
            continue
        if plan.scope == "whole" and (segment or not _PROCEDURE.search(evidence)):
            continue
        if plan.scope == "action" and not plan.facts and (not segment or (
            len(overlap) < min(2, len(query_terms))
        )):
            continue
        score = hit["score"] + len(overlap) + (1.0 if segment and plan.scope == "action" else 0)
        matches.append(Match(hit, {
            "segment_id": hit.get("segment_id"),
            "start_ms": hit.get("start_ms", 0),
            "end_ms": hit.get("end_ms", hit["duration_ms"]),
            "fields": {key: value for key, value in fields.items() if value},
            "term_overlap": sorted(overlap),
            "rank_features": hit.get("matchfeatures", {}),
        }, score))
    return sorted(matches, key=lambda match: (-match.score, match.hit["search_id"]))


def best_per_video(matches):
    chosen = {}
    for match in matches:
        chosen.setdefault(match.hit["video_id"], match)
    return list(chosen.values())
