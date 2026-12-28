"""Read and render the trusted system-prompt files at context boundaries."""
import re
from pathlib import Path


_SLOTS = re.compile(r"\{\{(memory|workspace)\}\}")


def read_template(path: Path, key: str) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"config.yaml: {key} 无法读取 {path}: {exc}") from exc
    if not text:
        raise ValueError(f"config.yaml: {key} 文件内容不能为空：{path}")
    if (_SLOTS.findall(text) != ["memory", "workspace"] or "{{memory}}" not in text.splitlines()
            or "{workspace}" in _SLOTS.sub("", text) or not text.endswith("{{workspace}}")):
        raise ValueError(f"config.yaml: {key} 系统模板须有独立的 {{{{memory}}}} 行，工作目录 {{{{workspace}}}} 只可放在最后：{path}")
    return text


def read_memory(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        with path.open(encoding="utf-8", newline="") as file:
            text = file.read(10_001)
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"config.yaml: memory.prompt_file 无法读取 UTF-8 文件：{path}") from exc
    lines = text.splitlines()
    if len(text) > 10_000 or len(lines) > 200 or any(len(line) > 1_024 for line in lines):
        raise ValueError(f"config.yaml: memory.prompt_file 超过 200 行、每行 1024 字符或总计 10000 字符：{path}")
    return text if text.strip() else ""


def render(template: str, workspace: str | None, memory: str, *, extra_rule: str = "") -> str:
    memory_block = f"## 固定记忆\n{memory}" if memory else ""
    middle = "\n\n".join(block for block in (extra_rule, memory_block) if block)
    if not middle:
        template = template.replace("{{memory}}\n\n", "").replace("{{memory}}\n", "").removesuffix("{{memory}}")
    values = {"memory": middle, "workspace": workspace or ""}
    return _SLOTS.sub(lambda slot: values[slot[1]], template).strip()
