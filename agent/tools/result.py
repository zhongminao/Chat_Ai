"""Tool output before it is separated into model text and display resources."""
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TextSection:
    header: str
    summary: str
    body: str
    brief: str | None = None
    full_text: str | None = None


@dataclass(frozen=True)
class ToolResult:
    text: str
    model_images: list[dict[str, Any]] = field(default_factory=list)
    preview: str | None = None
    sections: list[TextSection] = field(default_factory=list)
    detail_limit: int | None = None
    execution: dict[str, Any] | None = None


def normalize_result(value: str | ToolResult) -> ToolResult:
    return value if isinstance(value, ToolResult) else ToolResult(value)


def model_tool_text(output: str, execution: dict | None) -> str:
    return json.dumps({**execution, "output": output}, ensure_ascii=False) if execution else output
