from dataclasses import dataclass, replace
import re

from .index import passage
from .lexical import terms
from .models import ModelUnavailable, RERANKER, rerank
from .query import CONTENT_TYPES, supports_facts


_STOP = set(terms("完整 从头 全程 教程 一遍 怎么 怎样 如何 步骤 想看 这个 这款 相关"))
_PROCEDURE = re.compile(r"搭(建|帐|外帐)|撑.{0,2}帐|演示")


@dataclass(frozen=True)
class Match:
    hit: dict
    evidence: dict
    score: float

    @property
    def start_ms(self):
        return self.evidence["start_ms"]


def match_candidates(plan, hits, strategy):
    # BGE's normalized similarities cluster high. An explicit threshold still
    # allows semantic-only candidates to compete without admitting all neighbors.
    verification = plan.verification or plan.retrieval
    query_terms = set(terms(verification)) - _STOP
    content_type = CONTENT_TYPES.get(plan.content_type)
    subject_terms = set(terms(content_type.sub(" ", verification))) - _STOP if content_type else set()
    watched = (plan.context or {}).get("evidence")
    watched_terms = set(terms(f"{watched['transcript']} {watched['action']}")) - _STOP if watched else set()
    matches = []
    for hit in hits:
        segment = "segment_id" in hit
        fields = {"transcript": hit.get("transcript", ""), "action": hit.get("action", "")}
        if not segment:
            fields = {"title": hit["title"], "description": hit.get("description", "")}
        evidence = " ".join(value for value in fields.values() if value)
        evidence_terms = set(terms(evidence))
        overlap = query_terms & evidence_terms
        watched_overlap = watched_terms & evidence_terms
        if watched_terms and not watched_overlap:
            continue
        channels = hit["channels"]
        similarity = channels.get("vector", {}).get("score", 0)
        semantic = similarity >= 0.73
        if not supports_facts(plan, evidence) or not (overlap or semantic):
            continue
        if plan.scope == "whole":
            if segment or not query_terms:
                continue
            if content_type and not content_type.search(evidence) and not (
                plan.content_type == "tutorial" and _PROCEDURE.search(evidence)
            ):
                continue
            if subject_terms and not subject_terms.intersection(evidence_terms):
                continue
        if plan.scope == "action" and not plan.facts and (not segment or (
            len(overlap) < min(2, len(query_terms)) and not semantic
        )):
            continue
        relevance = {
            "lexical": hit["score"], "vector": 6 * similarity, "hybrid": 120 * hit["fusion_score"],
        }[strategy]
        score = relevance + len(overlap) + (1.0 if segment and plan.scope == "action" else 0)
        matches.append(Match(hit, {
            "segment_id": hit.get("segment_id"),
            "start_ms": hit.get("start_ms", 0),
            "end_ms": hit.get("end_ms", hit["duration_ms"]),
            "fields": {key: value for key, value in fields.items() if value},
            "term_overlap": sorted(overlap),
            "rank_features": hit.get("matchfeatures", {}),
            "channels": channels,
            "fusion_score": hit["fusion_score"] if strategy == "hybrid" else None,
            **({"context_term_overlap": sorted(watched_overlap)} if watched else {}),
        }, score))
    return sorted(matches, key=lambda match: (-match.score, match.hit["search_id"]))


def best_per_video(matches):
    chosen = {}
    for match in matches:
        chosen.setdefault(match.hit["video_id"], match)
    return list(chosen.values())


def rank_matches(plan, matches, reranking):
    if not reranking or not matches:
        return matches, {"requested": reranking, "used": False}
    try:
        scores = rerank(plan.original, [passage(match.hit) for match in matches])
    except ModelUnavailable as exc:
        return matches, {"requested": True, "used": False, "degradation": str(exc)}
    rescored = []
    for match, score in zip(matches, scores, strict=True):
        evidence = {**match.evidence, "baseline_score": match.score, "reranker_score": score}
        rescored.append(replace(match, evidence=evidence, score=score))
    rescored.sort(key=lambda match: (-match.score, match.hit["search_id"]))
    return rescored, {"requested": True, "used": True, "model": RERANKER.version}
