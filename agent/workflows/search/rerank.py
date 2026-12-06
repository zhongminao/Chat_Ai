"""Apply the shared local BGE service to prepared search results."""

import logging
import math

import httpx

from ...core.cancellation import ExecutionContext

logger = logging.getLogger(__name__)


def rerank_results(payload: dict, query: str, url: str, context: ExecutionContext | None) -> None:
    rows = payload["results"]
    if context:
        context.cancellation.raise_if_cancelled()
    documents = [{"title": row.get("title") or "", "text": row["content"]} for row in rows]
    try:
        response = httpx.post(url, json={"query": query, "documents": documents},
                              timeout=httpx.Timeout(25, connect=1), trust_env=False)
        response.raise_for_status()
        scores = response.json()["results"]
        if not isinstance(scores, list) or len(scores) != len(rows):
            raise ValueError("Incomplete rerank results")
        ranked = {}
        for result in scores:
            index, score, start, end = (result[key] for key in ("index", "score", "start", "end"))
            if (type(index) is not int or index in ranked or not 0 <= index < len(rows)
                    or type(score) not in (int, float) or not math.isfinite(score)
                    or type(start) is not int or type(end) is not int
                    or not 0 <= start <= end <= len(rows[index]["content"])):
                raise ValueError("Invalid rerank result")
            ranked[index] = {**rows[index], "bge_score": score, "bge_passage": [start, end]}
        payload["results"] = [ranked[i] for i in sorted(ranked, key=lambda i: (-ranked[i]["bge_score"], i))]
        payload["reranker"] = "bge-reranker-v2-m3"
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError) as exc:
        logger.warning("BGE rerank unavailable (%s), keeping search order", type(exc).__name__)
        payload["reranker"] = "unavailable"
    if context:
        context.cancellation.raise_if_cancelled()
