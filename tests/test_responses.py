import copy
import unittest
from unittest.mock import patch

from agent.model.protocol import ModelChunk
from agent.model.providers.gpt import GPTChatAdapter
from agent.model.responses import build_request_options, stream
from agent.tools.schema import ToolCallAssembler


MODEL = "gpt-6.3-astra"
PROVIDER = GPTChatAdapter(MODEL, "medium")
FUNCTION = {"name": "inspect", "description": "Inspect data",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}
TOOLS = [{"type": "function", "function": FUNCTION}]


class Images:
    def __init__(self):
        self.calls = []

    def get(self, identifier):
        return identifier

    def describe(self, identifier):
        return f"Image {identifier}"

    def data_url(self, identifier):
        self.calls.append(identifier)
        return "data:image/png;base64," + identifier


class Files:
    def __init__(self):
        self.calls = []

    def video_data_urls(self, identifiers):
        self.calls.append(list(identifiers))
        return {identifier: "data:video/mp4;base64," + identifier.upper()
                for identifier in identifiers}


class Client:
    def __init__(self, events):
        self.events = events
        self.requests = []
        self.closed = 0

    def stream_responses(self, options, context):
        self.requests.append((options, context))
        try:
            yield from self.events
        finally:
            self.closed += 1


def event(kind, **fields):
    return {"type": f"response.{kind}", **fields}


def completed(*items, **fields):
    return event("completed", response={"status": "completed", "output": list(items), **fields})


def call(arguments, *, item_id="fc_item", call_id="call_tool", status="completed"):
    return {"type": "function_call", "id": item_id, "call_id": call_id,
            "name": "inspect", "arguments": arguments, "status": status}


def video_parts(request):
    return [(index, part["video_url"]) for index, item in enumerate(request["input"])
            if isinstance(item.get("content"), list)
            for part in item["content"] if part["type"] == "input_video"]


