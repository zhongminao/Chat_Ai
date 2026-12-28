import os
import yaml
from dataclasses import dataclass, field
from pathlib import Path

from .prompts import read_template
from ..enterprise.settings import EnterpriseSettings, load_enterprise
from ..model.catalog import ModelCatalog
from ..tools.approval import MODES
from ..tools.extractive import DEFAULT_CONTEXT_CHARS


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config.yaml"


@dataclass(frozen=True)
class Config:
    model: dict[str, str]
    storage_dir: Path
    providers_file: Path
    spill: dict[str, int | bool | str]
    mcp: dict[str, dict]
    max_rounds: int
    system_prompt_file: Path
    child_system_prompt_file: Path
    memory_prompt_file: Path | None = None
    context: dict = field(default_factory=dict)
    approval_mode: str = "audit"
    read_file: dict[str, int] = field(default_factory=dict)
    skill_search: dict[str, str] = field(default_factory=dict)
    enterprise: EnterpriseSettings | None = None


def _path(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (root / path).resolve()


def load(path: Path | None = None) -> Config:
    config_path = Path(path or os.environ.get("CHAT_AI_CONFIG") or DEFAULT_CONFIG).expanduser().resolve()
    root = config_path.parent
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    max_rounds = data.get("max_rounds", 200)
    if type(max_rounds) is not int or max_rounds < 1:
        raise ValueError("config.yaml: max_rounds 必须是正整数")
    prompts = {}
    for key in ("system_prompt_file", "child_system_prompt_file"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"config.yaml: {key} 必须是非空文件路径")
        prompts[key] = _path(root, value.strip())
        read_template(prompts[key], key)

    memory = data.get("memory", {})
    if not isinstance(memory, dict) or type(memory.get("enabled", False)) is not bool:
        raise ValueError("config.yaml: memory 必须是映射，memory.enabled 必须是布尔值")
    memory_path = None
    if memory.get("enabled"):
        value = memory.get("prompt_file", str(prompts["system_prompt_file"].with_name("memory.md")))
        if not isinstance(value, str) or not value.strip():
            raise ValueError("config.yaml: memory.prompt_file 必须是非空文件路径")
        memory_path = _path(root, value.strip())

    providers_file = _path(
        root,
        data.get("providers_file", "agent/model/providers/providers.yaml"),
    )
    catalog = ModelCatalog(providers_file)
    context = dict(data.get("context") or {})
    context.setdefault("enabled", False)
    if type(context["enabled"]) is not bool:
        raise ValueError("config.yaml: context.enabled 必须是布尔值")
    context.setdefault("trigger_tokens", 110592)
    if type(context["trigger_tokens"]) is not int or context["trigger_tokens"] < 1:
        raise ValueError("config.yaml: context.trigger_tokens 必须是正整数")
    thresholds = context.setdefault("model_trigger_tokens", {})
    if not isinstance(thresholds, dict) or any(
        not isinstance(key, str) or not key or type(value) is not int or value < 1
        for key, value in thresholds.items()
    ):
        raise ValueError("config.yaml: context.model_trigger_tokens 必须为 provider 到正整数的映射")
    context["prompt_file"] = _path(root, context.get("prompt_file", "prompts/context_compaction.md"))
    if context["enabled"] and not context["prompt_file"].is_file():
        raise ValueError("config.yaml: context.prompt_file 不存在")
    spill = dict(data.get("spill") or {})
    for key, default in (("max_inline_chars", 20000), ("max_preview_chars", 24000)):
        value = spill.get(key, default)
        if type(value) is not int or value < 512:
            raise ValueError(f"config.yaml: spill.{key} 必须为不小于 512 的整数")
    if spill.get("enabled", True):
        directory = spill.get("directory", ".spill")
        if (not isinstance(directory, str) or not directory.strip()
                or Path(directory).expanduser().is_absolute() or ".." in Path(directory).parts):
            raise ValueError("config.yaml: spill.directory 必须为工作区内的相对路径")
    read_file = dict(data.get("read_file") or {})
    for key, minimum in (("limit", 1), ("max_line_chars", 12)):
        value = read_file.get(key, 50 if key == "limit" else 3000)
        if type(value) is not int or value < minimum:
            raise ValueError(f"config.yaml: read_file.{key} 必须为不小于 {minimum} 的整数")
    mcp = data.get("mcp") or {}
    if not isinstance(mcp, dict):
        raise ValueError("config.yaml: mcp 必须为服务别名到配置的映射")
    for alias, server in mcp.items():
        if (not isinstance(alias, str) or not alias or not isinstance(server, dict)
                or not isinstance(server.get("url"), str) or not server["url"].strip()):
            raise ValueError(f"config.yaml: mcp.{alias} 必须包含非空 url，不再使用 URL 字符串简写")
    web_search = mcp.get("web", {}).get("search", {})
    if not isinstance(web_search, dict):
        raise ValueError("config.yaml: mcp.web.search 必须为配置映射")
    context_chars = web_search.get("context_chars", DEFAULT_CONTEXT_CHARS)
    if type(context_chars) is not int or context_chars < 1:
        raise ValueError("config.yaml: mcp.web.search.context_chars 必须为正整数")
    rerank_url = web_search.get("rerank_url", "")
    if not isinstance(rerank_url, str) or (rerank_url and not rerank_url.startswith(("http://", "https://"))):
        raise ValueError("config.yaml: mcp.web.search.rerank_url 必须为 HTTP(S) URL 或空字符串")
    enterprise = load_enterprise(data.get("enterprise"))
    skill_search = {}
    if enterprise is None:
        from ..workflows.skill_search.index import EMBED_URL, RERANK_URL

        skill_search = data.get("skill_search", {})
        if not isinstance(skill_search, dict):
            raise ValueError("config.yaml: skill_search 必须为配置映射")
        skill_search = {**{"embed_url": EMBED_URL, "rerank_url": RERANK_URL}, **skill_search}
        for key in ("embed_url", "rerank_url"):
            url = skill_search[key]
            if not isinstance(url, str) or (url and not url.startswith(("http://", "https://"))):
                raise ValueError(f"config.yaml: skill_search.{key} 必须为 HTTP(S) URL 或空字符串")
    storage_dir = _path(root, data.get("storage_dir", "storage"))
    approval_mode = (data.get("approval") or {}).get("mode", "audit")
    if approval_mode not in MODES:
        raise ValueError("config.yaml: approval.mode 必须为 audit 或 full_access")

    return Config(
        model=catalog.default().as_dict(),
        enterprise=enterprise,
        storage_dir=storage_dir,
        skill_search=skill_search,
        providers_file=providers_file,
        spill=spill,
        read_file=read_file,
        mcp=mcp,
        max_rounds=max_rounds,
        context=context,
        approval_mode=approval_mode,
        memory_prompt_file=memory_path,
        **prompts,
    )
