"""Assemble agent state and resources; session lifecycle stays in the registry/runtime."""
from dataclasses import replace
from functools import partial

from .agent_runtime import AgentRuntime
from ..model.catalog import ModelCatalog
from ..tools.mcp.client import McpClient
from ..tools.router import ToolRouter
from ..agentsessionstate.message_replay import restore_model_messages
from ..agentsessionstate.state import AgentState


def role_prompt(config, role):
    return config.child_system_prompt if role == "child" else config.system_prompt


def build_state(config, metadata: dict, records: list[dict], workspace, catalog=None) -> AgentState:
    role = "child" if metadata.get("parent_session_id") else "main"
    catalog = catalog or ModelCatalog(config.providers_file)
    model = metadata.get("model") or catalog.default().as_dict()
    explicit_route = metadata.get("modelRouteExplicit", False)
    for event in records:
        if event["type"] == "model.changed":
            model = event["new"]
            explicit_route = event.get("modelRouteExplicit", False)
    model = catalog.restore_route(model, explicit=explicit_route)
    target = catalog.resolve(model["provider"], model["name"])
    if "reasoning_effort" in model:
        target = replace(target, reasoning_effort=model["reasoning_effort"])
    if target.provider == "deepseek":
        target = replace(target, thinking=model.get("thinking", target.thinking))
    prompt = role_prompt(config, role)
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
    isolated = runtime.sandbox is not None
    main = runtime.state["role"] == "main"
    # Configured services load by default; previously enabled ad-hoc URLs are
    # recovered from durable events when this session is reconstructed.
    servers = {alias: server["url"] for alias, server in config.mcp.items()}
    for event in runtime.session.events.read():
        if event["type"] == "mcp.enabled" and event.get("url") and event["alias"] not in config.mcp:
            servers[event["alias"]] = event["url"]
    tools = ToolRouter(workspace, None if isolated else McpClient(servers), processes=runtime.processes,
                       sandbox=runtime.sandbox,
                       read_file_config=config.read_file,
                       storage_dir=config.storage_dir, skill_search_config=config.skill_search,
                       web_search_config=config.mcp.get("web", {}).get("search", {}),
                       delegate=partial(registry.delegate, runtime.session.id) if main and not isolated else None,
                       watch=partial(registry.monitor(runtime.session.id).watch,
                                     wake_if=runtime.steering.has_pending),
                       approval=partial(runtime.approvals.request, session_id=runtime.session.id,
                                        workspace=str(workspace)),
                       registry=None if isolated else registry, session_id=runtime.session.id,
                       ask_user=runtime.questions.request)
    return AgentRuntime(state=runtime.state, catalog=registry.catalog.fork(),
                        spill={**config.spill, "enabled": False} if isolated else config.spill,
                        tool_workspace=runtime.tool_workspace,
                        workspace=workspace, log=runtime.session.events, images=runtime.session.images, max_rounds=config.max_rounds,
                        output=lambda text: None, tools=tools, system_template=role_prompt(config, runtime.state["role"]),
                        control=runtime.control, on_submit=runtime.submitted, context_config=config.context,
                        steering=runtime.steering, begin_submit=runtime.begin_submit,
                        release_submit=runtime.release_submit)
