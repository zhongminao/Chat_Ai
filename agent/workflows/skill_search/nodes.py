"""Skill recall, ranking and formatting nodes."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import sqlite3
from typing import TypedDict

import httpx
from langgraph.runtime import Runtime

from ...core.cancellation import ExecutionContext
from ...tools.result import TextSection, ToolResult
from .index import VECTOR, embeddings, read_index, signature, terms

logger = logging.getLogger(__name__)
CANDIDATES = 20
RRF_K = 60


@dataclass(frozen=True)
class SkillContext:
    root: Path
    index: Path
    embed_url: str
    rerank_url: str
    execution: ExecutionContext | None


class SkillState(TypedDict, total=False):
    query: str
    top_k: int
    rows: list[sqlite3.Row]
    notices: list[str]


def check_cancelled(context: SkillContext) -> None:
    if context.execution:
        context.execution.cancellation.raise_if_cancelled()


def recall(state: SkillState, runtime: Runtime[SkillContext]) -> dict:
    ctx = runtime.context
    check_cancelled(ctx)
    if not ctx.index.is_file():
        return {"rows": [], "notices": ["Skill 索引尚未生成，请先运行索引构建命令。"]}
    query = state["query"]
    notices = []
    with closing(read_index(ctx.index)) as db:
        db.row_factory = sqlite3.Row
        model = signature(db)
        words = list(dict.fromkeys(terms(query)))[:64]
        keyword = []
        if words:
            match = " OR ".join(f'"{word}"' for word in words)
            keyword = [row[0] for row in db.execute(
                "SELECT rowid FROM keywords WHERE keywords MATCH ? "
                "ORDER BY bm25(keywords, 2, 1), rowid LIMIT ?", (match, CANDIDATES),
            )]
        dense = []
        if ctx.embed_url:
            try:
                with httpx.Client(timeout=httpx.Timeout(5, connect=1), trust_env=False) as client:
                    returned, [vector] = embeddings(client, ctx.embed_url, [query])
                if returned != model:
                    raise ValueError("嵌入模型与索引版本不一致")
                scores = []
                for index, blob in db.execute("SELECT id, vector FROM chunks"):
                    score = sum(a * b for a, b in zip(vector, VECTOR.unpack(blob), strict=True))
                    scores.append((index, score))
                dense = [index for index, _ in sorted(scores, key=lambda row: (-row[1], row[0]))[:CANDIDATES]]
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                logger.warning("Skill embedding unavailable: %s", exc)
                notices.append("语义召回不可用，本次使用 BM25。")
        check_cancelled(ctx)
        fused: dict[int, float] = defaultdict(float)
        for ranking in (keyword, dense):
            for rank, index in enumerate(ranking, 1):
                fused[index] += 1 / (RRF_K + rank)
        ids = sorted(fused, key=lambda index: (-fused[index], index))[:CANDIDATES]
        if not ids:
            return {"rows": [], "notices": notices}
        params = ",".join("?" for _ in ids)
        rows = {row["id"]: row for row in db.execute(
            f"SELECT id, entry, path, heading, first_line, last_line, body FROM chunks WHERE id IN ({params})",
            ids,
        )}
    return {"rows": [rows[index] for index in ids], "notices": notices}


def rerank(state: SkillState, runtime: Runtime[SkillContext]) -> dict:
    ctx = runtime.context
    rows = state["rows"]
    if not rows or not ctx.rerank_url:
        return {}
    check_cancelled(ctx)
    try:
        response = httpx.post(
            ctx.rerank_url, json={"query": state["query"], "documents": [
                {"title": f"{row['path']} · {row['heading']}", "text": row["body"]} for row in rows
            ]},
            timeout=httpx.Timeout(5, connect=1), trust_env=False,
        )
        response.raise_for_status()
        order = [item["index"] for item in response.json()["results"]]
        if sorted(order) != list(range(len(rows))) or any(type(i) is not int for i in order):
            raise ValueError("无效的重排结果")
        return {"rows": [rows[index] for index in order]}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Skill reranker unavailable: %s", exc)
        return {"notices": [*state["notices"], "BGE 重排不可用，本次保留召回顺序。"]}
    finally:
        check_cancelled(ctx)


def output(state: SkillState, root: Path) -> ToolResult:
    sections = []
    records = []
    entries = set()
    for row in state["rows"]:
        if row["entry"] in entries:
            continue
        entries.add(row["entry"])
        source = root / row["path"]
        entry = root / row["entry"]
        name = entry.parent.name
        header = f"[S{len(sections) + 1}] {name} · {row['heading']}"
        locator = f"原文 {source}:{row['first_line']}–{row['last_line']}\nSkill 入口 {entry}"
        sections.append(TextSection(header, f"{locator}\n{row['body']}", row["body"]))
        records.append({"skill_id": name, "instructions_path": str(entry),
                        "path": str(source), "heading": row["heading"],
                        "lines": [row["first_line"], row["last_line"]], "excerpt": row["body"]})
        if len(sections) == state["top_k"]:
            break
    intro = "\n".join([f"Skill 搜索「{state['query']}」返回 {len(sections)} 项。",
                       "选用后读取 Skill 入口及相关原文。", *state["notices"]])
    payload = {"results": records, "notices": state["notices"]}
    return ToolResult(json.dumps(payload, ensure_ascii=False), preview=intro, sections=sections)
