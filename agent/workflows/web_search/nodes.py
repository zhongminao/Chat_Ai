"""Implement the web search nodes and their evidence processing."""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal, NotRequired, TypedDict
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
from langgraph.runtime import Runtime

from ...core.cancellation import ExecutionContext, RunCancelled
from ...tools.extractive import DEFAULT_CONTEXT_CHARS, extract_brief, query_terms
from ...tools.mcp.client import McpClient
from ...tools.result import TextSection, ToolResult

FETCH_TOOL = "mcp_web_fetch_search_pages"
FETCH_LIMIT = 15
logger = logging.getLogger(__name__)

_PLACEHOLDER = re.compile(
    r"^(?:#+\s*)?(?:loading(?: stuff)?[.… ]*|(?:正在)?加载(?:中|工具)[.… ]*|"
    r"正在聚合全网热点[.… ]*|请启用\s*javascript[.!。 ]*|请先登录(?:后查看)?[.!。 ]*)$",
    re.I | re.M,
)
_LISTING = re.compile(
    r"(?m)^[ \t]*(?:(?:[-*][ \t]+)?(\d{1,2})(?:[.、)）][ \t]*|[ \t]+)([^\n]+)"
    r"|\|[ \t]*(\d{1,2})[ \t]*\|[ \t]*([^|\n]+)\|)"
)
_WORD = re.compile(r"[a-z\u3400-\u9fff]", re.I)

BEIJING = ZoneInfo("Asia/Shanghai")
IMMEDIATE = re.compile(
    r"实时|今日|今天|此刻|\btoday\b|\bright now\b|\blive (?:updates|results|rankings?)\b", re.I
)
RECENT = re.compile(r"最新|近期|最近|近况|新发表|\blatest\b|\brecent\b|\bnewly published\b", re.I)
NEWS = re.compile(r"新闻|热搜|热榜|快讯|时事|通报|\bnews\b|\bheadlines?\b|\btrending\b", re.I)
RESEARCH = re.compile(r"研究|论文|预印本|综述|\bresearch\b|\bpreprints?\b|\bpapers?\b|\bstud(?:y|ies)\b", re.I)
DATE = re.compile(r"(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?!\d)")

RANKING_QUERY = re.compile(r"热搜|热榜|实时榜|trending|live rankings?", re.I)
CLOCK = re.compile(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)")
_DATA_TIME_LABEL = (
    r"数据更新(?:于|时间)?|更新时间|更新于|榜单时间|采集(?:于|时间)|快照时间|截至|"
    r"榜单快照(?:于)?|last updated|snapshot(?: at)?"
)
_TIME_VALUE = (
    r"\s*[:：]?\s*(20\d{2}[-/年]\d{1,2}[-/月]\d{1,2})日?"
    r"(?:[T \t]+([0-2]?\d[:：][0-5]\d))?"
)
SOURCE_TIME = re.compile(
    rf"(?:{_DATA_TIME_LABEL}|事件发生(?:于|时间)|事发时间|版本发布(?:于|时间)){_TIME_VALUE}", re.I,
)
RANKING_TIME = re.compile(rf"(?:{_DATA_TIME_LABEL}){_TIME_VALUE}", re.I)
_OFFICIAL_RANKINGS = {
    ("top.baidu.com", "/board"): ("百度热搜", "tab", "realtime"),
    ("s.weibo.com", "/top/summary"): ("微博热搜", "cate", "realtimehot"),
}


def official_ranking_links(rows: list[dict]) -> dict[str, str]:
    links = {}
    for row in rows:
        try:
            url = urlsplit(row["url"])
        except ValueError:
            continue
        board = _OFFICIAL_RANKINGS.get((url.netloc.lower(), url.path.rstrip("/")))
        if url.scheme not in {"http", "https"} or board is None:
            continue
        name, parameter, value = board
        if parse_qs(url.query, keep_blank_values=True).get(parameter, [value]) == [value]:
            links[name] = f"https://{url.netloc.lower()}{url.path.rstrip('/')}?{parameter}={value}"
    return links


class SearchState(TypedDict):
    payload: dict
    seen: NotRequired[set[str]]


@dataclass(frozen=True)
class SearchContext:
    mcp: McpClient
    execution: ExecutionContext | None
    query: str
    search_tool: str
    rerank_url: str
    window: tuple[date, date] | None
    detail_limit: int