class RequestTests(unittest.TestCase):
    def test_history_conversion_keeps_text_tools_runtime_and_image_observation(self):
        images = Images()
        files = Files()
        messages = [
            {"role": "system", "content": "policy"},
            {"role": "user", "content": "Look at ./clip.mp4.", "videos": ["abc"], "images": ["photo"]},
            {"role": "assistant", "content": "Inspecting", "reasoning_content": "internal",
             "tool_calls": [
                 {"id": "call_one", "type": "function", "function": {"name": "inspect", "arguments": "{}"}},
                 {"id": "call_two", "type": "function", "function": {"name": "inspect", "arguments": '{"query":"q"}'}},
             ]},
            {"role": "tool", "name": "inspect", "tool_call_id": "call_one", "content": "first result",
             "model_images": ["photo", "toolphoto"]},
            {"role": "tool", "tool_call_id": "call_two", "content": "second result"},
            {"role": "system", "content": "actual notice"},
            {"role": "user", "content": "See ./second.mp4 too.", "videos": ["abc", "def"]},
        ]
        original = copy.deepcopy(messages)
        options = build_request_options(MODEL, messages, TOOLS, PROVIDER, images=images, files=files,
                                        read_videos=True)
        self.assertEqual(messages, original)
        self.assertEqual(set(options), {"model", "input", "stream", "store", "tools", "reasoning"})
        self.assertEqual(options["model"], MODEL)
        self.assertIs(options["stream"], True)
        self.assertIs(options["store"], False)
        self.assertEqual(options["reasoning"], {"effort": "medium"})
        self.assertEqual(options["tools"], [{"type": "function", **FUNCTION, "strict": False}])
        items = options["input"]
        self.assertEqual(items[0]["role"], "system")
        self.assertEqual(items[0]["content"], messages[0]["content"])
        self.assertEqual(items[1]["content"][0], {"type": "input_text", "text": "Look at ./clip.mp4."})
        self.assertEqual(items[1]["content"][2], {"type": "input_image", "detail": "auto",
                                                  "image_url": "data:image/png;base64,photo"})
        self.assertEqual(items[2], {"type": "message", "role": "assistant", "content": "Inspecting"})
        self.assertEqual(items[3:7], [
            {"type": "function_call", "call_id": "call_one", "name": "inspect", "arguments": "{}"},
            {"type": "function_call", "call_id": "call_two", "name": "inspect", "arguments": '{"query":"q"}'},
            {"type": "function_call_output", "call_id": "call_one", "output": "first result"},
            {"type": "function_call_output", "call_id": "call_two", "output": "second result"},
        ])
        self.assertEqual(items[7]["role"], "user")
        self.assertIn("call_one", items[7]["content"][0]["text"])
        self.assertEqual(items[7]["content"][1]["image_url"], "data:image/png;base64,toolphoto")
        self.assertEqual(items[8]["content"], "[Runtime notice]\nactual notice")
        self.assertEqual(items[9]["content"][0]["text"], "See ./second.mp4 too.")
        self.assertEqual(images.calls, ["photo", "toolphoto"])
        self.assertEqual(files.calls, [["abc", "def"]])
        self.assertEqual(video_parts(options), [(1, "data:video/mp4;base64,ABC"), (9, "data:video/mp4;base64,DEF")])
        self.assertFalse(any(set(row) & {"videos", "images", "model_images", "tool_calls", "tool_call_id",
                                         "reasoning_content", "__responses_video_row"} for row in items))

    def test_disabled_video_preserves_paths_without_loading_and_tool_observation_can_be_disabled(self):
        files = Files()
        messages = [
            {"role": "user", "content": "./a.mp4 ./b.mp4", "videos": ["abc", "def"]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_tool", "type": "function", "function": {"name": "inspect", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_tool", "content": "historical image", "model_images": ["old"]},
        ]
        options = build_request_options(MODEL, messages, [], GPTChatAdapter(MODEL), files=files, read_images=False)
        self.assertNotIn("tools", options)
        self.assertNotIn("reasoning", options)
        self.assertEqual(options["input"][0]["content"], "./a.mp4 ./b.mp4")
        self.assertEqual(len(options["input"]), 3)
        self.assertIn("历史读图回执", options["input"][-1]["output"])
        self.assertEqual(files.calls, [])
        self.assertEqual(video_parts(options), [])
        with self.assertRaisesRegex(ValueError, "视频存储未配置"):
            build_request_options(MODEL, messages, [], PROVIDER, read_images=False, read_videos=True)

    def test_followup_resends_retained_video_once_and_client_manages_history(self):
        files = Files()
        client = Client([event("output_text.delta", delta="test"), completed()])
        first = {"role": "user", "content": "Describe ./video.mp4", "videos": ["abc", "abc"]}
        context = object()
        list(stream(client, MODEL, [first], [], PROVIDER, context, files=files, read_videos=True))
        history = [first, {"role": "assistant", "content": "A video"},
                   {"role": "user", "content": "Describe again ./video.mp4", "videos": ["abc"]}]
        list(stream(client, MODEL, history, [], PROVIDER, context, files=files, read_videos=True))
        self.assertEqual(files.calls, [["abc"], ["abc"]])
        self.assertEqual(client.closed, 2)
        for options, actual_context in client.requests:
            self.assertIs(actual_context, context)
            self.assertIs(options["store"], False)
            self.assertNotIn("previous_response_id", options)
            self.assertEqual(video_parts(options), [(0, "data:video/mp4;base64,ABC")])
        self.assertEqual(client.requests[1][0]["input"][-1]["content"], "Describe again ./video.mp4")

    def test_video_batch_load_failure_prevents_any_request(self):
        files = Files()
        client = Client([completed()])
        messages = [{"role": "user", "content": "./z.mp4 ./a.mp4", "videos": ["z", "a", "z"]},
                    {"role": "user", "content": "./b.mp4", "videos": ["b"]}]
        with patch.object(files, "video_data_urls", side_effect=ValueError("aggregate cap")) as load:
            with self.assertRaisesRegex(ValueError, "aggregate cap"):
                list(stream(client, MODEL, messages, [], PROVIDER, files=files, read_videos=True))
        load.assert_called_once_with(["z", "a", "b"])
        self.assertEqual(client.requests, [])

    def test_tools_preserve_explicit_strictness(self):
        tools = [{"type": "function", "function": {**FUNCTION, "strict": True}}]
        self.assertIs(build_request_options(MODEL, [], tools, PROVIDER)["tools"][0]["strict"], True)


