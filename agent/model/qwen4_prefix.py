"""Stable tool ordering for the local Qwen4 target only."""

MODEL = "Qwen4-35B-A3B"
PROVIDER = "qwen"


def _ordered_objects(value):
    # JSON object key order is not part of JSON Schema semantics, but it is part
    # of the rendered token stream. Keep all array order, descriptions and values.
    if isinstance(value, dict):
        return {key: _ordered_objects(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_ordered_objects(item) for item in value]
    return value


def request_tools(model, tools):
    if (model["provider"], model["name"]) != (PROVIDER, MODEL):
        return tools
    return [_ordered_objects(tool) for tool in sorted(tools, key=lambda tool: tool["function"]["name"])]
