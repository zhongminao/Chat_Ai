"""Content-free counters at the upstream read and downstream ASGI send boundaries."""
from dataclasses import dataclass, field
import json
import logging
import re
from time import monotonic_ns
from uuid import uuid4


HEADER = b"x-chatai-stream-id"
# Exactly the canonical form sent by ModelHttpClient. Do not trust it for auth.
UUID4 = re.compile(rb"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
logger = logging.getLogger("uvicorn.error.model_stream.gateway")


def request_id(headers):
    candidate = None
    for key, value in headers:
        if key.lower() == HEADER:
            if candidate is not None or UUID4.fullmatch(value) is None:
                break
            candidate = value
    else:
        if candidate is not None:
            return candidate.decode("ascii")
    return uuid4().hex


@dataclass
class BodyTiming:
    first_ns: int | None = None
    last_ns: int | None = None
    max_gap_ns: int | None = None
    count: int = 0
    bytes: int = 0

    def record(self, size):
        if not size:
            return
        now = monotonic_ns()
        if self.last_ns is None:
            self.first_ns = now
        else:
            self.max_gap_ns = max(self.max_gap_ns or 0, now - self.last_ns)
        self.last_ns = now
        self.count += 1
        self.bytes += size


@dataclass
class GatewayStreamTiming:
    protocol: str
    request_id: str
    start_ns: int = field(default_factory=lambda: monotonic_ns())
    upstream: BodyTiming = field(default_factory=BodyTiming)
    downstream: BodyTiming = field(default_factory=BodyTiming)
    upstream_status: int | None = None
    downstream_status: int | None = None
    downstream_complete: bool = False
    outcome: str | None = None

    def report(self):
        if not logger.isEnabledFor(logging.INFO):
            return

        def ms(duration):
            return round(duration / 1_000_000, 3) if duration is not None else None

        def first(timing):
            return ms(timing.first_ns - self.start_ns) if timing.first_ns is not None else None

        outcome = self.outcome
        if outcome is None:
            if not self.downstream_complete:
                outcome = "cancelled"
            elif 200 <= self.downstream_status < 300:
                outcome = "completed"
            else:
                outcome = "http_error"
        logger.info("model_stream %s", json.dumps({
            "request_id": self.request_id,
            "protocol": self.protocol,
            "outcome": outcome,
            "upstream_status": self.upstream_status,
            "downstream_status": self.downstream_status,
            "elapsed_ms": ms(monotonic_ns() - self.start_ns),
            "first_upstream_raw_body_ms": first(self.upstream),
            "first_downstream_body_complete_ms": first(self.downstream),
            "max_upstream_raw_body_gap_ms": ms(self.upstream.max_gap_ns),
            "max_downstream_body_gap_ms": ms(self.downstream.max_gap_ns),
            "upstream_raw_body_bytes": self.upstream.bytes,
            "upstream_raw_body_count": self.upstream.count,
            "downstream_body_bytes": self.downstream.bytes,
            "downstream_body_count": self.downstream.count,
        }, separators=(",", ":")))
