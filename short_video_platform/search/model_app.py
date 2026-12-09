"""Opt-in local PyTorch inference process for search experiments."""

from functools import lru_cache
import os

from fastapi import FastAPI
from pydantic import BaseModel, Field, StringConstraints
import torch
from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer
from typing import Annotated

from .models import EMBEDDING, QUERY_PREFIX, RERANKER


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


@lru_cache(maxsize=2)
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

    return app


def prepare_models():
    from huggingface_hub import snapshot_download

    for model in (EMBEDDING, RERANKER):
        snapshot_download(model.name, revision=model.revision, allow_patterns=[
            "*.json", "*.txt", "*.model", "model.safetensors",
        ])