class StreamingTests(unittest.TestCase):
    def test_text_refusal_and_usage(self):
        items = [
            {"type": "message", "content": [
                {"type": "output_text", "text": "first"}, {"type": "output_text", "text": " fallback"}]},
            {"type": "message", "content": [{"type": "refusal", "refusal": " Can't."}]},
        ]
        client = Client([event("output_text.delta", output_index=0, content_index=0, delta="first"),
                         event("refusal.delta", output_index=1, content_index=0, delta=" Can't."),
                         event("reasoning_summary_text.delta", delta="summary"),
                         completed(*items, usage={"input_tokens": 31, "output_tokens": 9, "total_tokens": 40,
                                                  "input_tokens_details": {"cached_tokens": 7}})])
        chunks = list(stream(client, MODEL, [], [], PROVIDER))
        self.assertEqual(chunks, [ModelChunk(content="first"), ModelChunk(content=" Can't."),
                                  ModelChunk(reasoning="summary"), ModelChunk(content=" fallback"),
                                  ModelChunk(finish_reason="stop", usage={"prompt_tokens": 31,
                                      "completion_tokens": 9, "total_tokens": 40,
                                      "prompt_tokens_details": {"cached_tokens": 7}})])
        self.assertEqual(client.closed, 1)

    def test_function_arguments_deduplication_and_call_id_roundtrip(self):
        args = '{"query":"aabb"}'
        final = call(args)
        events = [
            event("output_item.added", output_index=1, item=call('{"query":"', status="in_progress")),
            event("function_call_arguments.delta", output_index=1, item_id="fc_item", delta='{"query":"'),
            event("function_call_arguments.delta", output_index=1, item_id="fc_item", delta="a"),
            event("function_call_arguments.delta", output_index=1, item_id="fc_item", delta="a"),
            event("function_call_arguments.delta", output_index=1, item_id="fc_item", delta='bb"}'),
            event("function_call_arguments.done", output_index=1, item_id="fc_item", name="inspect", arguments=args),
            event("output_item.done", output_index=1, item=final),
            event("output_text.delta", output_index=0, content_index=0, delta="working"),
            completed({"type": "message", "content": [{"type": "output_text", "text": "working"}]}, final,
                      call("{}", item_id="fc_other", call_id="call_other")),
        ]
        client = Client(events)
        with_iter = stream(client, MODEL, [], TOOLS, PROVIDER)
        self.assertEqual([next(with_iter) for _ in range(5)], [ModelChunk(parameter_progress=True)] * 5)
        self.assertEqual(next(with_iter), ModelChunk(content="working"))
        chunks = list(with_iter)
        self.assertEqual([chunk.finish_reason for chunk in chunks], ["tool_calls"])
        assembler = ToolCallAssembler()
        for delta in chunks[0].tool_deltas:
            assembler.add(delta.as_dict())
        first, second = assembler.finish()
        self.assertEqual((first.id, first.name, first.arguments), ("call_tool", "inspect", {"query": "aabb"}))
        self.assertEqual((second.id, second.name, second.arguments), ("call_other", "inspect", {}))

    def test_arguments_can_come_from_done_or_final_snapshot_without_deltas(self):
        for preceding in ([], [event("output_item.done", output_index=0, item=call("{}"))],
                          [event("function_call_arguments.done", output_index=0, item_id="fc_item", arguments="{}")]):
            with self.subTest(preceding=preceding):
                client = Client([*preceding, completed(call("{}"))])
                chunk, = stream(client, MODEL, [], TOOLS, PROVIDER)
                self.assertEqual(chunk.finish_reason, "tool_calls")
                self.assertEqual("".join(delta.arguments for delta in chunk.tool_deltas), "{}")

    def test_noncompleted_malformed_or_inconsistent_streams_never_release_calls(self):
        added = event("output_item.added", output_index=0, item=call("", status="in_progress"))
        done = event("output_item.done", output_index=0, item=call("{}"))
        bad_streams = {
            "eof": [added, done],
            "failed": [added, done, event("failed")],
            "incomplete": [added, done, event("incomplete")],
            "cancelled": [added, done, event("cancelled")],
            "provider_error": [added, done, {"type": "error"}],
            "invalid_terminal": [added, done, event("completed")],
            "invalid_status": [added, done, event("completed", response={"status": "failed", "output": [call("{}")]})],
            "incomplete_item": [added, completed(call("{}", status="incomplete"))],
            "omitted_call": [added, done, completed()],
            "truncated_arguments": [added, completed(call('{"q":'))],
            "wrong_json_type": [added, completed(call("[]"))],
            "non_json_number": [added, completed(call('{"q":NaN}'))],
            "snapshot_disagreement": [added, done, completed(call('{"q": 3}'))],
            "different_call_id": [added, completed(call("{}", call_id="changed"))],
            "one_bad_parallel_call": [completed(call("{}"), call("[", item_id="fc_later", call_id="call_later"))],
        }
        for name, events in bad_streams.items():
            with self.subTest(name=name):
                client = Client([event("output_text.delta", delta="partial"), *events])
                response = stream(client, MODEL, [], TOOLS, PROVIDER)
                self.assertEqual(next(response), ModelChunk(content="partial"))
                with self.assertRaises(RuntimeError):
                    next(response)
                self.assertEqual(client.closed, 1)

    def test_final_only_function_calls_still_apply_argument_guard(self):
        client = Client([completed(call("{" + " " * 2048 + "}"))])
        with self.assertRaisesRegex(RuntimeError, "consecutive whitespace"):
            list(stream(client, MODEL, [], TOOLS, PROVIDER))
        self.assertEqual(client.closed, 1)

    def test_early_close_closes_http_iterator(self):
        client = Client([event("output_text.delta", delta="first"), completed()])
        response = stream(client, MODEL, [], [], PROVIDER)
        self.assertEqual(next(response), ModelChunk(content="first"))
        response.close()
        self.assertEqual(client.closed, 1)


if __name__ == "__main__":
    unittest.main()
