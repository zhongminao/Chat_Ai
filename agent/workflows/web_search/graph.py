"""Routes for web evidence search and its optional follow-up."""

import json
from datetime import datetime

from langgraph.graph import END, START, StateGraph

from ...core.cancellation import ExecutionContext
from ...tools.mcp.client import McpClient
from .nodes import (
    BEIJING, SearchContext, SearchState, after_candidates, freshness_window,
    prepare_candidates, rank_candidates, supplement_candidates, valid_search_rows,
)


_SEARCH_GRAPH = (
    StateGraph(SearchState, context_schema=SearchContext)
    .add_node(prepare_candidates)
    .add_node(supplement_candidates)
    .add_node(rank_candidates)
    .add_edge(START, "prepare_candidates")
    .add_conditional_edges("prepare_candidates", after_candidates)
    .add_edge("supplement_candidates", "rank_candidates")
    .add_edge("rank_candidates", END)
    .compile()
)


def prepare_web_search(
    text: str, mcp: McpClient, context: ExecutionContext | None,
    *, query: str = "", rerank_url: str = "", search_tool: str = "", detail_limit: int = 5,
) -> str:
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    if not isinstance(payload, dict) or not valid_search_rows(payload.get("results")):
        return text
    window = freshness_window(query, datetime.now(BEIJING).date())
    result = _SEARCH_GRAPH.invoke(
        {"payload": payload}, context=SearchContext(mcp, context, query, search_tool, rerank_url, window, detail_limit),
    )
    return json.dumps(result["payload"], ensure_ascii=False)
