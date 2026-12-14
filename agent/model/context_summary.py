"""A cancellable summary request, isolated from agent tools and execution state."""
import json

from .openai_compatible import stream
from .responses import stream as responses_stream


def summarize_context(client, model, provider, selected, config, context, *, protocol="chat_completions"):
    def without_reasoning(messages):
        return [{key: value for key, value in message.items() if key != "reasoning_content"} for message in messages]

    prompt = config["prompt_file"].read_text(encoding="utf-8")
    messages = [{"role": "system", "content": prompt}, {
        "role": "user", "content": json.dumps({
            "history_to_summarize": without_reasoning(selected["history"]),
            "retained_context": without_reasoning(selected["retained"]),
        }, ensure_ascii=False),
    }]
    parts = []
    reason = None
    stream_request = responses_stream if protocol == "responses" else stream
    for chunk in stream_request(client, model, messages, [], provider, context=context):
        if chunk.tool_deltas:
            raise ValueError("摘要请求不允许调用工具")
        parts.append(chunk.content)
        reason = chunk.finish_reason or reason
    context.cancellation.raise_if_cancelled()
    if reason != "stop":
        raise ValueError(f"上下文摘要未正常完成（{reason}），未保存不完整摘要。")
    return "".join(parts)