def prepare_candidates(state: SearchState, runtime: Runtime[SearchContext]) -> SearchState:
    ctx = runtime.context
    payload = dict(state["payload"])
    rows = payload["results"]
    if payload.get("backend") == "searxng":
        rows = [dict(row) for row in rows]
        _fetch_bodies(ctx.mcp, rows, ctx.execution)
    if ctx.window is not None and RANKING_QUERY.search(ctx.query):
        payload["official_rankings"] = official_ranking_links(rows)
    kept = [dict(row) for row in _usable_rows(rows)]
    if len(kept) != len(rows):
        payload["without_body_count"] = len(rows) - len(kept)
    if ctx.window is not None:
        for row in kept:
            annotate_freshness(row, ctx.query, ctx.window)
    payload["results"] = kept
    return {"payload": payload, "seen": {row["url"] for row in rows}}


def after_candidates(
    state: SearchState, runtime: Runtime[SearchContext],
) -> Literal["supplement_candidates", "rank_candidates"]:
    ctx = runtime.context
    payload = state["payload"]
    if (payload.get("backend") == "searxng" and ctx.window and ctx.search_tool
            and not any(row["freshness"] == "confirmed" for row in payload["results"])):
        return "supplement_candidates"
    return "rank_candidates"


def supplement_candidates(state: SearchState, runtime: Runtime[SearchContext]) -> SearchState:
    ctx = runtime.context
    payload = dict(state["payload"])
    candidates = _followup_results(ctx.mcp, ctx.search_tool, ctx.query, set(state["seen"]), ctx.execution)
    if RANKING_QUERY.search(ctx.query):
        payload["official_rankings"] = {**payload["official_rankings"], **official_ranking_links(candidates)}
    followup = _usable_rows(candidates)
    if ctx.window is not None:
        for row in followup:
            annotate_freshness(row, ctx.query, ctx.window)
    payload["results"] = payload["results"] + followup
    payload["supplementary_search"] = True
    return {"payload": payload}


def rank_candidates(state: SearchState, runtime: Runtime[SearchContext]) -> SearchState:
    ctx = runtime.context
    payload = dict(state["payload"])
    rows = payload["results"]
    payload["total"] = len(rows)
    if rows and ctx.query.strip() and ctx.rerank_url:
        rerank_results(payload, ctx.query, ctx.rerank_url, ctx.execution, detail_limit=ctx.detail_limit)
    if ctx.window is not None:
        if payload.get("backend") == "searxng":
            priority = {"confirmed": 0, "unverified": 1, "outside": 2}
            payload["results"] = sorted(payload["results"], key=lambda row: priority[row["freshness"]])
        payload["freshness_window"] = [value.isoformat() for value in ctx.window]
        payload["fresh_result_count"] = sum(row["freshness"] == "confirmed" for row in rows)
    return {"payload": payload}


def valid_search_rows(rows) -> bool:
    return isinstance(rows, list) and all(
        isinstance(row, dict) and isinstance(row.get("url"), str) for row in rows
    )


def _usable_rows(rows: list[dict]) -> list[dict]:
    return [row for row in rows if isinstance(row.get("content"), str)
            and row["content"].strip() and not incomplete_body(row["content"])]


def _followup_results(
    mcp: McpClient, tool: str, query: str, seen: set[str], context: ExecutionContext | None,
) -> list[dict]:
    wording = " 原始榜单 历史快照" if RANKING_QUERY.search(query) and CLOCK.search(query) else (
        " 原始榜单 数据更新时间" if RANKING_QUERY.search(query) else " 原始来源 发布时间"
    )
    try:
        result = mcp.call(tool, {"query": query[:4096 - len(wording)] + wording,
                                 "limit": FETCH_LIMIT, "enhanced": False}, context)
        data = result.structured_content
        if result.is_error or not isinstance(data, dict) or not valid_search_rows(rows := data.get("results")):
            return []
        candidates = []
        for row in rows:
            if row["url"] not in seen:
                seen.add(row["url"])
                candidates.append(row)
        _fetch_bodies(mcp, candidates, context)
        return candidates
    except RunCancelled:
        raise
    except Exception:
        logger.warning("Supplementary SearXNG search failed", exc_info=True)
        return []


def _fetch_bodies(mcp: McpClient, rows: list[dict], context: ExecutionContext | None) -> None:
    links = list(dict.fromkeys(row["url"] for row in rows if row["url"]))[:FETCH_LIMIT]
    # SearXNG returns snippets even when an older MCP puts them in the content field.
    for row in rows:
        row["content"] = ""
    if not links or mcp.tools.get(FETCH_TOOL) != ("web", "fetch_search_pages"):
        return
    try:
        response = mcp.call(FETCH_TOOL, {"urls": links}, context)
        data = response.structured_content
        if response.is_error or not isinstance(data, dict) or not isinstance(bodies := data.get("contents"), dict):
            return
        dates = data.get("dates")
        for row in rows:
            url = row["url"]
            row["content"] = bodies.get(url, "")
            if isinstance(dates, dict) and dates.get(url):
                row["date"] = dates[url]
    except RunCancelled:
        raise
    except Exception:
        logger.warning("Could not fetch SearXNG result bodies", exc_info=True)


