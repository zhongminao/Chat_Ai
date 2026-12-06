"""Prepare web search candidates with source text for preview and spill."""

import json
import logging

from ...core.cancellation import ExecutionContext, RunCancelled
from ...tools.mcp.client import McpClient

FETCH_TOOL = "mcp_web_fetch_search_pages"
FETCH_LIMIT = 15
logger = logging.getLogger(__name__)


def prepare_web_search(
    text: str, mcp: McpClient, context: ExecutionContext | None,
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

    if payload.get("backend") == "searxng":
        links = list(dict.fromkeys(row["url"] for row in rows if row["url"]))[:FETCH_LIMIT]
        contents = {}
        if links and mcp.tools.get(FETCH_TOOL) == ("web", "fetch_search_pages"):
            contents = _fetch_bodies(mcp, links, context)
        for row in rows:
            # SearXNG only returns snippets, even when an older MCP calls the field content.
            row["content"] = contents.get(row["url"], "")

    kept = [
        row for row in rows
        if isinstance(row.get("content"), str) and row["content"].strip()
    ]
    if len(kept) == len(rows) and payload.get("backend") != "searxng":
        return text
    payload["results"] = kept
    payload["total"] = len(kept)
    if len(kept) != len(rows):
        payload["without_body_count"] = len(rows) - len(kept)
    return json.dumps(payload, ensure_ascii=False)


def _fetch_bodies(
    mcp: McpClient, links: list[str], context: ExecutionContext | None,
) -> dict[str, str]:
    try:
        response = mcp.call(FETCH_TOOL, {"urls": links}, context)
        if not response.is_error and isinstance(response.structured_content, dict):
            bodies = response.structured_content.get("contents")
            if isinstance(bodies, dict):
                return bodies
    except RunCancelled:
        raise
    except Exception:
        logger.warning("Could not fetch SearXNG result bodies", exc_info=True)
    return {}
