"""LangGraph entry point for the Skill search tool."""

from langgraph.graph import END, START, StateGraph

from .nodes import SkillContext, SkillState, output, recall, rerank

_SKILL_GRAPH = (
    StateGraph(SkillState, context_schema=SkillContext)
    .add_node(recall)
    .add_node(rerank)
    .add_edge(START, "recall")
    .add_edge("recall", "rerank")
    .add_edge("rerank", END)
    .compile()
)


def search_skills(context: SkillContext, query: str, top_k: int = 5):
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValueError("query 必须是长度为 1–2000 的非空字符串")
    if type(top_k) is not int or not 1 <= top_k <= 10:
        raise ValueError("top_k 必须为 1–10 的整数")
    state = _SKILL_GRAPH.invoke({"query": query.strip(), "top_k": top_k}, context=context)
    return output(state, context.root)