def ranking_lines(text: str) -> list[str]:
    """Find ordered ranking entries in plain text or a Markdown table."""
    longest, current = [], []
    previous = 0
    for match in _LISTING.finditer(text):
        rank = int(match[1] or match[3])
        if not _WORD.search(match[2] or match[4]):
            continue
        if rank != previous + 1:
            current = []
        current.append(match.group().strip())
        if len(current) > len(longest):
            longest = current
        previous = rank
    return longest if len(longest) >= 3 else []


def incomplete_body(text: str) -> bool:
    """Identify short loading shells without discarding genuine, longer articles."""
    return len(text) <= 1_500 and bool(_PLACEHOLDER.search(text)) and not ranking_lines(text)


def _date(match: re.Match | None) -> date | None:
    if match is None:
        return None
    try:
        return date(*map(int, match.groups()))
    except ValueError:
        return None


def freshness_window(query: str, today: date) -> tuple[date, date] | None:
    dates = [value for match in DATE.finditer(query) if (value := _date(match)) is not None]
    immediate, recent = bool(IMMEDIATE.search(query)), bool(RECENT.search(query))
    if RANKING_QUERY.search(query) and (immediate or recent or dates or CLOCK.search(query)):
        days = 7 if recent and not (immediate or dates or CLOCK.search(query)) else 0
    elif NEWS.search(query) and (immediate or recent or dates):
        days = 1 if immediate else 7 if recent else 0
    elif RESEARCH.search(query) and (immediate or recent):
        days = 365
    else:
        return None
    end = max(dates, default=today)
    return end - timedelta(days=days), end


def publication_date(row: dict) -> date | None:
    value = row.get("date")
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            timestamp = None
        if timestamp is not None and timestamp.tzinfo is not None:
            return timestamp.astimezone(BEIJING).date()
        match = DATE.match(value)
        if match:
            return _date(match)
    match = DATE.search(row["url"].split("?", 1)[0])
    return _date(match) if match else None


def evidence_time(text: str, pattern: re.Pattern = SOURCE_TIME) -> tuple[str, bool] | None:
    for match in pattern.finditer(text):
        day = _date(DATE.fullmatch(match[1]))
        if day is None:
            continue
        clock = CLOCK.fullmatch(match[2] or "")
        if clock:
            hour, minute = map(int, clock.groups())
            return f"{day.isoformat()} {hour:02d}:{minute:02d}", True
        return day.isoformat(), False
    return None


def annotate_freshness(row: dict, query: str, window: tuple[date, date]) -> int:
    """Group timed evidence, unresolved evidence and evidence outside the requested window."""
    ranked_list = bool(RANKING_QUERY.search(query))
    observed = evidence_time(row["content"], RANKING_TIME if ranked_list else SOURCE_TIME)
    clock = CLOCK.search(query)
    published = publication_date(row)
    if published:
        row["published_date"] = published.isoformat()
    has_rankings = ranked_list and bool(ranking_lines(row["content"]))
    # A live page can keep its initial publication date long after the data updates.
    timestamp = None if ranked_list else published
    if observed:
        row["evidence_time"] = observed[0]
        timestamp = date.fromisoformat(observed[0][:10])

    requested_time = None
    if clock:
        hour, minute = map(int, clock.groups())
        requested_time = f"{window[1]} {hour:02d}:{minute:02d}"
    if timestamp is not None and not window[0] <= timestamp <= window[1]:
        status = "outside"
    elif requested_time and observed and observed[1] and observed[0] != requested_time:
        status = "outside"
    elif ranked_list:
        needs_clock = requested_time or IMMEDIATE.search(query)
        status = "confirmed" if has_rankings and observed and (not needs_clock or observed[1]) else "unverified"
    else:
        status = "confirmed" if timestamp and (not requested_time or (observed and observed[1])) else "unverified"
    row["freshness"] = status
    return {"confirmed": 0, "unverified": 1, "outside": 2}[status]


