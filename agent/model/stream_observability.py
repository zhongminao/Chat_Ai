"""Fixed-schema, content-free timing for model stream requests."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
from time import monotonic_ns
from uuid import uuid4

import httpx


HEADER = "X-ChatAI-Stream-ID"
# Uvicorn's logger has a handler in the default service configuration; enabling
# root or HTTP library INFO/DEBUG logging is not necessary to collect these.
logger = logging.getLogger("uvicorn.error.model_stream.agent")


@dataclass
class ModelStreamTiming:
    protocol: str
    request_id: str = field(default_factory=lambda: uuid4().hex)
    start_ns: int = field(default_factory=monotonic_ns)
    attempts: int = 0
    status: int | None = None
    raw_bytes: int = 0
    raw_count: int = 0
    decoded_count: int = 0
    first_raw_ns: int | None = None
    last_raw_ns: int | None = None
    max_raw_gap_ns: int | None = None
    first_decoded_ns: int | None = None
    first_chunk_ns: int | None = None
    first_text_ns: int | None = None

    def raw(self, size: int):
        if not size:
            return
        now = monotonic_ns()
        self.raw_bytes += size
        self.raw_count += 1
        if self.last_raw_ns is None:
            self.first_raw_ns = now
        else:
            self.max_raw_gap_ns = max(self.max_raw_gap_ns or 0, now - self.last_raw_ns)
        self.last_raw_ns = now

    def decoded(self):
        self.decoded_count += 1
        if self.first_decoded_ns is None:
            self.first_decoded_ns = monotonic_ns()

    def chunk(self, has_text: bool):
        if self.first_chunk_ns is None:
            self.first_chunk_ns = monotonic_ns()
        if has_text and self.first_text_ns is None:
            self.first_text_ns = monotonic_ns()

    def report(self, outcome: str):
        if not logger.isEnabledFor(logging.INFO):
            return

        def elapsed(at):
            return round((at - self.start_ns) / 1_000_000, 3) if at is not None else None

        logger.info("model_stream %s", json.dumps({
            "request_id": self.request_id,
            "protocol": self.protocol,
            "outcome": outcome,
            "http_status": self.status,
            "attempts": self.attempts,
            "elapsed_ms": elapsed(monotonic_ns()),
            "first_raw_body_ms": elapsed(self.first_raw_ns),
            "max_raw_body_gap_ms": (round(self.max_raw_gap_ns / 1_000_000, 3)
                                    if self.max_raw_gap_ns is not None else None),
            "raw_body_bytes": self.raw_bytes,
            "raw_body_count": self.raw_count,
            "decoded_count": self.decoded_count,
            "first_decoded_ms": elapsed(self.first_decoded_ns),
            "first_model_chunk_ms": elapsed(self.first_chunk_ns),
            "first_visible_text_ms": elapsed(self.first_text_ns),
        }, separators=(",", ":")))


opening: ContextVar[ModelStreamTiming | None] = ContextVar("opening_model_stream", default=None)


class _TimedBody(httpx.AsyncByteStream):
    def __init__(self, body: httpx.AsyncByteStream, timing: ModelStreamTiming):
        self.body = body
        self.timing = timing

    async def __aiter__(self):
        async for chunk in self.body:
            self.timing.raw(len(chunk))
            yield chunk

    async def aclose(self):
        await self.body.aclose()


async def request_started(request: httpx.Request):
    if (timing := opening.get()) is not None and request.headers.get(HEADER) == timing.request_id:
        timing.attempts += 1
        timing.status = None


async def response_started(response: httpx.Response):
    if (timing := opening.get()) is not None and response.request.headers.get(HEADER) == timing.request_id:
        timing.status = response.status_code
        # Successful stream bytes, before SSE or HTTP content decoding. Do not
        # count redirect bodies or SDK-read error bodies from previous attempts.
        if response.is_success and isinstance(response.stream, httpx.AsyncByteStream):
            response.stream = _TimedBody(response.stream, timing)
