"""Prepare web search candidates with source text for preview and spill."""

import json
import logging
from datetime import datetime

from ...core.cancellation import ExecutionContext, RunCancelled
from ...tools.mcp.client import McpClient
from .freshness import BEIJING, freshness_order, freshness_window
from .rerank import rerank_results

FETCH_TOOL = "mcp_web_fetch_search_pages"
FETCH_LIMIT = 15
logger = logging.getLogger(__name__)


def prepare_web_search(
    text: str, mcp: McpClient, context: ExecutionContext | None,
    *, query: str = "", rerank_url: str = "",
) -> str:
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    if not isinstance(payload, dict):
        return text

    rows = payload.get("results")
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and isinstance(row.get("url"), str) for row in rows
    ):
        return text

    window = freshness_window(query, datetime.now(BEIJING).date())
    if payload.get("backend") == "searxng":
        links = list(dict.fromkeys(row["url"] for row in rows if row["url"]))[:FETCH_LIMIT]
        contents, dates = {}, {}
        if links and mcp.tools.get(FETCH_TOOL) == ("web", "fetch_search_pages"):
            contents, dates = _fetch_bodies(mcp, links, context)
        for row in rows:
            # SearXNG only returns snippets, even when an older MCP calls the field content.
            url = row["url"]
            row["content"] = contents.get(url, "")
            if dates.get(url):
                row["date"] = dates[url]

    kept = [
        row for row in rows
        if isinstance(row.get("content"), str) and row["content"].strip()
    ]
    if len(kept) != len(rows):
        payload["without_body_count"] = len(rows) - len(kept)
    rerank = bool(kept and query.strip() and rerank_url)
    if len(kept) == len(rows) and payload.get("backend") != "searxng" and not rerank and window is None:
        return text
    payload["results"] = kept
    payload["total"] = len(kept)
    if rerank:
        rerank_results(payload, query, rerank_url, context)
    if window is not None and kept:
        ranked = payload["results"]
        dated = [(freshness_order(row, window), rank, row) for rank, row in enumerate(ranked)]
        # Dates outside the requested window belong after the remaining evidence.
        # An in-window date gets a small boost over an unknown date.
        dated.sort(key=lambda item: (item[0] == 2, item[1] + (item[0] != 0), item[0]))
        payload["results"] = [row for _, _, row in dated]
        payload["freshness_window"] = [value.isoformat() for value in window]
        payload["fresh_result_count"] = sum(status == 0 for status, _, _ in dated)
    return json.dumps(payload, ensure_ascii=False)


def _fetch_bodies(
    mcp: McpClient, links: list[str], context: ExecutionContext | None,
) -> tuple[dict[str, str], dict[str, str]]:
    try:
        response = mcp.call(FETCH_TOOL, {"urls": links}, context)
        if not response.is_error and isinstance(response.structured_content, dict):
            bodies = response.structured_content.get("contents")
            dates = response.structured_content.get("dates")
            if isinstance(bodies, dict):
                return bodies, dates if isinstance(dates, dict) else {}
    except RunCancelled:
        raise
    except Exception:
        logger.warning("Could not fetch SearXNG result bodies", exc_info=True)
    return {}, {}
