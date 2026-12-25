"""Client-managed Responses history and streaming adaptation for the model loop."""
from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from .http_client import ModelHttpClient
from .protocol import ModelChunk, ModelStreamInterrupted, ToolCallDelta
from .request_messages import request_messages
from .stream_guard import ModelStreamGuard


_VIDEO_ROW = "__responses_video_row"
_VIDEO_CAPTION = "视频已作为原始 MP4 附在本条消息中，可直接查看，无需调用工具重新读取。"


def _input_part(part: dict) -> dict:
    if part["type"] == "text":
        return {"type": "input_text", "text": part["text"]}
    if part["type"] == "image_url":
        image = part["image_url"]
        return {"type": "input_image", "image_url": image["url"],
                "detail": image.get("detail", "auto")}
    raise ValueError(f"Unsupported Responses history content type: {part['type']}")


def _request_input(messages: list[dict], images, read_images: bool, files,
                   read_videos: bool) -> list[dict]:
    source, by_row = [], {}
    unique = {}
    for index, message in enumerate(messages):
        copied = {key: value for key, value in message.items() if key not in {"videos", _VIDEO_ROW}}
        if read_videos and message["role"] == "user" and (ids := message.get("videos")):
            # Shared conversion can insert synthetic tool-image observations. A marker on
            # copied rows preserves the original placement without matching on text.
            copied[_VIDEO_ROW] = index
            by_row[index] = []
            for identifier in ids:
                if identifier not in unique:
                    unique[identifier] = None
                    by_row[index].append(identifier)
        source.append(copied)

    converted = request_messages(source, images, read_images=read_images)
    urls = {}
    if unique:
        if files is None:
            raise ValueError("视频存储未配置")
        urls = files.video_data_urls(list(unique))
        if not unique.keys() <= urls.keys():
            raise ValueError("视频存储未返回全部视频")

    output = []
    for message in converted:
        role, content = message["role"], message.get("content")
        if role == "tool":
            output.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                           "output": content})
            continue
        if isinstance(content, list):
            content = [_input_part(part) for part in content]
        if video_ids := by_row.get(message.get(_VIDEO_ROW)):
            if not isinstance(content, list):
                content = [{"type": "input_text", "text": content}] if content else []
            content.append({"type": "input_text", "text": _VIDEO_CAPTION})
            content.extend({"type": "input_video", "video_url": urls[identifier]}
                           for identifier in video_ids)
        if content or role != "assistant":
            output.append({"type": "message", "role": role,
                           "content": "" if content is None else content})
        if role == "assistant":
            for call in message.get("tool_calls", []):
                output.append({"type": "function_call", "call_id": call["id"],
                               "name": call["function"]["name"],
                               "arguments": call["function"]["arguments"]})
    return output


def build_request_options(model: str, messages: list[dict], tools: list[dict], provider, *,
                          images=None, read_images: bool = True, files=None,
                          read_videos: bool = False) -> dict:
    """Build one stateless request; only trusted store references become video data."""
    options = {"model": model, "input": _request_input(messages, images, read_images, files,
                                                      read_videos),
               "stream": True, "store": False}
    if tools:
        options["tools"] = [{"strict": False, **tool["function"], "type": "function"}
                            for tool in tools]
    if effort := provider.request_options().get("reasoning_effort"):
        options["reasoning"] = {"effort": effort}
    return options


def _reject_non_json_constant(value: str) -> None:
    raise ValueError("Non-JSON numeric constant")


def _usage(usage: dict | None) -> dict | None:
    if not usage:
        return None
    aliases = {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens",
               "total_tokens": "total_tokens", "input_tokens_details": "prompt_tokens_details",
               "output_tokens_details": "completion_tokens_details"}
    return {target: usage[source] for source, target in aliases.items() if source in usage} or None


@dataclass
class _Call:
    item_id: str | None = None
    call_id: str | None = None
    name: str | None = None
    initial: str = ""
    fragments: list[str] = field(default_factory=list)
    snapshot: str | None = None

    def identify(self, *, item_id=None, call_id=None, name=None) -> None:
        for field_name, value in (("item_id", item_id), ("call_id", call_id), ("name", name)):
            if value is None:
                continue
            previous = getattr(self, field_name)
            if not isinstance(value, str) or not value or (previous is not None and previous != value):
                raise RuntimeError("Responses function-call identity changed or was malformed")
            setattr(self, field_name, value)

    def record_final(self, arguments: str) -> None:
        if not isinstance(arguments, str) or (self.snapshot is not None and self.snapshot != arguments):
            raise RuntimeError("Responses function-call argument snapshots disagree")
        self.snapshot = arguments

    def verify(self, item: dict) -> str:
        if item.get("status") not in (None, "completed"):
            raise RuntimeError("Responses returned an incomplete function call")
        if not item.get("call_id") or not item.get("name"):
            raise RuntimeError("Responses function call has no call ID or name")
        self.identify(item_id=item.get("id"), call_id=item["call_id"], name=item["name"])
        arguments = item.get("arguments")
        self.record_final(arguments)
        # Apply an inexpensive cap before JSON parsing the completed snapshot.
        if len(arguments) > ModelStreamGuard.MAX_TOOL_BYTES:
            raise RuntimeError("Responses function-call argument budget exceeded")
        # `added` is a snapshot, `delta` is incremental, and both `done` events
        # are full snapshots. Some servers repeat the added prefix in deltas.
        fragments = "".join(self.fragments)
        if not (arguments.startswith(self.initial + fragments)
                or (fragments.startswith(self.initial) and arguments.startswith(fragments))):
            raise RuntimeError("Responses function-call deltas disagree with completed arguments")
        try:
            decoded = json.loads(arguments, parse_constant=_reject_non_json_constant)
        except (ValueError, RecursionError):
            raise RuntimeError("Responses returned invalid function-call arguments") from None
        if not isinstance(decoded, dict):
            raise RuntimeError("Responses function-call arguments are not a JSON object")
        return arguments


