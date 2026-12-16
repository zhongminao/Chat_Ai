import re
import textwrap
import uuid
from pathlib import Path

from .result import TextSection


_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password)\b[\"']?\s*[:=]\s*)([\"']?)([^\s,;\"']+)"
)


def _redact(text: str) -> str:
    return _SECRET.sub(r"\1\2[redacted]", text)


def resolve_spill_directory(workspace: Path, directory: str) -> Path:
    if not isinstance(directory, str) or not directory.strip():
        raise ValueError("spill.directory 必须是非空路径")
    root = (workspace / Path(directory).expanduser()).resolve()
    if not root.is_relative_to(workspace.resolve()):
        raise ValueError("spill.directory 必须位于 workspace 内")
    return root


def elide_line(line: str, max_chars: int) -> str:
    if len(line) <= max_chars:
        return line
    marker = "...[cut]..."
    head = (max_chars - len(marker)) // 2
    return line[:head] + marker + line[-(max_chars - len(marker) - head):]


def preview_lines(lines: list[str], start: int, end: int, max_chars: int) -> str:
    return "\n".join(elide_line(line, max_chars) for line in lines[start:end])


def _bounded(text: str, chars: int, marker: str = "\n…[预览省略]") -> str:
    if len(text) <= chars:
        return text
    return text[:max(0, chars - len(marker))] + marker[:chars]


def _view_lines(text: str, width: int) -> list[str]:
    # Only the reading view is wrapped; the original text is saved separately.
    return [part for line in text.splitlines()
            for part in (textwrap.wrap(line, width=width, replace_whitespace=False,
                                       drop_whitespace=False) or [""])]


def _search_views(intro: str, sections: list[TextSection], width: int):
    lines = []
    cards = []
    for section in sections:
        start = len(lines) + 1
        lines.extend(_view_lines(section.header + "\n\n" + section.body, width))
        end = len(lines)
        lines.append("")
        cards.append((section.header, section.summary, f"正文视图行：{start}–{end}"))
    index = intro + "\n\n" + "\n\n".join("\n".join(card) for card in cards)
    body = "\n".join(lines)
    return cards, index, body


def _preview_lines(text: str, limit: int | None, width: int | None) -> str:
    if limit is None or width is None:
        return text
    if limit <= 0:
        return ""
    lines = text.splitlines()
    if len(lines) > limit:
        lines = lines[:limit]
        marker = "…[预览省略]"
        lines[-1] = lines[-1][:width - len(marker)] + marker
    return "\n".join(elide_line(line, width) for line in lines)


