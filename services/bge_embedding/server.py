"""BGE-M3 dense embeddings for Skill indexing and queries."""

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
BATCH_SIZE = int(os.environ.get("BGE_EMBED_BATCH_SIZE", "4"))
inference_lock = Lock()


@asynccontextmanager
async def lifespan(app):
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    revision = (MODEL_DIR / "source-revision.txt").read_text().strip()
    app.state.signature = f"BAAI/bge-m3@{revision}:cls-l2-{MAX_TOKENS}"
    app.state.device = torch.device(os.environ.get("BGE_EMBED_DEVICE", "cpu"))
    app.state.tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR, local_files_only=True)
    app.state.model = AutoModel.from_pretrained(
        MODEL_DIR, local_files_only=True, dtype=torch.float32, attn_implementation="sdpa",
    ).eval().to(app.state.device)
    yield


app = FastAPI(lifespan=lifespan)


class EmbeddingRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=BATCH_SIZE)


@app.get("/health")
def health():
    device = app.state.device
    status = {"signature": app.state.signature, "device": str(device),
              "dimensions": 1024, "max_batch_size": BATCH_SIZE}
    if device.type == "cuda":
        status["cuda_peak_allocated_bytes"] = torch.cuda.max_memory_allocated(device)
        status["cuda_peak_reserved_bytes"] = torch.cuda.max_memory_reserved(device)
    return status


@app.post("/embed")
def embed(request: EmbeddingRequest):
    encoded = app.state.tokenizer(
        [text[:8192] for text in request.texts], padding=True, truncation=True,
        max_length=MAX_TOKENS, return_tensors="pt",
    ).to(app.state.device)
    with inference_lock, torch.inference_mode():
        vectors = app.state.model(**encoded).last_hidden_state[:, 0].float()
        normalized = torch.nn.functional.normalize(vectors, dim=1).cpu().tolist()
    return {"signature": app.state.signature, "vectors": normalized}
