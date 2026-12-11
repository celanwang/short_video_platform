from dataclasses import dataclass, replace
import re

from .documented_facts import match_documented_facts
from .index import passage
from .lexical import terms
from .lubrication import documented_application
from .models import ModelUnavailable, RERANKER, rerank
from .outcomes import documented_outcome, requested_outcome
from .price import match_price
from .query import CONTENT_TYPES, resolved_specification_subject, supports_facts
from .specifications import SPECIFICATION_QUESTIONS, match_specifications


_STOP = set(terms("完整 从头 全程 教程 一遍 怎么 怎样 如何 步骤 想看 这个 这款 相关"))
VERIFIERS = ("legacy", "action", "model")
# Fixed operating point for the diagnostic model arm, without tuning on the holdout.
MODEL_LOGIT_THRESHOLD = 0.0
_PROCEDURE = re.compile(r"搭(建|帐|外帐)|撑.{0,2}帐|演示")


@dataclass(frozen=True)
class Match:
    hit: dict
    evidence: dict
    score: float

    @property
    def start_ms(self):
        return self.evidence["start_ms"]


def match_candidates(plan, hits, strategy, *, verifier="action"):
    # BGE's normalized similarities cluster high. An explicit threshold still
    # allows semantic-only candidates to compete without admitting all neighbors.
    verification_text = plan.verification or plan.retrieval
    query_terms = set(terms(verification_text)) - _STOP
    content_type = CONTENT_TYPES.get(plan.content_type)
    subject_terms = set(terms(content_type.sub(" ", verification_text))) - _STOP if content_type else set()
    asks_price = "price" in plan.facts
    required_specs = tuple(fact for fact in plan.facts if fact in SPECIFICATION_QUESTIONS)
    spec_subject = resolved_specification_subject(plan) if required_specs else None
    price_subject = plan.price_subject or spec_subject
    if (asks_price and not price_subject) or (required_specs and not spec_subject):
        return []
    watched = (plan.context or {}).get("evidence")
    watched_terms = set(terms(f"{watched['transcript']} {watched['action']}")) - _STOP if watched else set()
    goal = requested_outcome(plan.original) if verifier != "legacy" and not plan.facts else ""
    lubrication = plan.lubrication_subject if verifier == "action" else None
    needs_action = not plan.facts and (plan.scope == "action" or lubrication or bool(goal and plan.scope != "whole"))
    logit_by_id = {}
    if verifier == "model" and needs_action:
        segments = [hit for hit in hits if "segment_id" in hit]
        if segments:
            passages = ["。".join(filter(None, (hit.get("transcript"), hit.get("action"))))
                        for hit in segments]
            logits = rerank(plan.original, passages)
            logit_by_id = {hit["search_id"]: logit for hit, logit in zip(segments, logits, strict=True)}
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
        if watched_terms and not watched_overlap and not plan.facts:
            continue
        price_evidence = None
        specifications = {}
        documented = {}
        if plan.facts:
            # A newline is a source boundary. A product label from a title or
            # action field cannot attach itself to a bare amount in another.
            # Titles drive recall. Segment annotations and an explicitly
            # named catalogue description can independently substantiate a quote.
            sources = fields if segment else {"description": fields["description"]}
            trusted = "\n".join(sources.values())
            if plan.documented_facts:
                documented = match_documented_facts(plan.documented_facts, sources)
            if asks_price:
                quote = match_price(price_subject, trusted)
                if quote is None:
                    continue
                price_evidence = {
                    **quote, "field": next(key for key, value in sources.items() if quote["text"] in value),
                }
            if required_specs:
                specifications = {
                    attribute: {**claim, "field": next(key for key, value in sources.items()
                                                       if claim["text"] in value)}
                    for attribute, claim in match_specifications(spec_subject, trusted,
                                                                 facts=required_specs).items()
                }
        channels = hit["channels"]
        similarity = channels.get("vector", {}).get("score", 0)
        semantic = similarity >= 0.73
        verification = None
        if lubrication:
            verification = documented_application(lubrication, fields) if segment else None
            if not verification:
                continue
        elif segment and needs_action and verifier == "action" and goal:
            verification = documented_outcome(goal, fields["action"])
        if needs_action and verifier == "model":
            logit = logit_by_id.get(hit["search_id"])
            if logit is None or logit < MODEL_LOGIT_THRESHOLD:
                continue
            verification = {"method": "pair_logit", "model": RERANKER.version, "logit": logit}
        if not supports_facts(plan, evidence, price_evidence=price_evidence, specifications=specifications,
                              documented_evidence=documented) or not (
            overlap or semantic or verification or price_evidence or specifications or documented
        ):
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
        if needs_action and (not segment or (
            len(overlap) < min(2, len(query_terms)) and not (semantic or verification)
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
            **({"verification": verification} if verification else {}),
            **({"price": price_evidence} if price_evidence else {}),
            **({"specifications": specifications} if specifications else {}),
            **({"documented_facts": documented} if documented else {}),
            **({"context_term_overlap": sorted(watched_overlap)} if watched else {}),
        }, score))
    return sorted(matches, key=lambda match: (
        bool(plan.facts) and match.evidence["segment_id"] is None,
        match.evidence.get("verification", {}).get("method") != "action_outcome",
        -match.score, match.hit["search_id"],
    ))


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
