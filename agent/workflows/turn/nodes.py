"""Side effects at the boundaries of a single Agent turn."""
from __future__ import annotations

import logging
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict
from zoneinfo import ZoneInfo

from langgraph.graph import END
from langgraph.runtime import Runtime
from langgraph.types import Command

from ...agentsessionstate import completion, context_compaction, message_updates, transitions
from ...agentsessionstate.input import UserInput
from ...core.cancellation import ExecutionContext, RunCancelled
from ...model.buffer import TextBuffer
from ...model.catalog import ModelTarget
from ...model.context_summary import summarize_context
from ...model.openai_compatible import stream
from ...model.responses import stream as responses_stream
from ...model.stream_guard import ModelStreamGuard
from ...model.protocol import ModelStreamInterrupted
from ...model.tokens import count_request_tokens
from ...tools.result import model_tool_text, normalize_result
from ...tools.schema import ToolCall, ToolCallAssembler
from ...tools.spill import spill_tool_output

if TYPE_CHECKING:
    from ...core.agent_runtime import AgentRuntime


logger = logging.getLogger(__name__)


class TurnState(TypedDict):
    prompt: NotRequired[str | UserInput]
    calls: NotRequired[list[ToolCall]]
    stream_recovery_used: NotRequired[bool]
    recovering: NotRequired[bool]
    restrict_tools: NotRequired[bool]
    dispatched_tools: NotRequired[bool]


@dataclass(frozen=True)
class TurnContinuation:
    run_id: str
    round: int
    dispatched_tools: bool


class TurnStreamInterrupted(RuntimeError):
    def __init__(self, continuation: TurnContinuation):
        super().__init__("模型连接中断，恢复未成功。")
        self.continuation = continuation


@dataclass(frozen=True)
class TurnContext:
    agent: AgentRuntime
    execution: ExecutionContext


def prepare_turn(state: TurnState, runtime: Runtime[TurnContext]) -> None:
    agent, context = runtime.context.agent, runtime.context.execution
    run_id = transitions.execution(agent.state)["id"]
    context.cancellation.raise_if_cancelled()
    if "prompt" not in state:
        return  # Same turn; its input and prior tool results are already journaled.
    value = agent.prepare_input(state["prompt"])
    assets = [agent.images.get(image) for image in value.images]
    current_time = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    # Guidance accepted during a stopped turn precedes this new prompt.
    # Do not make a later one-character nudge outrank the earlier request.
    with agent.steering.lock:
        _deliver_inputs(agent, context)
        agent.apply(message_updates.receive_user(agent.state, value.text, value.images,
                                                current_time=current_time, videos=value.videos))
        receipt = {"clientMessageId": value.client_message_id} if value.client_message_id is not None else {}
        media = {"videos": list(value.videos)} if value.videos else {}
        agent.log.append("turn.started", runId=run_id, prompt=value.text, images=assets,
                         currentTime=current_time, **receipt, **media)
        agent.steering.run_id = run_id


@contextmanager
def _step_context(agent, context, step):
    remove = context.cancellation.add_callback(lambda: step.token.cancel("stop"))
    try:
        yield replace(context, cancellation=step.token, turn_cancellation=context.cancellation)
    finally:
        agent.control.end_step(step)
        remove()


