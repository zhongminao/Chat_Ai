import os
import uuid
from pathlib import Path
from typing import Any

from ..core.cancellation import ExecutionContext, RunCancelled
from .processes import ProcessSessions
from .result import ToolResult
from .spill import preview_lines


def _path(root: Path, value: str, *, allow_external: bool = False) -> Path:
    target = (root / value).resolve()
    if not (allow_external and Path(value).is_absolute()) and target != root and root not in target.parents:
        raise ValueError("path is outside workspace")
    return target


def _read_path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (root / path).resolve()


def _check(context: ExecutionContext | None) -> None:
    if context:
        context.cancellation.raise_if_cancelled()


def read_file(
    root: Path,
    path: str,
    offset: int = 1,
    limit: int = 50,
    context: ExecutionContext | None = None,
    *,
    max_line_chars: int = 3000,
) -> str:
    if offset < 1 or limit <= 0 or max_line_chars < 12:
        raise ValueError("offset must be >= 1, limit > 0 and max_line_chars >= 12")
    _check(context)
    lines = _read_path(root, path).read_text(encoding="utf-8").splitlines()
    _check(context)
    total = len(lines)
    if not total:
        return f"[read_file] {path}: empty file (0 lines)"
    if offset > total:
        raise ValueError(f"offset={offset} beyond end of file ({total} lines)")
    end = min(total, offset - 1 + limit)
    body = preview_lines(lines, offset - 1, end, max_line_chars)
    result = f"[read_file] {path} ({total} lines total, showing lines {offset}-{end})\n{body}"
    if end < total:
        result += f"\n[{total - end} more lines. Use offset={end + 1} to continue.]"
    return result


def _atomic_write(target: Path, content: str, context: ExecutionContext | None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex}")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            for start in range(0, len(content), 65536):
                _check(context)
                stream.write(content[start:start + 65536])
            stream.flush()
            os.fsync(stream.fileno())
        _check(context)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def write_file(
    root: Path,
    path: str,
    content: str,
    context: ExecutionContext | None = None,
    *,
    allow_external: bool = False,
) -> str:
    target = _path(root, path, allow_external=allow_external)
    _atomic_write(target, content, context)
    return f"wrote {path}"


def edit_file(
    root: Path,
    path: str,
    old: str,
    new: str,
    context: ExecutionContext | None = None,
) -> str:
    target = _path(root, path)
    _check(context)
    content = target.read_text(encoding="utf-8")
    if content.count(old) != 1:
        raise ValueError("old text must occur exactly once")
    _atomic_write(target, content.replace(old, new), context)
    return f"edited {path}"


def execute(
    root: Path,
    name: str,
    arguments: dict[str, Any],
    context: ExecutionContext | None = None,
    *,
    read_file_config: dict | None = None,
    allow_external_write: bool = False,
    processes: ProcessSessions | None = None,
) -> str | ToolResult:
    functions = {
        "read_file": read_file,
        "write_file": write_file,
        "edit_file": edit_file,
    }
    try:
        if name in {"bash", "write_stdin"}:
            if processes is None:
                raise ValueError("Bash process manager is unavailable")
            return processes.call(name, arguments, context)
        if name == "read_file":
            options = {**(read_file_config or {}), **arguments}
            return read_file(root, context=context, **options)
        if name == "write_file":
            return write_file(root, context=context, allow_external=allow_external_write, **arguments)
        return functions[name](root, context=context, **arguments)
    except RunCancelled:
        raise
    except Exception as exc:
        return f"[tool error] {type(exc).__name__}: {exc}"
