"""HTTP client and pinned identities shared by the search and model processes."""

from dataclasses import dataclass
from math import isfinite
import os

import httpx


@dataclass(frozen=True)
class Model:
    name: str
    revision: str
    profile: str

    @property
    def version(self):
        return f"{self.name}@{self.revision}/{self.profile}"


EMBEDDING = Model("BAAI/bge-small-zh-v1.5",
                  "7999e1d3359715c523056ef9478215996d62a620", "cls-l2-512-zh-v1")
RERANKER = Model("BAAI/bge-reranker-base",
                 "2cfc18c9415c912f9d8155881c133215df768a70", "pair-logit-512-v1")
REWRITER = Model("Qwen/Qwen2.5-0.5B-Instruct",
                 "7ae557604adf67be50417f59c2c2f167def9a775", "greedy-32-v1")
BAILIAN_REWRITER = "qwen3.8-flash"
BAILIAN_MODEL_ID = f"dashscope/{BAILIAN_REWRITER}"
BAILIAN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
EMBEDDING_SIZE = 512
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


class ModelUnavailable(RuntimeError):
    pass


def model_request(path, payload, *, timeout, url=None, headers=None):
    url = url or os.environ.get("SEARCH_MODEL_URL")
    if not url:
        raise ModelUnavailable("model_service_not_configured")
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.post(url.rstrip("/") + path, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
    except httpx.TimeoutException as exc:
        raise ModelUnavailable("model_timeout") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise ModelUnavailable("model_service_unavailable") from exc


def rewrite_messages(*, query, title, transcript, action):
    return [
        {"role": "system", "content":
            "为中文视频检索改写指代问题。只输出搜索短语。"
            "从视频标题、字幕或动作描述中照抄关键词，空格分隔。不回答问题，不添加时间和型号。"},
        {"role": "user", "content":
            f"原问题：{query}\n标题：{title}\n字幕：{transcript}\n动作：{action}"},
    ]


def bailian_rewrite(body, *, api_key, timeout):
    payload = {
        "model": BAILIAN_REWRITER,
        "messages": rewrite_messages(**body),
        "enable_thinking": False,
        "temperature": 0,
        "max_tokens": 32,
    }
    url = os.environ.get("DASHSCOPE_BASE_URL") or BAILIAN_BASE_URL
    data = model_request("/chat/completions", payload, timeout=timeout, url=url,
                         headers={"Authorization": f"Bearer {api_key}"})
    try:
        query = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ModelUnavailable("invalid_rewrite_response") from exc
    if not isinstance(query, str) or not query.strip():
        raise ModelUnavailable("invalid_rewrite_response")
    result = {"version": BAILIAN_MODEL_ID, "query": query.strip()}
    served = data.get("model")
    if isinstance(served, str) and served.strip():
        result["served_model"] = served.strip()[:200]
    return result


def embeddings(texts, *, query=False, timeout=1):
    data = model_request("/embed", {"texts": texts, "query": query}, timeout=timeout)
    try:
        result = data["vectors"]
        if data["version"] == EMBEDDING.version and len(result) == len(texts) and all(
            len(vector) == EMBEDDING_SIZE and all(isfinite(x) for x in vector)
            and 0.99 <= sum(x * x for x in vector) <= 1.01 for vector in result
        ):
            return result
    except (KeyError, TypeError, ValueError):
        pass
    raise ModelUnavailable("invalid_embedding_response")


def rerank(query, passages, *, timeout=2):
    data = model_request("/rerank", {"query": query, "passages": passages}, timeout=timeout)
    try:
        scores = data["scores"]
        if data["version"] == RERANKER.version and len(scores) == len(passages) and all(
            isfinite(score) for score in scores
        ):
            return scores
    except (KeyError, TypeError, ValueError):
        pass
    raise ModelUnavailable("invalid_reranker_response")
