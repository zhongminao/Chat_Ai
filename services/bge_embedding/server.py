"""CPU-only BGE-M3 dense embeddings for Skill indexing and queries."""

from contextlib import asynccontextmanager
from pathlib import Path
import os
from threading import Lock

from fastapi import FastAPI
from pydantic import BaseModel, Field
import torch
from transformers import AutoModel, AutoTokenizer

MODEL_DIR = Path(os.environ.get("BGE_EMBED_MODEL_DIR", Path.home() / "mydisk/models/bge-m3"))
MAX_TOKENS = 1024
BATCH_SIZE = 4
inference_lock = Lock()


@asynccontextmanager
async def lifespan(app):
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    revision = (MODEL_DIR / "source-revision.txt").read_text().strip()
    app.state.signature = f"BAAI/bge-m3@{revision}:cls-l2-{MAX_TOKENS}"
    app.state.tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR, local_files_only=True)
    app.state.model = AutoModel.from_pretrained(
        MODEL_DIR, local_files_only=True, dtype=torch.float32, attn_implementation="sdpa",
    ).eval().to("cpu")
    yield


app = FastAPI(lifespan=lifespan)


class EmbeddingRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=BATCH_SIZE)


@app.get("/health")
def health():
    return {"signature": app.state.signature, "device": "cpu", "dimensions": 1024}


@app.post("/embed")
def embed(request: EmbeddingRequest):
    encoded = app.state.tokenizer(
        [text[:8192] for text in request.texts], padding=True, truncation=True,
        max_length=MAX_TOKENS, return_tensors="pt",
    )
    with inference_lock, torch.inference_mode():
        vectors = app.state.model(**encoded).last_hidden_state[:, 0].float()
        normalized = torch.nn.functional.normalize(vectors, dim=1).tolist()
    return {"signature": app.state.signature, "vectors": normalized}