def model_round(state: TurnState, runtime: Runtime[TurnContext]) -> Command[Literal["model_round", "tool_batch", "finalize"]]:
    agent, context = runtime.context.agent, runtime.context.execution
    execution = transitions.execution(agent.state)
    run_id = execution["id"]
    recovering = state.get("recovering", False)
    round_no = execution["round"] + (not recovering and execution["phase"] != "model")
    context.cancellation.raise_if_cancelled()
    if round_no >= agent.max_rounds:
        raise RuntimeError("maximum model rounds reached")
    agent.apply(transitions.start_round(agent.state, round_no))
    with _step_context(agent, context, agent.control.start_step("model")) as step_context:
        try:
            return _run_model(agent, step_context, run_id, round_no, recovering=recovering,
                              restrict_tools=state.get("restrict_tools", False))
        except (RunCancelled, ModelStreamInterrupted) as exc:
            with agent.steering.lock:
                _require_running_step(agent, context)
                if step_context.cancellation.is_cancelled():
                    _interrupt_model(agent, run_id, round_no, step_context.cancellation.reason)
                    return Command(update={"recovering": False}, goto="model_round")
                if isinstance(exc, RunCancelled):
                    raise
                _interrupt_model(agent, run_id, round_no, "stream_interrupted")
                dispatched_tools = state.get("dispatched_tools", False)
                if not state.get("stream_recovery_used", False):
                    return Command(update={"stream_recovery_used": True, "recovering": True,
                                           "restrict_tools": dispatched_tools}, goto="model_round")
                agent.steering.close()
                raise TurnStreamInterrupted(TurnContinuation(run_id, round_no, dispatched_tools)) from None
        except Exception:
            with agent.steering.lock:
                _require_running_step(agent, context)
                current = transitions.execution(agent.state)
                if current["phase"] == "model" and current["answer"]:
                    _interrupt_model(agent, run_id, round_no, "stream_error")
            raise


def _interrupt_model(agent, run_id, round_no, reason):
    # Persist visible text, not partially assembled tool calls.
    answer = transitions.execution(agent.state)["answer"]
    if answer:
        agent.apply(message_updates.complete_model(agent.state, answer, []))
    else:
        agent.apply(transitions.update_execution(agent.state, phase="done"))
    agent.log.append("model.interrupted", runId=run_id, round=round_no, answer=answer, reason=reason)


