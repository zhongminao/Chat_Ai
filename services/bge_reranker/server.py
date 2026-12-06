"""Serve the local BGE reranker and return the best source passage per document."""

import os
import re
from bisect import bisect_left, bisect_right
from pathlib import Path
from threading import Lock

import torch
from fastapi import FastAPI
from pydantic import BaseModel, Field
from transformers import AutoModelForSequenceClassification, AutoTokenizer

MODEL_DIR = Path(os.environ.get(
    "BGE_MODEL_DIR", Path.home() / "mydisk/models/bge-reranker-v2-m3",
))
MAX_TOKENS = 2048
BATCH_SIZE = 8

tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR, local_files_only=True)
model = AutoModelForSequenceClassification.from_pretrained(
    MODEL_DIR, dtype=torch.float16, attn_implementation="sdpa", local_files_only=True,
).eval().to("cuda")
app = FastAPI()
gpu = Lock()


class Document(BaseModel):
    title: str = ""
    text: str = Field(min_length=1)


class RerankRequest(BaseModel):
    query: str = Field(min_length=1)
    documents: list[Document] = Field(min_length=1, max_length=50)


def passages(query_ids: list[int], document: Document):
    title = tokenizer.encode(document.title, add_special_tokens=False)[:128]
    start_token, end_token = tokenizer.bos_token_id, tokenizer.eos_token_id
    # XLM-R pair format: <s> query </s></s> title and passage </s>.
    prefix = [start_token, *query_ids, end_token, end_token, *title]
    capacity = MAX_TOKENS - len(prefix) - 1
    encoded = tokenizer(document.text, add_special_tokens=False, return_offsets_mapping=True,
                        verbose=False)
    ids, offsets = encoded.input_ids, encoded.offset_mapping
    positions = [start for start, _ in offsets]
    breaks = [
        bisect_left(positions, match.end())
        for match in re.finditer(r"\n[ \t]*\n", document.text)
    ]
    if not ids:
        yield [*prefix, end_token], 0, len(document.text)
        return
    start = 0
    while start < len(ids):
        end = min(start + capacity, len(ids))
        if end < len(ids):
            at = bisect_right(breaks, end)
            if at and breaks[at - 1] >= start + capacity // 2:
                end = breaks[at - 1]
        yield [*prefix, *ids[start:end], end_token], offsets[start][0], offsets[end - 1][1]
        start = end


@app.get("/health")
def health():
    return {"model": "BAAI/bge-reranker-v2-m3", "max_tokens": MAX_TOKENS, "batch_size": BATCH_SIZE}


@app.post("/rerank")
def rerank(request: RerankRequest):
    query_ids = tokenizer.encode(request.query, add_special_tokens=False)[:512]
    inputs = [
        (index, ids, start, end)
        for index, document in enumerate(request.documents)
        for ids, start, end in passages(query_ids, document)
    ]
    inputs.sort(key=lambda item: len(item[1]))
    best = {}
    with gpu, torch.inference_mode():
        for start in range(0, len(inputs), BATCH_SIZE):
            batch = inputs[start:start + BATCH_SIZE]
            enc = tokenizer.pad(
                {"input_ids": [item[1] for item in batch]}, padding=True, return_tensors="pt",
            ).to("cuda")
            scores = model(**enc).logits.float().flatten().tolist()
            for (index, _, left, right), score in zip(batch, scores, strict=True):
                if index not in best or (score, -left) > (best[index]["score"], -best[index]["start"]):
                    best[index] = {"index": index, "score": score, "start": left, "end": right}
    return {"results": sorted(best.values(), key=lambda row: (-row["score"], row["index"]))}
