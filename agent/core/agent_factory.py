"""Assemble agent state and resources; session lifecycle stays in the registry/runtime."""
from dataclasses import replace
from functools import partial

from .agent_runtime import AgentRuntime
from ..enterprise.settings import is_guest_owner
from ..model.catalog import ModelCatalog
from ..tools.mcp.client import McpClient
from ..tools.router import ToolRouter
from ..agentsessionstate.message_replay import restore_model_messages
from ..agentsessionstate.state import AgentState


def role_prompt(config, role):
    return config.child_system_prompt if role == "child" else config.system_prompt


def system_prompt(config, role, owner_id):
    if config.enterprise:
        if not config.enterprise.sandbox:
            return 'You are a conversational assistant. Answer directly in text. No tools are available.'
        downloads = (' 输出可下载文件时，使用相对于工作区的 Markdown 链接，例如 [下载](./result.txt)。'
                     if config.enterprise.file_uploads else '')
        if is_guest_owner(owner_id):
            return ('你是编程助手。文件和 Bash 工具仅能用于当前会话的 gVisor 沙箱，工作目录：{workspace}。'
                    '只使用实际提供的工具。不可直接访问网络、宿主文件或其他会话。' + downloads)
        return role_prompt(config, role) + downloads
    return role_prompt(config, role)


def restore_session_model(config, catalog, model, *, explicit=False):
    model = catalog.restore_route(model, explicit=explicit)
    # Keep retired identities in the journal, but use the configured default at runtime.
    if config.enterprise and config.enterprise.guests and not catalog.allows(model['provider'], model['name']):
        return catalog.default().as_dict()
    return model


def build_state(config, metadata: dict, records: list[dict], workspace, catalog=None) -> AgentState:
    role = "child" if metadata.get("parent_session_id") else "main"
    catalog = catalog or ModelCatalog(config.providers_file)
    model = metadata.get("model") or catalog.default().as_dict()
    explicit_route = metadata.get("modelRouteExplicit", False)
    for event in records:
        if event["type"] == "model.changed":
            model = event["new"]
            explicit_route = event.get("modelRouteExplicit", False)
    model = restore_session_model(config, catalog, model, explicit=explicit_route)
    target = catalog.resolve(model["provider"], model["name"])
    if "reasoning_effort" in model:
        target = replace(target, reasoning_effort=model["reasoning_effort"])
    if target.provider == "deepseek":
        target = replace(target, thinking=model.get("thinking", target.thinking))
    prompt = system_prompt(config, role, metadata.get("owner_id"))
    return {
        "role": role,
        "model": target.as_dict(),
        "messages": restore_model_messages(records, {
            "role": "system", "content": prompt.replace("{workspace}", str(workspace)),
        }),
        "execution": None,
    }


def build_agent(runtime) -> AgentRuntime:
    registry = runtime.registry
    config = registry.config
    workspace = runtime.session.workspace
    enterprise = config.enterprise
    text_only = enterprise is not None and runtime.sandbox is None
    role = runtime.state["role"]
    owner = runtime.meta.get("owner_id")
    guest = bool(enterprise and is_guest_owner(owner))
    prompt = system_prompt(config, role, owner)
    # Configured services load by default; previously enabled ad-hoc URLs are
    # recovered from durable events when this session is reconstructed.
    mcp = None
    if not enterprise:
        servers = {alias: server["url"] for alias, server in config.mcp.items()}
        for event in runtime.session.events.read():
            if event["type"] == "mcp.enabled" and event.get("url") and event["alias"] not in config.mcp:
                servers[event["alias"]] = event["url"]
        mcp = McpClient(servers)
    elif not text_only and enterprise.mcp:
        mcp = McpClient({alias: spec["url"] for alias, spec in enterprise.mcp.items()},
                        allowed_tools={alias: spec["tools"] for alias, spec in enterprise.mcp.items()})
    web_search = ({"rerank_url": enterprise.web_rerank_url} if enterprise
                  else config.mcp.get("web", {}).get("search", {}))
    tools = ToolRouter(workspace, mcp, processes=runtime.processes, sandbox=runtime.sandbox,
                       text_only=text_only,
                       read_file_config=config.read_file,
                       storage_dir=config.storage_dir, skill_search_config=config.skill_search,
                       web_search_config=web_search,
                       delegate=partial(registry.delegate, runtime.session.id) if role == "main" and not enterprise else None,
                       watch=partial(registry.monitor(runtime.session.id).watch,
                                     wake_if=runtime.steering.has_pending) if not guest else None,
                       approval=partial(runtime.approvals.request, session_id=runtime.session.id,
                                        workspace=str(runtime.tool_workspace)),
                       registry=None if enterprise else registry, session_id=runtime.session.id,
                       ask_user=None if guest else runtime.questions.request)
    return AgentRuntime(state=runtime.state, catalog=registry.catalog.fork(),
                        spill={**config.spill, "enabled": False} if enterprise else config.spill,
                        tool_workspace=runtime.tool_workspace,
                        workspace=workspace, log=runtime.session.events, images=runtime.session.images, max_rounds=config.max_rounds,
                        output=lambda text: None, tools=tools, system_template=prompt,
                        allow_submit=not text_only and not guest,
                        control=runtime.control, on_submit=runtime.submitted, context_config=config.context,
                        steering=runtime.steering, begin_submit=runtime.begin_submit,
                        release_submit=runtime.release_submit)
