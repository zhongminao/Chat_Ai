import json
from dataclasses import dataclass
from typing import Any

from .processes import DEFAULT_YIELD_TIME, MAX_EMPTY_YIELD_TIME, MAX_YIELD_TIME
from .terminal import DEFAULT_COLS, DEFAULT_ROWS, MAX_DIMENSION


def _terminal_dimensions(action):
    return {key: {"type": "integer", "minimum": 1, "maximum": MAX_DIMENSION,
                  "description": f"{action} TTY size in {key}."}
            for key in ("rows", "cols")}


ASK_USER_SCHEMA = {"type": "function", "function": {
    "name": "ask_user",
    "description": "Ask the user a question and wait for their answer. Provide 2–5 options with complete titles and descriptions, or omit options for an open-ended question (an empty array also means open-ended). Users may also give a custom answer. Do not generate option IDs. This is not approval for dangerous operations; their normal approval policy still applies.",
    "parameters": {"type": "object", "properties": {
        "question": {"type": "string", "minLength": 1, "maxLength": 2000, "pattern": "\\S"},
        "options": {"type": "array", "maxItems": 5,
                    "anyOf": [{"maxItems": 0}, {"minItems": 2}],
                    "items": {"type": "object", "properties": {
                        "title": {"type": "string", "minLength": 1, "maxLength": 200, "pattern": "\\S"},
                        "description": {"type": "string", "minLength": 1, "maxLength": 1000, "pattern": "\\S"}},
                        "required": ["title", "description"], "additionalProperties": False}}},
        "required": ["question"], "additionalProperties": False}}}


DELEGATE_SCHEMA = {"type": "function", "function": {
    "name": "delegate",
    "description": "Start an independent child task and return its session_id immediately. The child has its own history, configured system prompt and shared workspace, but cannot delegate. It keeps running after your reply ends. Results require watch and reading result_path.",
    "parameters": {"type": "object", "properties": {
        "user_prompt": {"type": "string", "description": "Complete task, scope, permissions, context, paths, acceptance criteria and deliverables."}},
        "required": ["user_prompt"], "additionalProperties": False}}}


NOTIFY_SCHEMA = {"type": "function", "function": {
    "name": "notify_agent",
    "description": "Send private task-tree mail. Ordinary mail notifies by ID. Set interrupt to redirect one active direct child without CC.",
    "parameters": {"type": "object", "properties": {
        "to": {"type": "string", "description": "Recipient session_id; child agents may use parent"},
        "content": {"type": "string", "description": "Message body"},
        "cc": {"type": "array", "items": {"type": "string"}, "description": "Optional sibling session_ids for child feedback"},
        "kind": {"type": "string", "enum": ["notification", "feedback"]},
        "interrupt": {"type": "boolean", "default": False, "description": "Request a safe interruption and deliver the body at the next model boundary."},
        "step_id": {"type": "string", "description": "With interrupt: only cancel this inspected step; if stale, deliver without cancelling the new step."}},
        "required": ["to", "content"], "additionalProperties": False}}}

INSPECT_AGENT_SCHEMA = {"type": "function", "function": {
    "name": "inspect_agent",
    "description": "Inspect your child: task input, latest correction, current step and pending tool calls.",
    "parameters": {"type": "object", "properties": {"session_id": {"type": "string"}},
                   "required": ["session_id"], "additionalProperties": False}}}


INBOX_SCHEMA = {"type": "function", "function": {
    "name": "agent_inbox",
    "description": "List mail metadata without marking it read. Use read_agent_message for bodies; do not poll.",
    "parameters": {"type": "object", "properties": {
        "unread_only": {"type": "boolean", "default": False}}, "additionalProperties": False}}}

READ_MAIL_SCHEMA = {"type": "function", "function": {
    "name": "read_agent_message",
    "description": "Read and acknowledge one received task-tree message by message_id.",
    "parameters": {"type": "object", "properties": {
        "message_id": {"type": "string"}}, "required": ["message_id"], "additionalProperties": False}}}


ENABLE_MCP_SCHEMA = {"type": "function", "function": {
    "name": "enable_mcp",
    "description": "Connect a user-requested HTTP(S) MCP endpoint, discover its tools, and enable them for the next model request in this conversation. Call when the user explicitly requests this URL, or when a locally installed Skill invoked for the user task returns its own loopback MCP URL after starting its service. Discovering a Skill alone does not authorize arbitrary remote endpoints. Configured MCP servers already load automatically; no config entry is needed here.",
    "parameters": {"type": "object", "properties": {
        "url": {"type": "string", "description": "Full HTTP(S) MCP endpoint supplied by the user or returned by the authorized local Skill startup script."}},
        "required": ["url"], "additionalProperties": False}}}


WATCH_SCHEMA = {"type": "function", "function": {
    "name": "watch",
    "description": "Check tasks and new mail. Reuse the latest cursor to wait. Detailed adds only live read receipts for mail you sent.",
    "parameters": {"type": "object", "properties": {
        "cursor": {"type": ["integer", "null"], "minimum": 0, "description": "Omit for an immediate snapshot."},
        "timeout": {"type": "number", "minimum": 0, "maximum": 86400, "default": 0, "description": "Seconds to wait when a cursor is supplied."},
        "detail_level": {"type": "string", "enum": ["default", "detailed"], "default": "default"}},
        "additionalProperties": False}}}


SUBMIT_SCHEMA = {"type": "function", "function": {
    "name": "submit",
    "description": "Submit the complete Markdown final report and end execution. Call alone. If rejected for pending input, process it and retry. Children must submit successfully to finish; main agents follow their system prompt.",
    "parameters": {"type": "object", "properties": {
        "content": {"type": "string", "description": "Self-contained final report; preserve exact image URLs and local paths."}},
        "required": ["content"], "additionalProperties": False}}}