def _tool_deltas(events: dict[int, _Call], output: list[dict]) -> tuple[ToolCallDelta, ...]:
    """Validate all calls against the completed response before exposing any."""
    guard = ModelStreamGuard()
    deltas = []
    completed_indices = set()
    call_ids = set()
    for index, item in enumerate(output):
        if not isinstance(item, dict):
            raise RuntimeError("Responses stream returned a malformed output item")
        if item.get("type") != "function_call":
            continue
        completed_indices.add(index)
        call = events.get(index, _Call())
        arguments = call.verify(item)
        if call.call_id in call_ids:
            raise RuntimeError("Responses returned duplicate function-call IDs")
        call_ids.add(call.call_id)
        # Chunk large full snapshots back into bounded deltas for the common assembler.
        header = ToolCallDelta(index=index, id=call.call_id, name=call.name)
        guard.check(header)
        deltas.append(header)
        chars_per_delta = guard.MAX_SINGLE_DELTA_BYTES // 4
        for start in range(0, len(arguments), chars_per_delta):
            delta = ToolCallDelta(index=index, arguments=arguments[start:start + chars_per_delta])
            guard.check(delta)
            deltas.append(delta)
    if not events.keys() <= completed_indices:
        raise RuntimeError("Responses completion omitted an announced function call")
    return tuple(deltas)


def _parse_events(events: Iterable[dict]) -> Iterator[ModelChunk]:
    calls: dict[int, _Call] = {}
    guard = ModelStreamGuard()
    displayed = set()
    for event in events:
        kind = event.get("type")
        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            if text := event.get("delta"):
                displayed.add((event.get("output_index", 0), event.get("content_index", 0)))
                yield ModelChunk(content=text)
        elif kind in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            if text := event.get("delta"):
                yield ModelChunk(reasoning=text)
        elif kind in {"response.output_item.added", "response.output_item.done"}:
            item = event["item"]
            if item.get("type") != "function_call":
                continue
            index = event["output_index"]
            call = calls.setdefault(index, _Call())
            call.identify(item_id=item.get("id"), call_id=item.get("call_id"), name=item.get("name"))
            if kind == "response.output_item.added":
                initial = item.get("arguments") or ""
                guard.check(ToolCallDelta(index=index, id=call.call_id or "", name=call.name or "",
                                          arguments=initial))
                call.initial = initial
                if initial.strip():
                    yield ModelChunk(parameter_progress=True)
            else:
                if item.get("status") not in (None, "completed"):
                    raise RuntimeError("Responses returned an incomplete function call")
                call.record_final(item.get("arguments"))
        elif kind in {"response.function_call_arguments.delta", "response.function_call_arguments.done"}:
            index = event["output_index"]
            call = calls.setdefault(index, _Call())
            call.identify(item_id=event.get("item_id"), name=event.get("name"))
            if kind.endswith(".delta"):
                delta = event["delta"]
                guard.check(ToolCallDelta(index=index, arguments=delta))
                call.fragments.append(delta)
                if delta.strip():
                    yield ModelChunk(parameter_progress=True)
            else:
                call.record_final(event.get("arguments"))
        elif kind == "response.completed":
            response = event.get("response")
            if (not isinstance(response, dict) or response.get("status") != "completed"
                    or not isinstance(response.get("output"), list)
                    or response.get("error") is not None or response.get("incomplete_details") is not None):
                raise RuntimeError("Responses stream returned an invalid completion")
            output = response["output"]
            deltas = _tool_deltas(calls, output)
            for index, item in enumerate(output):
                if item.get("type") != "message":
                    continue
                for part_index, part in enumerate(item.get("content", [])):
                    if (index, part_index) in displayed:
                        continue
                    if part.get("type") == "output_text" and (text := part.get("text")):
                        yield ModelChunk(content=text)
                    elif part.get("type") == "refusal" and (text := part.get("refusal")):
                        yield ModelChunk(content=text)
            yield ModelChunk(tool_deltas=deltas, finish_reason="tool_calls" if deltas else "stop",
                             usage=_usage(response.get("usage")))
            return
        elif kind in {"response.failed", "response.incomplete", "response.cancelled",
                      "response.error", "error"}:
            raise RuntimeError(f"Responses stream did not complete ({kind})")
    raise ModelStreamInterrupted("Responses stream ended without response.completed")


def stream(client, model: str, messages: list[dict], tools: list[dict], provider,
           context=None, images=None, read_images: bool = True, files=None,
           read_videos: bool = False) -> Iterator[ModelChunk]:
    options = build_request_options(model, messages, tools, provider, images=images,
                                    read_images=read_images, files=files, read_videos=read_videos)
    if isinstance(client, ModelHttpClient):
        yield from client.stream_responses(options, context, parse=_parse_events)
        return
    response = client.stream_responses(options, context)
    try:
        yield from _parse_events(response)
    finally:
        if close := getattr(response, "close", None):
            close()