def _run_model(agent, context, run_id, round_no, *, recovering=False, restrict_tools=False):
    _deliver_inputs(agent, context)
    model = agent.state["model"]
    client, provider = agent.catalog.get_binding(ModelTarget(**model))
    vision = agent.catalog.supports_vision(model)
    protocol = agent.catalog.protocol(model)
    agent.tools.vision = vision
    if not recovering:
        try:
            _compact(agent, client, provider, vision, context)
            if _deliver_inputs(agent, context):
                _compact(agent, client, provider, vision, context)
        except ModelStreamInterrupted as exc:
            raise RuntimeError("上下文整理时模型连接中断，未保存不完整的摘要。") from exc
    assembler = ToolCallAssembler()
    stream_guard = ModelStreamGuard()
    text_buffer = TextBuffer()
    finish_reason = None
    usage = None
    reasoning: list[str] = []
    keep_reasoning = model["provider"] == "deepseek" and model["thinking"] == "enabled"

    agent.steering.acknowledge_corrections()
    with agent.steering.lock:
        _require_running_step(agent, context)
        messages, tools = agent.model_request_inputs(agent.state["messages"])
        if recovering:
            notice = ("The previous model stream disconnected. Continue this turn from the existing "
                      "request and results. Preserve any already displayed answer; do not repeat it. "
                      "Any unfinished tool calls from the disconnected stream were discarded.")
            if restrict_tools:
                notice += (" Tools were already dispatched in this turn. Do not repeat those operations. "
                           "If more operations are necessary, explain and ask the user to confirm in a new turn.")
            messages = [*messages, {"role": "system", "content": notice}]
        if restrict_tools:
            # Child reporting is not a replay of an operating tool.
            tools = [tool for tool in tools if agent.state["role"] == "child"
                     and tool["function"]["name"] == "submit"]
        if recovering:
            agent.log.append("model.recovering", runId=run_id, round=round_no)
        agent.log.append("model.started", runId=run_id, round=round_no)
    stream_request = responses_stream if protocol == "responses" else stream
    media = ({"files": agent.files, "read_videos": agent.catalog.supports_video(model)}
             if protocol == "responses" else {})
    last_progress = float("-inf")
    with closing(stream_request(
        client,
        model["name"],
        messages,
        tools,
        provider=provider,
        context=context,
        images=agent.images,
        read_images=vision,
        **media,
    )) as response:
        for chunk in response:
            context.cancellation.raise_if_cancelled()

            if chunk.content:
                agent.apply(transitions.append_answer(agent.state, chunk.content))
                agent.output(chunk.content)
                if piece := text_buffer.add(chunk.content):
                    agent.log.append(
                        "message.delta",
                        durable=False,
                        runId=run_id,
                        round=round_no,
                        text=piece,
                    )

            if keep_reasoning and chunk.reasoning:
                reasoning.append(chunk.reasoning)

            for delta in chunk.tool_deltas:
                stream_guard.check(delta)
                assembler.add(delta.as_dict())
                agent.log.append(
                    "tool_call.delta",
                    durable=False,
                    runId=run_id,
                    round=round_no,
                    delta=delta.as_dict(),
                )

            # Empty/whitespace frames, role metadata, identifiers and usage do
            # not prove that the model is still generating meaningful output.
            if (chunk.content.strip() or chunk.reasoning.strip() or chunk.parameter_progress
                    or any(delta.arguments.strip() for delta in chunk.tool_deltas)):
                now = monotonic()
                if now - last_progress >= 1:
                    agent.log.append("model.progress", durable=False, runId=run_id, round=round_no)
                    last_progress = now

            finish_reason = chunk.finish_reason or finish_reason
            usage = chunk.usage or usage

    # A halt/urgent action wins if it reaches this boundary before model
    # completion. After completion, the next tool admission still checks it.
    with agent.steering.lock:
        _require_running_step(agent, context)

        if piece := text_buffer.flush():
            agent.log.append(
                "message.delta",
                durable=False,
                runId=run_id,
                round=round_no,
                text=piece,
            )

        if assembler.calls and not tools:
            raise RuntimeError("本次续接只生成回复，未执行额外工具。" if restrict_tools
                               else "The model requested tools in a text-only conversation")
        calls = assembler.finish(strict=True)
        if restrict_tools and any(call.name != "submit" for call in calls):
            raise RuntimeError("本次续接只生成回复，未执行额外工具。")
        full_answer = transitions.execution(agent.state)["answer"]
        tool_reasoning = "".join(reasoning) if calls else ""
        agent.apply(message_updates.complete_model(agent.state, full_answer, calls, tool_reasoning))

        agent.log.append(
            "model.completed",
            runId=run_id,
            round=round_no,
            finishReason=finish_reason,
            usage=usage,
            **({"reasoning_content": tool_reasoning} if tool_reasoning else {}),
        )

        agent.control.pending_tools(calls)
        return Command(update={"calls": calls, "recovering": False}, goto="tool_batch" if calls else "finalize")


def tool_batch(state: TurnState, runtime: Runtime[TurnContext]) -> Command[Literal["model_round", "finalize"]]:
    agent, context = runtime.context.agent, runtime.context.execution
    run_id = transitions.execution(agent.state)["id"]
    calls = state["calls"]
    dispatched = state.get("dispatched_tools", False)
    for index, call in enumerate(calls):
        # Share admission with stop and send; neither can race past this boundary.
        with agent.steering.lock:
            stopped = transitions.after_tools(agent.state) != "submit" and _turn_stopped(agent, context)
            urgent = not stopped and agent.steering.has_urgent()
            corrected = not stopped and agent.state["role"] == "child" and agent.steering.has_correction()
            step = None if stopped or urgent or corrected else agent.control.start_step("tool")
        if stopped:
            _cancel_tools(agent, run_id, calls[index:])
            raise RunCancelled()
        if step is None:
            _skip_tools(agent, run_id, calls[index:], urgent=urgent)
            break
        try:
            with _step_context(agent, context, step) as tool_context:
                dispatched = True
                _run_tool(agent, tool_context, run_id, call)
        except RunCancelled:
            if _turn_stopped(agent, context) or not step.token.is_cancelled():
                _cancel_tools(agent, run_id, calls[index:])
                raise
            urgent = agent.steering.has_urgent()
            _tool_result(agent, run_id, call, f"[tool interrupted] {_interruption_reason(urgent)}", status="interrupted")
            _skip_tools(agent, run_id, calls[index + 1:], urgent=urgent)
            break
    agent.control.pending_tools([])
    if transitions.after_tools(agent.state) != "submit" and _turn_stopped(agent, context):
        raise RunCancelled()

    # The model's entire tool-call batch uses the schemas it was shown.
    # Discovered MCP tools are activated only for the next model request.
    for alias, url in agent.tools.commit_pending_tools():
        agent.log.append("mcp.enabled", runId=run_id, alias=alias, url=url)
    next_node = "model_round" if transitions.after_tools(agent.state) == "model" else "finalize"
    return Command(update={"calls": [], "dispatched_tools": dispatched}, goto=next_node)


