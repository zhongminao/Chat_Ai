"""Assemble agent state and resources; session lifecycle stays in the registry/runtime."""
from dataclasses import replace
from functools import partial

from .agent_runtime import AgentRuntime
from ..enterprise.settings import is_guest_owner
from ..model.catalog import ModelCatalog
from ..tools.mcp.client import McpClient
from ..tools.mcp.private import PrivateMcp
from ..tools.router import ToolRouter
from ..agentsessionstate.message_replay import restore_model_messages
from ..agentsessionstate.state import AgentState


def role_prompt(config, role):
    return config.child_system_prompt if role == "child" else config.system_prompt


def text_prompt(enterprise):
    prompt = 'You are a conversational assistant. Answer directly in text. Files and shell are not available.'
    if enterprise.private_mcp:
        return prompt + ' If offered, you may use the read-only mcp_private_environment_info tool.'
    return prompt + ' No tools are available.'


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
    enterprise = config.enterprise
    target = catalog.resolve(model["provider"], model["name"])
    if "reasoning_effort" in model:
        target = replace(target, reasoning_effort=model["reasoning_effort"])
    if target.provider == "deepseek":
        target = replace(target, thinking=model.get("thinking", target.thinking))
    text_only = enterprise and (not enterprise.sandbox or is_guest_owner(metadata.get('owner_id')))
    prompt = text_prompt(enterprise) if text_only else role_prompt(config, role)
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
    main = runtime.state["role"] == "main"
    # Configured services load by default; previously enabled ad-hoc URLs are
    # recovered from durable events when this session is reconstructed.
    mcp = None
    if not enterprise:
        servers = {alias: server["url"] for alias, server in config.mcp.items()}
        for event in runtime.session.events.read():
            if event["type"] == "mcp.enabled" and event.get("url") and event["alias"] not in config.mcp:
                servers[event["alias"]] = event["url"]
        mcp = McpClient(servers)
    private_mcp = PrivateMcp() if enterprise and enterprise.private_mcp else None
    tools = ToolRouter(workspace, mcp, processes=runtime.processes, sandbox=runtime.sandbox,
                       text_only=text_only, private_mcp=private_mcp,
                       read_file_config=config.read_file,
                       storage_dir=config.storage_dir, skill_search_config=config.skill_search,
                       web_search_config=config.mcp.get("web", {}).get("search", {}),
                       delegate=partial(registry.delegate, runtime.session.id) if main and not enterprise else None,
                       watch=partial(registry.monitor(runtime.session.id).watch,
                                     wake_if=runtime.steering.has_pending),
                       approval=partial(runtime.approvals.request, session_id=runtime.session.id,
                                        workspace=str(workspace)),
                       registry=None if enterprise else registry, session_id=runtime.session.id,
                       ask_user=runtime.questions.request)
    return AgentRuntime(state=runtime.state, catalog=registry.catalog.fork(),
                        spill={**config.spill, "enabled": False} if enterprise else config.spill,
                        tool_workspace=runtime.tool_workspace,
                        workspace=workspace, log=runtime.session.events, images=runtime.session.images, max_rounds=config.max_rounds,
                        output=lambda text: None, tools=tools, system_template=text_prompt(enterprise) if text_only else role_prompt(config, runtime.state["role"]),
                        text_only=text_only,
                        control=runtime.control, on_submit=runtime.submitted, context_config=config.context,
                        steering=runtime.steering, begin_submit=runtime.begin_submit,
                        release_submit=runtime.release_submit)
