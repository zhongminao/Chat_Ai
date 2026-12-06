"""Format local Skill search results for the tool preview."""

import json

from .extractive import extract_context, query_terms
from .result import TextSection, ToolResult


def resource_search_output(text: str, query: str) -> ToolResult:
    data = json.loads(text)
    sections = []
    terms = query_terms(query)
    for index, row in enumerate(data.get("results", []), 1):
        usage = row["usage"]
        matched, excerpt = extract_context(usage, terms)
        reasons = "、".join(row["match_reasons"])
        header = f"[S{index}] {row['skill_id']}\n说明文件：{row['instructions_path']}"
        summary = ("原文摘录：\n" + (excerpt or "无正文字面命中；用途说明：" + row["description"])
                   + f"\n元数据匹配：{reasons}\n正文命中：{'、'.join(matched) or '无'}")
        metadata = {key: value for key, value in row.items() if key != "usage"}
        body = "[元数据]\n" + json.dumps(metadata, ensure_ascii=False, indent=2) + "\n\n[完整 Skill 说明]\n" + usage
        sections.append(TextSection(header, summary, body))
    intro = (f"本地资源搜索：{query}\n返回 {len(sections)} 项；仅匹配 manifest 元数据，未搜索 references 全文。\n"
             "摘录只用于选择 Skill；执行前必须读取完整说明及当前步骤需要的参考资料，不得以摘录代替规则。")
    if data.get("message"):
        intro += "\n" + data["message"]
    return ToolResult(text, preview=intro, sections=sections)