def finalize(state: TurnState, runtime: Runtime[TurnContext]) -> Command[Literal["model_round", "__end__"]]:
    agent, context = runtime.context.agent, runtime.context.execution
    execution = transitions.execution(agent.state)
    report = execution["report"]
    if report is not None:
        # The submit tool already sealed guidance and saved the report.
        agent.output(report)
        answer = report
    else:
        if agent.begin_submit(context):
            return Command(goto="model_round")
        decision = completion.decide(agent.state, agent.max_rounds)
        if decision == "remind" and not state.get("restrict_tools"):
            agent.release_submit()
            context.cancellation.raise_if_cancelled()
            agent.apply(message_updates.remind_completion(agent.state, completion.REMINDER))
            agent.log.append("completion.reminded", runId=execution["id"], content=completion.REMINDER)
            return Command(goto="model_round")
        if decision != "end":
            raise RuntimeError(completion.MISSING_SUBMIT)
        answer = execution["answer"]

    agent.apply(transitions.complete(agent.state, answer))
    agent.log.append("turn.completed", runId=execution["id"], answer=answer)
    if report is None:
        print()
    return Command(goto=END)


def _run_tool(agent, context, run_id, call):
    started = monotonic()
    round_no = transitions.execution(agent.state)["round"]
    with agent.steering.lock:
        if transitions.after_tools(agent.state) != "submit":
            _require_running_step(agent, context)
        agent.log.append("tool.requested", runId=run_id, tool=call.name, callId=call.id,
                         round=round_no, arguments=call.arguments)
    if call.name == "bash":
        context = replace(context, on_process=lambda process: agent.log.append(
            "tool.process", runId=run_id, tool=call.name, callId=call.id, process=process,
        ))
    output = normalize_result(
        "[tool skipped] Report already submitted."
        if transitions.after_tools(agent.state) == "submit"
        else agent.tools.call(call.name, call.arguments, context, run_id=run_id, call_id=call.id,
                             on_start=lambda: agent.log.append("tool.started", durable=False, runId=run_id,
                                                               tool=call.name, callId=call.id, round=round_no))
    )
    result = spill_tool_output(
        output.text, preview=output.preview, sections=output.sections, detail_limit=output.detail_limit,
        max_inline_chars=int(agent.spill.get("max_inline_chars", 20000)),
        max_preview_chars=int(agent.spill.get("max_preview_chars", 24000)),
        # Keep complete answers and do not spill private collaboration data into the workspace.
        enabled=bool(agent.spill.get("enabled", True)) and call.name not in {
            "ask_user", "inspect_agent", "read_agent_message",
        },
        max_inline_lines=int(agent.spill.get("max_inline_lines", 100)),
        head_lines=int(agent.spill.get("head_lines", 10)),
        tail_lines=int(agent.spill.get("tail_lines", 10)),
        max_line_chars=int(agent.spill.get("max_line_chars", 200)),
        workspace=agent.workspace,
        directory=str(agent.spill.get("directory", ".spill")),
    )
    _tool_result(agent, run_id, call, result, output.model_images, execution=output.execution,
                 duration_ms=round((monotonic() - started) * 1000))


def _turn_stopped(agent, context):
    return agent.control.stopped or context.cancellation.is_cancelled()


def _interruption_reason(urgent):
    return "User marked guidance urgent." if urgent else "Parent sent a correction."


