from dataclasses import dataclass
import os

from .index import active_generation
from .lexical import terms
from .models import EMBEDDING, ModelUnavailable, embeddings
from .vespa_client import IndexUnavailable, Vespa, namespace


MODES = ("lexical", "vector", "hybrid")
RRF_K = 60


@dataclass(frozen=True)
class Recall:
    index: dict
    hits: list[dict]
    requested: str
    actual: str
    degradations: dict[str, str]


def fuse(channels, limit):
    merged = {}
    for channel, hits in channels.items():
        for rank, hit in enumerate(hits, 1):
            key = hit["search_id"]
            item = merged.setdefault(key, {**hit, "channels": {}, "fusion_score": 0.0})
            item["channels"][channel] = {"rank": rank, "score": hit["score"]}
            item["fusion_score"] += 1 / (RRF_K + rank)
            if channel == "lexical":
                item["matchfeatures"] = hit.get("matchfeatures", {})
    if len(channels) == 1:
        return list(merged.values())[:limit]
    return sorted(merged.values(), key=lambda hit: (-hit["fusion_score"], hit["search_id"]))[:limit]


def retrieve(conn, plan, *, limit=12, mode=None):
    mode = mode or os.environ.get("SEARCH_RECALL", "lexical")
    if mode not in MODES:
        raise ValueError(f"invalid SEARCH_RECALL mode: {mode}")
    name = namespace()
    index = active_generation(conn, name)
    generation = index["generation"]
    filters = {"limit": limit, "max_duration_ms": plan.max_duration_ms}
    channels, degradations = {}, {}

    query_terms = tuple(dict.fromkeys(terms(plan.retrieval)))
    with Vespa() as vespa:
        vespa.check_generation(name, generation)
        lexical_error = None
        if mode in ("lexical", "hybrid"):
            try:
                channels["lexical"] = vespa.search(generation, query_terms, **filters)
            except IndexUnavailable as exc:
                if mode == "lexical":
                    raise
                lexical_error = exc
                degradations["lexical"] = str(exc)
        if mode in ("vector", "hybrid") and plan.retrieval:
            try:
                if index["embedding_version"] != EMBEDDING.version:
                    raise ModelUnavailable("embedding_index_not_available")
                vector = embeddings([plan.retrieval], query=True)[0]
                channels["vector"] = vespa.search(generation, vector=vector, **filters)
            except (IndexUnavailable, ModelUnavailable) as exc:
                degradations["vector"] = str(exc)
                if lexical_error is not None:
                    raise lexical_error from exc
                if mode == "vector":
                    channels["lexical"] = vespa.search(generation, query_terms, **filters)

    actual = "hybrid" if len(channels) == 2 else next(iter(channels), mode)
    hits = fuse(channels, limit)
    return Recall(index, hits, mode, actual, degradations)