def _search_preview(
    intro: str, cards: list[tuple[str, str, str]], budget: int,
    *, detail_limit: int | None = None, briefs: list[str] | None = None,
    full_texts: list[str | None] | None = None,
    line_limit: int | None = None, line_width: int | None = None,
    detail_chars: int | None = None,
    notice: str = "\n\n其余候选未在预览中展示；请读取下方完整索引文件。",
) -> str:
    # Keep complete cards in source order; never slice a title, URL or locator.
    if budget < len(notice):
        return ""
    intro = _bounded(intro, min(1600, budget // 4, budget - len(notice)))
    if line_limit is not None:
        intro = _bounded(
            _preview_lines(intro, min(12, max(0, line_limit - notice.count("\n"))), line_width),
            budget - len(notice), "…[预览省略]",
        )
        cards = [("\n".join(header.splitlines()), summary, "\n".join(location.splitlines()))
                 for header, summary, location in cards]
    remaining = max(0, budget - len(intro) - len(notice))
    remaining_lines = (float("inf") if line_limit is None
                       else line_limit - 1 - intro.count("\n") - notice.count("\n"))
    rendered = []
    # The excerpt-only preview reserves space for detailed excerpts in a second pass.
    reserve = (min(remaining // 2, detail_limit * detail_chars)
               if full_texts is None and detail_chars and detail_limit else 0)
    reserve_lines = min(remaining_lines // 2, 10 * detail_limit) if reserve else 0
    for index, (header, summary, location) in enumerate(cards):
        compact = header + "\n" + location
        if line_width is not None and any(len(line) > line_width for line in compact.splitlines()):
            break
        available = remaining
        lines = remaining_lines
        if detail_limit is not None and index >= detail_limit:
            summary = briefs[index] if briefs is not None else summary
            summary = _preview_lines(summary, 2, line_width) if detail_chars is not None else summary
            available -= reserve
            lines -= reserve_lines
        elif full_texts is not None:
            full = full_texts[index]
            if (full and len(full) + len(compact) + 3 <= available
                    and full.count("\n") + compact.count("\n") + 3 <= lines
                    and all(len(line) <= line_width for line in full.splitlines())):
                summary = full
            else:
                excerpt_budget = max(0, min(detail_chars, available - len(compact) - 3))
                excerpt_lines = max(0, min(10, lines - compact.count("\n") - 3))
                summary = _bounded(_preview_lines(summary, excerpt_lines, line_width), excerpt_budget, "…")
        elif detail_limit is not None and detail_chars is not None:
            summary = ""
        elif detail_limit is None and index >= 10:
            summary = ""
        card = header + "\n" + summary + "\n" + location if summary else compact
        if len(card) + 2 > available or card.count("\n") + 2 > lines:
            card = compact
        if len(card) + 2 > available or card.count("\n") + 2 > lines:
            break
        rendered.append(card)
        remaining -= len(card) + 2
        remaining_lines -= card.count("\n") + 2

    if detail_limit is not None and full_texts is None:
        count = min(detail_limit, len(rendered))
        summary_budget = remaining + sum(
            len(rendered[i]) - len(cards[i][0]) - len(cards[i][2]) - 1
            for i in range(count)
        )
        summary_lines = remaining_lines + sum(
            rendered[i].count("\n") - cards[i][0].count("\n") - cards[i][2].count("\n") - 1
            for i in range(count)
        )
        for index in range(count):
            header, summary, location = cards[index]
            allowance = max(0, summary_budget // (count - index) - 1)
            if line_limit is None:
                selected = _bounded(summary, allowance)
            else:
                max_lines = int(summary_lines // (count - index))
                fitted = _preview_lines(summary, max_lines, line_width)
                selected = _bounded(fitted, min(allowance, detail_chars), "…[预览省略]")
            summary_budget -= len(selected) + bool(selected)
            summary_lines -= selected.count("\n") + bool(selected)
            rendered[index] = header + ("\n" + selected if selected else "") + "\n" + location
    result = intro + "".join("\n\n" + card for card in rendered)
    return result + notice if len(rendered) < len(cards) else result


def spill_tool_output(
    text: str,
    *,
    enabled: bool,
    max_inline_lines: int,
    head_lines: int,
    tail_lines: int,
    max_line_chars: int,
    workspace: Path,
    directory: str = ".spill",
    max_inline_chars: int = 20000,
    max_preview_chars: int = 24000,
    preview: str | None = None,
    sections: list[TextSection] | None = None,
    detail_limit: int | None = None,
) -> str:
    if (max_inline_lines < 0 or head_lines < 0 or tail_lines < 0 or max_line_chars < 12
            or max_inline_chars < 512 or max_preview_chars < 512):
        raise ValueError("invalid spill preview limits")
    if detail_limit is not None and (type(detail_limit) is not int or not 1 <= detail_limit <= 50):
        raise ValueError("detail_limit must be between 1 and 50")
    search = preview is not None
    width = min(1000, max_line_chars)
    cards, index, body = [], "", ""
    briefs = []
    full_texts = None
    if search:
        safe_sections = [TextSection(_redact(s.header), _redact(s.summary), _redact(s.body),
                                     _redact(s.brief) if s.brief is not None else None,
                                     _redact(s.full_text) if s.full_text is not None else None)
                         for s in sections or []]
        cards, index, body = _search_views(_redact(preview), safe_sections, width)
        briefs = [s.brief if s.brief is not None else s.summary for s in safe_sections]
        if detail_limit is not None and detail_limit < 10:
            full_texts = [s.full_text for s in safe_sections]
        inline = index + ("\n\n[完整段落]\n" + body if body else "")
    else:
        inline = text
    def render_search(receipt: str, *, has_index: bool = True) -> str:
        char_limit = max_preview_chars
        limits = {}
        if detail_limit is not None:
            char_limit = min(8000, char_limit)
            limits = {"line_limit": 200 - receipt.count("\n"), "line_width": 2048,
                      "detail_chars": 1000}
        if has_index:
            notice = "" if detail_limit is not None else "\n\n其余候选未在预览中展示；请读取下方完整索引文件。"
        else:
            notice = "\n\n其余候选未在预览中展示。"
        return _search_preview(
            _redact(preview), cards, max(0, char_limit - len(receipt)),
            detail_limit=detail_limit, briefs=briefs, full_texts=full_texts, notice=notice, **limits,
        ) + receipt

    if not enabled:
        if search and detail_limit is not None:
            receipt = "\n[spill] 已关闭落盘；仅提供有界预览，完整结果文件不可用。"
            return render_search(receipt, has_index=False)
        return inline
    lines = inline.splitlines()
    if (detail_limit is None and len(lines) <= max_inline_lines and len(inline) <= max_inline_chars
            and len(text) <= max_inline_chars
            and all(len(line) <= max_line_chars for line in lines)):
        return inline

    saved = _redact(text)
    total = len(saved.splitlines())
    if not search:
        lines = saved.splitlines()
        head = min(head_lines, total)
        tail = min(tail_lines, total - head)
        parts = []
        if head:
            parts.append(f"[spill] lines 1-{head} of {total}\n{preview_lines(lines, 0, head, max_line_chars)}")
        if total > head + tail:
            parts.append(f"[spill] {total - head - tail} lines omitted")
        if tail:
            start = total - tail
            parts.append(f"[spill] lines {start + 1}-{total} of {total}\n{preview_lines(lines, start, total, max_line_chars)}")
        excerpt = _bounded("\n".join(parts), max_preview_chars - 200)

    try:
        root = resolve_spill_directory(workspace, directory)
        identifier = uuid.uuid4().hex
        path = root / f"{identifier}.log"
        relative = path.relative_to(workspace.resolve())
        root.mkdir(parents=True, exist_ok=True)
        path.write_text(saved, encoding="utf-8")
        if search:
            view_path = root / f"{identifier}.view.txt"
            index_path = root / f"{identifier}.index.txt"
            view_path.write_text(body, encoding="utf-8")
            # Wrap the directory too: no JSON-escaped newlines or unpageable paragraphs.
            index_path.write_text("\n".join(_view_lines(index, width)), encoding="utf-8")
            receipt = (f"\n\n候选完整索引：{index_path.relative_to(workspace.resolve())}\n"
                       f"正文视图：{view_path.relative_to(workspace.resolve())}（{len(body.splitlines())} 行）\n"
                       f"原始结果：{relative}")
            return render_search(receipt)
        receipt = f"\n[spill] Full output: {relative} ({total} lines). Read a needed range with `sed -n 'START,ENDp' -- PATH` (replace placeholders; quote the path)."
        return _bounded(excerpt, max(0, max_preview_chars - len(receipt))) + receipt
    except (OSError, ValueError):
        receipt = "\n[spill] 保存失败，以上为截断内容；完整内容定位不可用。"
        budget = max(0, max_preview_chars - len(receipt))
        if search:
            return render_search(receipt, has_index=False)
        return _bounded(excerpt, budget) + receipt