def _skip_tools(agent, run_id, calls, *, urgent):
    for call in calls:
        _tool_result(agent, run_id, call, f"[tool skipped] {_interruption_reason(urgent)}", status="skipped")


def _cancel_tools(agent, run_id, calls):
    for call in calls:
        _tool_result(agent, run_id, call, "[tool cancelled] Turn was stopped before this tool completed.")


def _tool_result(agent, run_id, call, result, images=(), *, status=None, execution=None, duration_ms=None):
    fields = {"status": status} if status else {}
    if execution is not None:
        fields["execution"] = execution
    if duration_ms is not None:
        fields["durationMs"] = duration_ms
    agent.log.append("tool.completed", runId=run_id, tool=call.name, callId=call.id,
                     round=transitions.execution(agent.state)["round"],
                     result=result, model_images=list(images), **fields)
    model_result = model_tool_text(result, execution)
    agent.apply(message_updates.receive_tool(agent.state, call.id, model_result, [image["id"] for image in images]))


def _require_running_step(agent, context):
    if _turn_stopped(agent, context):
        raise RunCancelled()


def _deliver_inputs(agent: AgentRuntime, context: ExecutionContext) -> bool:
    with agent.steering.lock:
        _require_running_step(agent, context)
        values = agent.steering.take(transitions.execution(agent.state)['id'])
        if values:
            agent.apply({"messages": [*agent.state["messages"], *values]})
            # A submit generated before the new requirements is only a candidate.
            agent.apply(transitions.update_execution(agent.state, report=None, report_path=None, completion_reminders=0))
        return bool(values)


def _compact(agent: AgentRuntime, client, provider, vision: bool, context: ExecutionContext) -> None:
    config = context_compaction.for_model(agent.context_config, agent.state["model"])
    context.cancellation.raise_if_cancelled()
    if not config.get("enabled", False):
        return
    method = agent.catalog.token_counter(agent.state["model"])

    def measure(value):
        messages, tools = agent.model_request_inputs(value)
        return count_request_tokens(client, messages, tools, context, method=method,
                            images=agent.images, read_images=vision)

    before = measure(agent.state["messages"])
    identifiers = {"runId": transitions.execution(agent.state)["id"], "compactionId": uuid.uuid4().hex}
    try:
        selected = context_compaction.plan(agent.state, before, config)
        if selected is not None:
            agent.log.append("context.compaction.started", **identifiers, beforeTokens=before, counter=method)
            model = agent.state["model"]
            summary = summarize_context(client, model["name"], provider, selected, config, context,
                                        protocol=agent.catalog.protocol(model))
            update = context_compaction.build_update(selected, summary)
            messages = update["messages"]
            context.cancellation.raise_if_cancelled()
            try:
                fresh_system = agent.refresh_system()
            except ValueError as exc:
                logger.warning("提示词更新未采用，仍使用当前会话的版本：%s", exc)
                fresh_system = messages[0]
            if fresh_system != messages[0]:
                revised = [fresh_system, *messages[1:]]
                after = measure(revised)
                if after < before:
                    update["messages"] = revised
                else:
                    after = measure(messages)
            else:
                after = measure(messages)
            context.cancellation.raise_if_cancelled()
            if after < before:
                # Persist the replacement before using it, even if still above the trigger.
                agent.log.append("context.compacted", **identifiers, messages=update["messages"],
                                 beforeTokens=before, afterTokens=after, counter=method)
                agent.apply(update)
                before = after
            else:
                agent.log.append("context.compaction.failed", **identifiers,
                                 reason="整理未缩小上下文，保留原上下文并继续请求模型。")
    except (RunCancelled, KeyboardInterrupt):
        agent.log.append("context.compaction.cancelled", **identifiers)
        raise
    except Exception as exc:
        agent.log.append("context.compaction.failed", **identifiers, reason=str(exc))
        raise

    agent.log.append("context.measured", usedTokens=before, limitTokens=config["trigger_tokens"],
                    estimated=method != "llama_cpp")