def rerank_results(
    payload: dict, query: str, url: str, context: ExecutionContext | None, *, detail_limit: int,
) -> None:
    all_rows = payload["results"]
    deepseek = payload.get("backend") == "deepseek"
    # DeepSeek keeps its order; only detailed previews need model-picked passages.
    rows = all_rows[:detail_limit] if deepseek else all_rows
    if context:
        context.cancellation.raise_if_cancelled()
    documents = [{"title": row.get("title") or "", "text": row["content"]} for row in rows]
    try:
        response = httpx.post(url, json={"query": query, "documents": documents},
                              timeout=httpx.Timeout(25, connect=1, read=5), trust_env=False)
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
        if deepseek:
            indices = range(len(rows))
        else:
            by_score = sorted(ranked, key=lambda i: (-ranked[i]["bge_score"], i))
            bge_positions = {index: rank for rank, index in enumerate(by_score, 1)}
            # Reciprocal rank fusion combines ranks without comparing provider scores.
            indices = sorted(ranked, key=lambda i: (
                -(1 / (61 + i) + 1 / (60 + bge_positions[i])), i,
            ))
        payload["results"] = [ranked[i] for i in indices] + all_rows[len(rows):]
        payload["reranker"] = "bge-reranker-v2-m3"
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError) as exc:
        logger.warning("BGE rerank unavailable (%s), keeping search order", type(exc).__name__)
        payload["reranker"] = "unavailable"
    if context:
        context.cancellation.raise_if_cancelled()


def _string(value) -> str:
    return value if isinstance(value, str) else ""


def web_search_output(
    text: str, query: str, *, context_chars: int = DEFAULT_CONTEXT_CHARS, detail_limit: int = 5,
) -> str | ToolResult:
    """Adapt only recognized web-search JSON; unknown MCP outputs stay untouched."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return text
    rows = data["results"]
    if not all(isinstance(row, dict) and isinstance(row.get("url"), str) for row in rows):
        return text
    terms = query_terms(query)
    ranking_query = bool(RANKING_QUERY.search(query))
    time_sensitive = bool(data.get("freshness_window"))
    timed_ranking = ranking_query and time_sensitive
    sections = []
    for index, row in enumerate(rows, 1):
        title = _string(row.get("title")) or "（无标题）"
        content = _string(row.get("content"))
        snippet = _string(row.get("snippet"))
        upstream_summary = _string(row.get("summary"))
        # Search source text, not a generated upstream summary, for original quotes.
        source = content or snippet
        passage = row.get("bge_passage")
        if (isinstance(passage, list) and len(passage) == 2
                and all(type(at) is int for at in passage) and 0 <= passage[0] < passage[1] <= len(content)):
            source = content[passage[0]:passage[1]]
        ranking = ranking_lines(content) if ranking_query else []
        if ranking:
            source = "\n".join(ranking)
        _, excerpt = extract_brief(source, terms, max_chars=min(2 * context_chars, 900))
        if ranking:
            excerpt = "\n".join(ranking[:5])[:900]
        header = f"[R{index}] {title}\nURL：{row['url']}"
        metadata = "\n".join(f"{key}：{row[key]}" for key in
                             ("site_name", "date", "rerank_score", "bge_score", "authority")
                             if row.get(key) is not None)
        body = "\n\n".join(part for part in (
            metadata,
            "[来源正文]\n" + content if content else "[来源正文未提供]",
            "[上游片段]\n" + snippet if snippet else "",
            "[上游摘要]\n" + upstream_summary if upstream_summary else "",
        ) if part)
        published = row.get("published_date") or row.get("date")
        observed = row.get("evidence_time")
        prefix = []
        if isinstance(published, str) and published:
            prefix.append(f"发布日期 {published}")
        if observed:
            prefix.append(f"正文标注的数据时间 {observed}")
        if timed_ranking:
            if row.get("freshness") == "outside":
                prefix.append("榜单时间与查询时点不符")
            elif row.get("freshness") == "unverified":
                prefix.append("榜单时效待核实" if observed else "榜单时间待核实")
        summary = "\n".join([*prefix, "证据摘录：" + excerpt] if excerpt else prefix)
        _, brief = extract_brief(source, terms)
        brief = "\n".join(part for part in (" · ".join(prefix), brief) if part)
        full_text = None
        if content and not time_sensitive and index <= detail_limit < 10:
            full_text = "\n".join([*prefix, *content.splitlines()])
        sections.append(TextSection(header, summary, body, brief, full_text=full_text))
    intro = f"网页搜索：{query}\n后端：{data.get('backend', 'unknown')}；实际返回 {len(rows)} 条。"
    if data.get("without_body_count") and not rows:
        intro = (f"网页搜索：{query}\n后端：{data.get('backend', 'unknown')}。"
                 f"找到 {data['without_body_count']} 条候选，但未取得可用正文。")
    if timed_ranking:
        if not data["fresh_result_count"]:
            intro += "\n当前证据无法确认所问时点的榜单。"
        for name, url in data["official_rankings"].items():
            intro += f"\n{name}官方入口 {url}"
    if data.get("unresponsive_engines"):
        intro += "\n部分引擎不可用：" + json.dumps(data["unresponsive_engines"], ensure_ascii=False)
    return ToolResult(text, preview=intro, sections=sections, detail_limit=detail_limit)
