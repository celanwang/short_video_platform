"""Opt-in local PyTorch inference process for search experiments."""

from functools import lru_cache
import os

from fastapi import FastAPI
from pydantic import BaseModel, Field, StringConstraints
import torch
from transformers import (
    AutoModel, AutoModelForCausalLM, AutoModelForSequenceClassification, AutoTokenizer,
)
from typing import Annotated

from .models import EMBEDDING, QUERY_PREFIX, RERANKER, REWRITER


class EmbedRequest(BaseModel):
    texts: list[Annotated[str, StringConstraints(min_length=1, max_length=100_000)]] = Field(
        min_length=1, max_length=32,
    )
    query: bool = False


class RerankRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    passages: list[Annotated[str, StringConstraints(min_length=1, max_length=100_000)]] = Field(
        min_length=1, max_length=32,
    )


class RewriteRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    title: str = Field(max_length=400)
    transcript: str = Field(max_length=1000)
    action: str = Field(max_length=1000)


@lru_cache(maxsize=3)
def load(model, model_type):
    options = {"revision": model.revision, "local_files_only": True}
    tokenizer = AutoTokenizer.from_pretrained(model.name, **options)
    network = model_type.from_pretrained(model.name, use_safetensors=True, **options).eval()
    return tokenizer, network


def app_factory():
    torch.set_num_threads(max(1, int(os.environ.get("SEARCH_MODEL_THREADS", "4"))))
    app = FastAPI(title="Local video search models")

    @app.post("/embed")
    def embed(body: EmbedRequest):
        tokenizer, network = load(EMBEDDING, AutoModel)
        texts = [QUERY_PREFIX + text for text in body.texts] if body.query else body.texts
        tokens = tokenizer(texts, return_tensors="pt", padding=True, truncation=True, max_length=512)
        with torch.inference_mode():
            cls = network(**tokens).last_hidden_state[:, 0]
            vectors = torch.nn.functional.normalize(cls, p=2, dim=1).tolist()
        return {"version": EMBEDDING.version, "vectors": vectors}

    @app.post("/rerank")
    def rank(body: RerankRequest):
        tokenizer, network = load(RERANKER, AutoModelForSequenceClassification)
        tokens = tokenizer([body.query] * len(body.passages), body.passages, return_tensors="pt",
                           padding=True, truncation=True, max_length=512)
        with torch.inference_mode():
            scores = network(**tokens).logits.flatten().tolist()
        return {"version": RERANKER.version, "scores": scores}

    @app.post("/rewrite")
    def rewrite(body: RewriteRequest):
        tokenizer, network = load(REWRITER, AutoModelForCausalLM)
        messages = [
            {"role": "system", "content":
                "为中文视频检索改写指代问题。只输出搜索短语。"
                "从视频标题、字幕或动作描述中照抄关键词，空格分隔。不回答问题，不添加时间和型号。"},
            {"role": "user", "content":
                f"原问题：{body.query}\n标题：{body.title}\n字幕：{body.transcript}\n动作：{body.action}"},
        ]
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        tokens = tokenizer(prompt, return_tensors="pt")
        with torch.inference_mode():
            generated = network.generate(**tokens, max_new_tokens=32, do_sample=False, temperature=None,
                                         top_k=None, top_p=None)
        text = tokenizer.decode(generated[0, tokens.input_ids.shape[-1]:], skip_special_tokens=True)
        return {"version": REWRITER.version, "query": text.strip()}

    return app


def prepare_models(include_rewriter=False):
    from huggingface_hub import snapshot_download

    models = (EMBEDDING, RERANKER, REWRITER) if include_rewriter else (EMBEDDING, RERANKER)
    for model in models:
        snapshot_download(model.name, revision=model.revision, allow_patterns=[
            "*.json", "*.txt", "*.model", "model.safetensors",
        ])