SKILL_SEARCH_SCHEMA = {"type": "function", "function": {
    "name": "search_skills",
    "description": ("搜索本地 Skill Markdown，适合需要查找说明、流程或脚本时。"
                    "用任务原话或关键词查询。结果给出相关原文和入口路径。"
                    "选用 Skill 后读取完整入口及所需参考文档。"),
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 2000, "description": "要查找的任务或能力。"},
        "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5}
    }, "required": ["query"], "additionalProperties": False}}}


TOOL_SCHEMAS = [SKILL_SEARCH_SCHEMA,
    {"type": "function", "function": {
        "name": "read_image",
        "description": "Read an existing local PNG/JPEG/WebP image with model vision and save it in the session. Returns session_path and a Markdown image reference. To show the image to the user, copy the returned Markdown into your reply or report; omit it when only inspecting. Do not use local file paths as image links or invent URLs. Input must be a local filesystem path, not Markdown or an /api image URL.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Exact local filesystem path to the image. Image labels, IDs, Markdown references, and API URLs are not paths."}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a UTF-8 file by line (1-based offset). Shows total lines, shown range and next offset. Lines longer than the configured maximum are abbreviated. Absolute paths are allowed.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "default": 50}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Write UTF-8 text to a file.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "Replace one exact text fragment in a file.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "old": {"type": "string"},
            "new": {"type": "string"}},
            "required": ["path", "old", "new"]}}},
    {"type": "function", "function": {
        "name": "bash",
        "description": (
            "Run Bash without loading profile/bashrc. For non-interactive commands whose exit result you need, "
            "set wait_for_exit=true to wait within this call instead of polling with write_stdin. "
            "Otherwise, if it is still running after yield_time, use the returned session_id with write_stdin, "
            "including in a later turn of this conversation. "
            "Use tty=true only for commands that need a terminal; otherwise use pipes. "
            "Use the shell's timeout command only if the task needs a time limit. "
            "For a required pipeline, propagate errors: "
            "`set -o pipefail; ./query.sh | tee result.txt || exit $?`. For optional probes, report each result "
            "without failing on absence: `for cmd in pdftotext mysql; do if command -v \"$cmd\" >/dev/null; "
            "then echo \"$cmd: found\"; else echo \"$cmd: missing\"; fi; done`."
        ),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "wait_for_exit": {"type": "boolean", "default": False,
                              "description": "Wait until the command exits, ignoring yield_time as a wait budget. "
                                             "Do not use for commands that need input or should stay running."},
            "yield_time": {"type": "number", "minimum": 0.001, "maximum": MAX_YIELD_TIME, "default": DEFAULT_YIELD_TIME,
                              "description": "Maximum wait for this call, in seconds; does not limit process runtime."},
            "workdir": {"type": "string", "description": "Existing directory inside this workspace."},
            "tty": {"type": "boolean", "default": False, "description":
                    f"Allocate a Linux PTY (default size {DEFAULT_ROWS} rows by {DEFAULT_COLS} columns)."},
            **_terminal_dimensions("Initial")},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "write_stdin",
        "description": "Continue a Bash session in this conversation. Use empty chars to wait for new output or the exit code; "
                       "send text with a newline for line-oriented commands. Use a meaningful wait, not rapid polling. "
                       "In TTY mode send control characters for keys (e.g. Ctrl+C as \\u0003, Ctrl+D as \\u0004); "
                       "rows and cols resize the TTY without sending input. Terminal output may contain escape sequences.",
        "parameters": {"type": "object", "properties": {
            "session_id": {"type": "string"}, "chars": {"type": "string"},
            "yield_time": {"type": "number", "minimum": 0.1, "maximum": MAX_EMPTY_YIELD_TIME, "default": DEFAULT_YIELD_TIME,
                           "description": f"Wait in seconds, capped at {MAX_YIELD_TIME} with input or "
                                          f"{MAX_EMPTY_YIELD_TIME} with empty chars; does not limit process runtime."},
            **_terminal_dimensions("Updated")},
            "required": ["session_id", "chars"]}}},
]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


class ToolCallAssembler:
    def __init__(self):
        self.calls: dict[int, dict[str, str]] = {}

    def add(self, delta: dict[str, Any]) -> None:
        index = int(delta.get("index", 0))
        call = self.calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
        call_id = str(delta.get("id") or "")
        # Some providers repeat the complete ID instead of sending only fragments.
        if call_id != call["id"]:
            call["id"] += call_id
        function = delta.get("function") or {}
        call["name"] += str(function.get("name") or "")
        call["arguments"] += str(function.get("arguments") or "")

    def finish(self, *, strict: bool = False) -> list[ToolCall]:
        def reject_constant(value: str) -> None:
            raise ValueError("Non-JSON numeric constant")

        result = []
        for index in sorted(self.calls):
            raw = self.calls[index]
            if strict:
                try:
                    arguments = json.loads(raw["arguments"], parse_constant=reject_constant)
                except (ValueError, RecursionError):
                    raise RuntimeError("Model returned invalid tool-call arguments; no tools in this batch were executed.") from None
                if not isinstance(arguments, dict) or not raw["name"].strip():
                    raise RuntimeError("Model returned a malformed tool call; no tools in this batch were executed.")
            else:
                # Preserve historical replay of tool calls accepted before strict validation.
                arguments = json.loads(raw["arguments"] or "{}")
            result.append(ToolCall(raw["id"] or f"call_{index}", raw["name"], arguments))
        return result
