from collections.abc import Iterator
from dataclasses import dataclass
from contextlib import closing
from typing import Any, Protocol

from ..core.cancellation import ExecutionContext
from .http_client import ModelHttpClient
from .protocol import ModelChunk, ModelStreamInterrupted, ToolCallDelta
from .request_messages import request_messages
from ..storage.images import ImageStore


class ProviderAdapter(Protocol):
    def request_options(self) -> dict[str, Any]:
        ...

    def reasoning_for_request(self, message: dict) -> dict:
        ...

    def parse_chunk(self, raw: Any) -> ModelChunk:
        ...


def parse_chunk(raw: Any, reasoning_field: str = "reasoning_content") -> ModelChunk:
    usage = None
    if getattr(raw, "usage", None):
        usage = raw.usage.model_dump()

    if not raw.choices:
        return ModelChunk(usage=usage)

    choice = raw.choices[0]
    delta = choice.delta
    tool_deltas = []
    for item in getattr(delta, "tool_calls", None) or []:
        function = getattr(item, "function", None)
        arguments = getattr(function, "arguments", None)
        tool_deltas.append(
            ToolCallDelta(
                index=getattr(item, "index", 0),
                id=getattr(item, "id", "") or "",
                name=getattr(function, "name", "") or "",
                arguments=arguments or "",
            )
        )

    return ModelChunk(
        content=getattr(delta, "content", None) or "",
        reasoning=getattr(delta, reasoning_field, None) or "",
        tool_deltas=tuple(tool_deltas),
        finish_reason=choice.finish_reason,
        usage=usage,
    )


@dataclass(frozen=True)
class OpenAICompatibleAdapter:
    def request_options(self) -> dict[str, Any]:
        return {}

    def reasoning_for_request(self, message: dict) -> dict:
        return {}

    def parse_chunk(self, raw: Any) -> ModelChunk:
        return parse_chunk(raw, reasoning_field="reasoning_content")


def build_request_options(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    provider: ProviderAdapter,
    *,
    images: ImageStore | None = None,
    read_images: bool = True,
) -> dict[str, Any]:
    options = {
        "model": model,
        "messages": request_messages(messages, images, read_images=read_images, reasoning_for_request=provider.reasoning_for_request),
        "tools": tools,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    options.update(provider.request_options())
    if not tools:
        options.pop("tools", None)

    return options


def stream(
    client: Any,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    provider: ProviderAdapter,
    context: ExecutionContext | None = None,
    images: ImageStore | None = None,
    read_images: bool = True,
) -> Iterator[ModelChunk]:
    options = build_request_options(model, messages, tools, provider, images=images, read_images=read_images)

    def chunks(events):
        saw_tool_delta, finish_reason = False, None
        for raw in events:
            chunk = provider.parse_chunk(raw)
            if chunk.tool_deltas:
                if finish_reason is not None:
                    raise RuntimeError("Chat stream returned tool-call deltas after the finish frame.")
                saw_tool_delta = True
            if chunk.finish_reason is not None:
                if saw_tool_delta and chunk.finish_reason != "tool_calls":
                    raise RuntimeError("Chat tool-call stream did not finish with tool_calls; no tools were executed.")
                finish_reason = chunk.finish_reason
            yield chunk
        if finish_reason is None:
            raise ModelStreamInterrupted("Chat stream ended without a finish frame.")

    if isinstance(client, ModelHttpClient):
        yield from client.stream(options, context, parse=chunks)
    else:
        with closing(client.stream(options, context)) as response:
            yield from chunks(response)
