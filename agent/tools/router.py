import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

from ..core.cancellation import ExecutionContext, RunCancelled
from ..storage.images import ImageStore
from ..workflows.skill_search.graph import search_skills
from ..workflows.skill_search.index import EMBED_URL, INDEX_NAME, RERANK_URL
from ..workflows.skill_search.nodes import SkillContext
from ..workflows.web_search.graph import prepare_web_search
from ..workflows.web_search.nodes import web_search_output
from .executor import execute
from .images import read_image
from .processes import ProcessSessions
from .result import ToolResult
from .mcp.client import McpClient
from .mcp.results import convert_result
from .mcp.private import SCHEMA as PRIVATE_MCP_SCHEMA, TOOL_NAME as PRIVATE_MCP_TOOL
from .schema import ASK_USER_SCHEMA, DELEGATE_SCHEMA, WATCH_SCHEMA, INSPECT_AGENT_SCHEMA, NOTIFY_SCHEMA, INBOX_SCHEMA, READ_MAIL_SCHEMA, ENABLE_MCP_SCHEMA, TOOL_SCHEMAS
from .extractive import DEFAULT_CONTEXT_CHARS
from . import mailbox


SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"


class ToolRouter:
    def __init__(self, workspace, mcp: McpClient | None = None, delegate=None, watch=None, images: ImageStore | None = None, approval=None, registry=None, session_id=None, read_file_config=None, web_search_config=None, ask_user=None, *, storage_dir=None, skill_search_config=None, processes=None, sandbox=None, text_only=False, private_mcp=None):
        self.workspace = workspace
        self.sandbox = sandbox
        self.processes = processes if processes is not None else ProcessSessions(workspace)
        self.read_file_config = read_file_config or {}
        self.web_search_config = web_search_config or {}
        self.skill_search_config = skill_search_config or {}
        self.skill_index = Path(storage_dir or SKILLS_ROOT.parent / "storage") / INDEX_NAME
        self.registry = registry
        self.session_id = session_id
        self.approval = approval
        self.ask_user = ask_user
        self.mcp = mcp
        self.private_mcp = private_mcp
        self.delegate = delegate
        self.watch = watch
        self.submit = None
        self.images = images
        self.vision = False
        self.pending_tools: dict[str, tuple[str, dict, list[dict]]] = {}
        private_schemas = [deepcopy(PRIVATE_MCP_SCHEMA)] if private_mcp and private_mcp.available else []
        if text_only:
            self.schemas = private_schemas
            return
        schemas = TOOL_SCHEMAS + (mcp.schemas if mcp else [])
        if sandbox is not None:
            from ..enterprise.runner import TOOL_NAMES
            schemas = [schema for schema in schemas if schema['function']['name'] in TOOL_NAMES]
        self.schemas = deepcopy(schemas) + private_schemas
        for schema in self.schemas:
            if schema["function"]["name"] == "read_file":
                schema["function"]["parameters"]["properties"]["limit"]["default"] = self.read_file_config.get("limit", 50)
            fn = schema["function"]
            if mcp and mcp.tools.get(fn["name"]) == ("web", "search"):
                fn["description"] = (
                    "搜索网页。默认 SearXNG，自动抓取前 15 个不同链接的正文。"
                    "外网搜索请设置 enhanced=true，使用付费 DeepSeek Search 渠道并请求正文。"
                    "查实时或指定时点的热搜时，以来源原文标注的榜单更新时间、采集时间或快照时间"
                    "及对应排名为准。网页发布日期仅供参考。用户指定到分钟时，核对榜单的具体时分。"
                    "无法确认榜单时点时，在回答中说明证据缺口。"
                )
                limit_schema = fn.get("parameters", {}).get("properties", {}).get("limit")
                if limit_schema is not None:
                    limit_schema["description"] = (
                        "优先展示的条数。时效查询展示摘录，普通查询小于 10 时在预算内优先展示来源全文。"
                    )
        if sandbox is None:
            self.schemas.append(ENABLE_MCP_SCHEMA)
        if ask_user:
            self.schemas.append(deepcopy(ASK_USER_SCHEMA))
        if delegate:
            self.schemas.extend([DELEGATE_SCHEMA, INSPECT_AGENT_SCHEMA])
        if watch:
            self.schemas.append(WATCH_SCHEMA)
        if registry is not None and session_id:
            self.schemas.extend([NOTIFY_SCHEMA, INBOX_SCHEMA, READ_MAIL_SCHEMA])

    def commit_pending_tools(self) -> list[tuple[str, str]]:
        if not self.pending_tools:
            return []
        enabled = []
        for alias, (url, tools, schemas) in self.pending_tools.items():
            self.mcp.servers[alias] = url
            self.mcp.tools.update(tools)
            self.schemas.extend(schemas)
            enabled.append((alias, url))
        self.pending_tools.clear()
        return enabled

    def enable_mcp(self, url: str) -> str:
        if not isinstance(url, str):
            raise ValueError("MCP URL must be a string")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("MCP URL must be an HTTP(S) endpoint")
        if self.mcp is None:
            self.mcp = McpClient({})
        alias = "dynamic_" + hashlib.sha256(url.encode()).hexdigest()[:12]
        if alias in self.mcp.servers:
            if self.mcp.servers[alias] != url:
                raise ValueError("MCP alias collision")
            if alias in (server for server, _ in self.mcp.tools.values()):
                return f"MCP service already enabled: {alias}"
        if alias in self.pending_tools:
            return "MCP service already pending"
        tools, schemas = self.mcp.discover_url(url, alias)
        if not tools:
            raise ValueError("MCP service returned no tools")
        self.pending_tools[alias] = (url, tools, schemas)
        return f"MCP service discovered: {alias}; {len(tools)} tools available on next model request"

    def call(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ExecutionContext | None = None,
        *, run_id: str | None = None, call_id: str | None = None, on_start=None,
    ) -> str | ToolResult:
        if not any(schema["function"]["name"] == name for schema in self.schemas):
            return f"[tool error] 当前工具不可用：{name}"
        arguments = deepcopy(arguments)
        decision = "approved"
        if self.approval and not (name == PRIVATE_MCP_TOOL and self.private_mcp) and name not in {"notify_agent", "agent_inbox", "read_agent_message", "inspect_agent"}:
            decision = self.approval(name, arguments, context, run_id=run_id, call_id=call_id,
                                     is_mcp=bool(self.mcp and name in self.mcp.tools))
            if not decision:
                return "[tool denied] 用户拒绝本次操作；此工具未执行。请尊重该决定，不要换用其他工具执行同一操作。"
        if context:
            context.cancellation.raise_if_cancelled()
        if on_start:
            on_start()
        is_mcp = bool(self.mcp and name in self.mcp.tools)
        try:
            if name == PRIVATE_MCP_TOOL and self.private_mcp:
                return self.private_mcp.call(name, arguments, context)
            if self.sandbox and name in {"bash", "write_stdin", "read_file", "write_file", "edit_file"}:
                return self.sandbox.call(name, arguments, context)
            if name == "ask_user":
                return json.dumps(self.ask_user(context=context, run_id=run_id, call_id=call_id, **arguments), ensure_ascii=False)
            if name in {"notify_agent", "agent_inbox", "read_agent_message", "inspect_agent"}:
                if not self.registry or not self.session_id:
                    raise ValueError("agent mailbox is unavailable")
                if name == "notify_agent":
                    value = mailbox.send(self.registry, self.session_id, **arguments)
                elif name == "inspect_agent":
                    value = self.registry.inspect_agent(self.session_id, arguments["session_id"])
                elif name == "agent_inbox":
                    value = mailbox.inbox(self.registry, self.session_id, **arguments)
                else:
                    value = mailbox.read(self.registry, self.session_id, **arguments)
                return json.dumps(value, ensure_ascii=False)
            if name == "read_image":
                if self.images is None:
                    raise ValueError("session image store is unavailable")
                if not self.vision:
                    raise ValueError("当前模型未声明支持视觉，请切换到支持视觉的模型")
                return read_image(self.workspace, self.images, context=context, **arguments)
            if name == "enable_mcp":
                return self.enable_mcp(**arguments)
            if name == "search_skills":
                return search_skills(SkillContext(
                    SKILLS_ROOT, self.skill_index,
                    self.skill_search_config.get("embed_url", EMBED_URL),
                    self.skill_search_config.get("rerank_url", RERANK_URL), context,
                ), **arguments)
            if name in {"delegate", "watch", "submit"}:
                handler = getattr(self, name)
                if handler is None:
                    raise ValueError(f"{name} is unavailable")
                if name == "watch":
                    return json.dumps(handler(context=context, **arguments), ensure_ascii=False)
                return handler(context=context, **arguments) if name == "submit" else handler(**arguments)
            if is_mcp:
                web_search = self.mcp.tools[name] == ("web", "search")
                detail_limit = arguments.get("limit", 5) if web_search else None
                remote_arguments = arguments
                if web_search:
                    if type(detail_limit) is not int or not 1 <= detail_limit <= 50:
                        raise ValueError("网页搜索 limit 必须为 1–50 的整数（详细展示条数）")
                    remote_arguments = {**arguments, "limit": 50}
                # After dispatch a remote tool may finish server-side even if we
                # close the client. Corrections wait for its actual result.
                remote_context = (replace(context, cancellation=context.turn_cancellation)
                                  if context and context.turn_cancellation else context)
                result = self.mcp.call(name, remote_arguments, remote_context)
                output = convert_result(result, self.images, vision=self.vision)
                # Adapt the configured web search only, not unrelated MCP JSON/images.
                if (web_search and not result.is_error
                        and isinstance(output, str)):
                    query = arguments.get("query", "")
                    prepared = prepare_web_search(
                        output, self.mcp, remote_context, query=query,
                        rerank_url=self.web_search_config.get("rerank_url", ""),
                        search_tool=name, detail_limit=detail_limit,
                    )
                    return web_search_output(
                        prepared, query,
                        context_chars=self.web_search_config.get("context_chars", DEFAULT_CONTEXT_CHARS),
                        detail_limit=detail_limit,
                    )
                return output
            if name in {"bash", "write_stdin"}:
                return execute(self.workspace, name, arguments, context, processes=self.processes)
            return execute(self.workspace, name, arguments, context, read_file_config=self.read_file_config,
                           allow_external_write=(name == "write_file" and decision == "full_access"))
        except RunCancelled:
            raise
        except Exception as exc:
            return f"[{'mcp' if is_mcp else 'tool'} error] {type(exc).__name__}: {exc}"
