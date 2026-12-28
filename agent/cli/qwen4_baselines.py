"""Export replay bodies from isolated, fresh agent sessions; never contact a model."""
import argparse
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..agentsessionstate import message_updates
from ..agentsessionstate.config import load
from ..core.session_registry import SessionRegistry
from ..model.openai_compatible import build_request_options
from ..model.providers import create
from ..model.qwen4_prefix import MODEL, PROVIDER

# Reviewed production web MCP schema. Discovery of a new/changed MCP schema
# requires inspection before exporting it into a cross-session warmup body.
_WEB_SCHEMA_SHA256 = "8bee7a6359ec72a4e4f400d65a1c7e4cddd5695733cf508663b771d2d9f22fab"


def export(config, site, variant):
    with TemporaryDirectory(prefix="chat-ai-qwen4-baselines-") as scratch:
        registry = SessionRegistry(replace(config, storage_dir=Path(scratch)))
        try:
            target = registry.catalog.resolve(PROVIDER, MODEL)
            main = registry.create(model=target.as_dict())
            child = registry.create(parent_session_id=main.session.id, model=target.as_dict())
            bodies = {}
            for runtime in (main, child):
                agent = runtime.agent
                role = agent.state["role"]
                discovered = json.dumps(sorted(agent.tools.mcp.schemas, key=lambda tool: tool["function"]["name"]),
                                        ensure_ascii=False, sort_keys=True)
                if hashlib.sha256(discovered.encode()).hexdigest() != _WEB_SCHEMA_SHA256:
                    raise ValueError(f"{role}: discovered MCP schema differs from the reviewed web-only baseline; "
                                     "inspect availability/schema locally before exporting")
                messages = message_updates.receive_user(
                    agent.state, f"Synthetic warmup probe {site}/{role}/{variant}. Reply OK.",
                    current_time="2000-01-01T00:00:00+08:00",
                )["messages"]
                messages, tools = agent.model_request_inputs(messages)
                system = messages[0]["content"]
                prefix, match, tail = system.rpartition(str(agent.workspace))
                if not match or tail or match in prefix:
                    raise ValueError(f"{role}: expected a single workspace path at the end of the system prompt")
                messages = [{**messages[0], "content": prefix + f"/synthetic/chat-ai/{site}/{role}/{variant}/workspace"},
                            *messages[1:]]
                provider = create(target.provider, target.thinking, model=target.name,
                                  reasoning_effort=target.reasoning_effort)
                body = build_request_options(target.name, messages, tools, provider,
                                             read_images=registry.catalog.supports_vision(target.as_dict()))
                # Bound any replay generation, without modifying template inputs.
                bodies[role] = {**body, "max_completion_tokens": 1}
            return bodies
        finally:
            for runtime in registry.items.values():
                runtime.queue.put(None)
            for runtime in registry.items.values():
                runtime.worker.join()
            registry.catalog.close()
            registry.store.database.close()


def _private_open(path, flags):
    return os.open(path, flags, 0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, choices=("host", "kvm"))
    parser.add_argument("--variant", choices=("A", "B"), default="A")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    bodies = export(load(args.config), args.site, args.variant)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    for role, body in bodies.items():
        path = args.output / f"{args.site}-{role}-{args.variant}.json"
        with open(path, "x", encoding="utf-8", opener=_private_open) as file:
            json.dump(body, file, ensure_ascii=False, indent=2)
            file.write("\n")
        print(path)


if __name__ == "__main__":
    main()
