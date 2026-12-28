"""Context boundaries, durable replay and the shared CLI/Web event contract."""
import copy
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent.cli.output import render_context_event
from agent.core.agent_factory import build_state
from agent.core.session_registry import SessionRegistry
from agent.model.protocol import ModelChunk, ToolCallDelta
from agent.model.tokens import count_request_tokens
from agent.model.context_summary import summarize_context
from agent.core.cancellation import CancellationToken, ExecutionContext
from agent.agentsessionstate import context_compaction
from agent.agentsessionstate.message_updates import time_notice
from agent.agentsessionstate.config import load
from agent.agentsessionstate.message_replay import restore_display_messages, restore_model_messages


def tool_pair(content="observation"):
    return [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "call", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
    ]}, {"role": "tool", "tool_call_id": "call", "content": content}]


class CompactionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.config = {"enabled": True, "trigger_tokens": 100}
        self.state = {"messages": [{"role": "system", "content": "system"},
            {"role": "user", "content": "old task"}, *tool_pair("old results"),
            {"role": "user", "content": "latest task", "images": ["image-id"]}, *tool_pair()]}

    def test_pure_update_preserves_latest_user_images_and_whole_tool_group(self):
        original = copy.deepcopy(self.state)
        selected = context_compaction.plan(self.state, 100, self.config)
        update = context_compaction.build_update(selected, "Known facts; unfinished work.")
        self.assertEqual(self.state, original)
        self.assertEqual(update["messages"][0], original["messages"][0])
        self.assertEqual(update["messages"][2:], original["messages"][-3:])
        self.assertEqual(selected["history"], original["messages"][1:4])

    def test_current_turn_time_survives_compaction_after_guidance(self):
        old_time = time_notice('2026-11-03T23:59:59+08:00')
        current_time = time_notice('2026-11-04T00:00:01+08:00')
        messages = [self.state['messages'][0], old_time,
                    {'role': 'user', 'content': 'old task'}, {'role': 'assistant', 'content': 'old reply'},
                    current_time, {'role': 'user', 'content': 'current task'}, *tool_pair('earlier result'),
                    {'role': 'user', 'content': 'additional guidance'}, *tool_pair('latest result')]
        selected = context_compaction.plan({'messages': messages}, 100, self.config)
        self.assertIn(current_time, selected['retained'])
        self.assertNotIn(current_time, selected['history'])
        self.assertIn(old_time, selected['history'])
        update = context_compaction.build_update(selected, 'history summary')
        self.assertEqual(update['messages'].count(current_time), 1)

    def test_can_compact_a_long_single_user_tool_loop(self):
        self.state["messages"].pop(4)
        selected = context_compaction.plan(self.state, 150, self.config)
        self.assertEqual(selected["retained"][0]["content"], "old task")
        self.assertEqual(selected["history"], tool_pair("old results"))

    def test_disabled_under_threshold_empty_summary_and_no_history(self):
        self.assertIsNone(context_compaction.plan(self.state, 99, self.config))
        self.assertIsNone(context_compaction.plan(self.state, 100, {"enabled": False}))
        with self.assertRaises(ValueError):
            context_compaction.build_update({}, " ")
        self.assertIsNone(context_compaction.plan({"messages": self.state["messages"][:2]}, 100, self.config))

    def test_estimate_includes_tools_and_does_not_count_image_base64(self):
        messages = [{"role": "user", "content": "hello"}]
        plain = count_request_tokens(None, messages, [], None)
        self.assertGreater(count_request_tokens(None, messages, [{"schema": "x" * 1000}], None), plain)
        self.assertGreater(count_request_tokens(None, [{**messages[0], "images": ["id"]}], [], None), plain + 4000)

    def test_checkpoint_replay_is_exact_and_full_history_is_unchanged(self):
        saved = context_compaction.build_update(context_compaction.plan(self.state, 100, self.config), "summary")["messages"]
        events = [{"type": "turn.started", "prompt": "original user"},
                  {"type": "context.compacted", "messages": saved}]
        self.assertEqual(restore_model_messages(events, saved[0]), saved)
        changed = {"role": "system", "content": "changed"}
        self.assertEqual(restore_model_messages(events, changed), [changed, *saved[1:]])
        self.assertEqual(restore_display_messages(events)[0]["content"], "original user")
        later = [{"type": "model.started"}, {"type": "message.delta", "text": "continued"},
                 {"type": "model.completed"}]
        self.assertEqual(restore_model_messages(events + later, {})[-1]["content"], "continued")
        newer = [{"role": "system", "content": "new"}, {"role": "user", "content": "new snapshot"}]
        self.assertEqual(restore_model_messages(events + later + [{"type": "context.compacted", "messages": newer}], newer[0]), newer)

    def test_cli_only_renders_context_status(self):
        output = io.StringIO()
        with redirect_stdout(output):
            for kind in ["context.compaction.started", "context.compacted", "message.delta"]:
                render_context_event({"type": kind})
        self.assertIn("正在自动压缩上下文", output.getvalue())
        self.assertIn("上下文已自动压缩", output.getvalue())
        self.assertNotIn("message.delta", output.getvalue())

    def test_summary_is_one_tool_free_request_and_rejects_truncation(self):
        config = load().context
        context = ExecutionContext(CancellationToken())
        selected = context_compaction.plan(self.state, 100, self.config)
        with patch("agent.model.context_summary.stream", return_value=iter([ModelChunk(content="summary", finish_reason="stop")])) as request:
            self.assertEqual(summarize_context(None, "model", None, selected, config, context), "summary")
            args, kwargs = request.call_args
            self.assertEqual(args[3], [])
            self.assertNotIn("max_tokens", kwargs)
            self.assertNotIn("max_completion_tokens", kwargs)
            self.assertIn("history_to_summarize", args[2][1]["content"])
        for reason in ["length", "content_filter", None]:
            with self.subTest(reason=reason), patch("agent.model.context_summary.stream", return_value=iter([ModelChunk(content="truncated", finish_reason=reason)])):
                with self.assertRaises(ValueError):
                    summarize_context(None, "model", None, selected, config, context)

    def test_long_summary_has_no_framework_length_cap(self):
        content = "必要的项目约束与未完成工作。" * 3000
        config = load().context
        self.assertNotIn("target_tokens", config)
        self.assertNotIn("summary_max_tokens", config)
        with patch("agent.model.context_summary.stream", return_value=iter([ModelChunk(content=content, finish_reason="stop")])):
            self.assertEqual(summarize_context(None, "model", None, context_compaction.plan(self.state, 100, self.config),
                                       config, ExecutionContext(CancellationToken())), content)

    def test_model_threshold_uses_specific_override_then_global_default(self):
        config = {"trigger_tokens": 128000, "model_trigger_tokens": {
            "local-qwen3-coder-30b": 56000,
        }}
        self.assertEqual(context_compaction.for_model(config, {
            "provider": "gpt", "name": "gpt-6.1-sol",
        })["trigger_tokens"], 128000)
        self.assertEqual(context_compaction.for_model(config, {
            "provider": "local-qwen3-coder-30b", "name": "qwen3-coder-30b",
        })["trigger_tokens"], 56000)

    def test_config_validates_thresholds_and_prompt_path(self):
        import yaml
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            main = Path(directory) / 'main_agent.md'
            child = Path(directory) / 'child_agent.md'
            main.write_text('main\n\n{{memory}}\n\n{{workspace}}', encoding='utf-8')
            child.write_text('child\n\n{{memory}}\n\n{{workspace}}', encoding='utf-8')
            for context in [
                {"enabled": "yes"}, {"trigger_tokens": 0},
                {"trigger_tokens": True},
                {"enabled": True, "prompt_file": "missing.md"},
                {"model_trigger_tokens": {"": 100}},
                {"model_trigger_tokens": {"gpt/model": True}},
            ]:
                path.write_text(yaml.safe_dump({"system_prompt_file": str(main), "child_system_prompt_file": str(child),
                    "providers_file": str(load().providers_file), "context": context}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, 'context\\.'):
                    load(path)


class CompactionRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.template = root / 'system.md'
        self.memory = root / 'memory.md'
        self.template.write_text('old rules\n\n{{memory}}\n\nWorkspace: {{workspace}}')
        self.memory.write_text('old memory')
        config = load()
        self.config = replace(config, approval_mode="full_access", storage_dir=root, mcp={},
            system_prompt_file=self.template, memory_prompt_file=self.memory,
            context={**config.context, "enabled": True, "trigger_tokens": 100})
        self.registry = SessionRegistry(self.config)
        self.binding = patch("agent.model.catalog.ModelCatalog.get_binding", return_value=(object(), object()))
        self.binding.start()
        self.runtime = self.registry.create()
        self.agent = self.runtime.agent
        self.agent.state["messages"].extend([
            {"role": "user", "content": "old"}, {"role": "assistant", "content": "old reply"}])

    def tearDown(self):
        self.runtime.stop()
        self.registry.wait()
        self.runtime.queue.put(None)
        self.runtime.worker.join(5)
        self.binding.stop()
        self.registry.store.database.close()
        self.temp.cleanup()

    def test_under_threshold_records_existing_count_without_extra_requests(self):
        for method in ["estimate", "llama_cpp", "other"]:
            with self.subTest(method=method), \
                 patch.object(self.agent.catalog, "token_counter", return_value=method), \
                 patch("agent.workflows.turn.nodes.count_request_tokens", return_value=42) as counter, \
                 patch("agent.workflows.turn.nodes.summarize_context") as summary, \
                 patch("agent.workflows.turn.nodes.stream", return_value=(chunk for chunk in [ModelChunk(content="ok")])):
                self.runtime.enqueue("new")
                self.registry.wait()
            counter.assert_called_once()
            self.assertEqual(counter.call_args.kwargs["method"], method)
            summary.assert_not_called()
            event = next(event for event in reversed(self.runtime.session.events.read())
                         if event["type"] == "context.measured")
            self.assertEqual({key: event[key] for key in ("usedTokens", "limitTokens", "estimated")},
                             {"usedTokens": 42, "limitTokens": 100, "estimated": method != "llama_cpp"})

    def test_prompt_files_are_reread_only_after_summary_and_adopted_with_the_checkpoint(self):
        initial = self.agent.state['messages'][0]
        self.template.write_text('new rules\n\n{{memory}}\n\nWorkspace: {{workspace}}')
        self.memory.write_text('new memory')
        with patch("agent.workflows.turn.nodes.count_request_tokens", return_value=42), \
             patch("agent.workflows.turn.nodes.summarize_context") as summarize, \
             patch("agent.workflows.turn.nodes.stream", return_value=iter([ModelChunk(content='ok')])) as stream:
            self.runtime.enqueue('normal turn')
            self.registry.wait()
        summarize.assert_not_called()
        self.assertEqual(stream.call_args.args[2][0], initial)

        def summary(*args, **kwargs):
            self.assertEqual(args[3]['system'], [initial])
            return 'short summary'

        with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[150, 50]) as counter, \
             patch("agent.workflows.turn.nodes.summarize_context", side_effect=summary), \
             patch("agent.workflows.turn.nodes.stream", return_value=iter([ModelChunk(content='ok')])) as stream:
            self.runtime.enqueue('compact turn')
            self.registry.wait()
        checkpoint = next(e for e in self.runtime.session.events.read() if e['type'] == 'context.compacted')
        updated = checkpoint['messages'][0]
        self.assertIn('new rules\n\n## 固定记忆\nnew memory', updated['content'])
        self.assertEqual(counter.call_args.args[1][0], updated)
        self.assertEqual(stream.call_args.args[2][0], updated)

    def test_prompt_update_is_not_read_on_summary_failure_or_installed_on_checkpoint_failure(self):
        initial = self.agent.state['messages'][0]
        self.memory.write_text('replacement memory')
        event_log = self.runtime.session.events
        append = event_log.append

        def fail_checkpoint(kind, **fields):
            if kind == 'context.compacted':
                self.assertIn('replacement memory', fields['messages'][0]['content'])
                raise OSError('synthetic checkpoint failure')
            return append(kind, **fields)

        for summary_failed in (True, False):
            with self.subTest(summary_failed=summary_failed), \
                 patch.object(self.agent, 'refresh_system', wraps=self.agent.refresh_system) as refresh, \
                 patch.object(event_log, 'append', side_effect=fail_checkpoint), \
                 patch('agent.workflows.turn.nodes.count_request_tokens', side_effect=[150, 50]), \
                 patch('agent.workflows.turn.nodes.summarize_context', return_value='summary',
                       side_effect=ValueError('bad summary') if summary_failed else None):
                self.runtime.enqueue('try to compact')
                self.registry.wait()
                self.assertEqual(refresh.call_count, int(not summary_failed))
                self.assertEqual(self.agent.state['messages'][0], initial)
        self.assertNotIn('context.compacted', [e['type'] for e in event_log.read()])

    def test_invalid_or_too_large_update_still_compacts_with_old_prompt(self):
        initial = self.agent.state['messages'][0]
        for memory, counts in (('x' * 1025, [150, 50]), ('valid new memory', [150, 170, 50])):
            self.memory.write_text(memory)
            with self.subTest(memory_len=len(memory)), \
                 patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=counts), \
                 patch("agent.workflows.turn.nodes.summarize_context", return_value='summary'), \
                 patch("agent.workflows.turn.nodes.stream", return_value=iter([ModelChunk(content='ok')])) as stream:
                self.runtime.enqueue('compact without updating')
                self.registry.wait()
                self.assertEqual(stream.call_args.args[2][0], initial)
        self.assertEqual([e['messages'][0] for e in self.runtime.session.events.read() if e['type'] == 'context.compacted'],
                         [initial, initial])

    def test_user_boundary_commits_before_request_and_factory_restores(self):
        def model(*args, **kwargs):
            records = self.runtime.session.events.read()
            checkpoint = next(e for e in records if e["type"] == "context.compacted")
            self.assertEqual(args[2], checkpoint["messages"])
            self.assertEqual(checkpoint["messages"][-1]["content"], "new")
            self.assertNotIn("old reply", [m["content"] for m in args[2]])
            yield ModelChunk(content="continued")

        with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[150, 50]) as counter, \
             patch("agent.workflows.turn.nodes.summarize_context", return_value="summary") as summary, \
             patch("agent.workflows.turn.nodes.stream", side_effect=model):
            self.runtime.enqueue("new")
            self.registry.wait()
        summary.assert_called_once()
        self.assertEqual(counter.call_count, 2)
        records = self.runtime.session.events.read()
        measured = [event for event in records if event["type"] == "context.measured"]
        self.assertEqual(len(measured), 1)
        self.assertEqual(measured[0]["usedTokens"], 50)
        self.assertEqual(measured[0]["limitTokens"], 100)
        checkpoint = next(event for event in records if event["type"] == "context.compacted")
        self.assertGreater(measured[0]["seq"], checkpoint["seq"])
        restored = build_state(self.config, {}, records, self.runtime.session.workspace)
        self.assertEqual(restored["messages"], self.agent.state["messages"])
        self.assertEqual(self.agent.state["execution"]["status"], "completed")
        self.assertIn("new", [m.get("content") for m in restore_display_messages(records)])

    def test_compaction_after_whole_tool_batch(self):
        def model(*args, **kwargs):
            if args[2][-1]["role"] == "user":
                yield ModelChunk(tool_deltas=tuple(ToolCallDelta(index=i, id=f"c{i}", name="read_file",
                    arguments=json.dumps({"path": "missing"})) for i in range(2)))
            else:
                yield ModelChunk(content="done")

        with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[50, 150, 50]), \
             patch("agent.workflows.turn.nodes.summarize_context", return_value="summary"), \
             patch("agent.workflows.turn.nodes.stream", side_effect=model):
            self.runtime.enqueue("new")
            self.registry.wait()
        records = self.runtime.session.events.read()
        checkpoint = next(e for e in records if e["type"] == "context.compacted")
        self.assertEqual([m["tool_call_id"] for m in checkpoint["messages"] if m["role"] == "tool"], ["c0", "c1"])
        completed = [e["seq"] for e in records if e["type"] == "tool.completed"]
        self.assertLess(max(completed), checkpoint["seq"])
        self.assertEqual(self.agent.state["execution"]["status"], "completed")

    def test_compaction_can_still_exceed_threshold_and_send_replacement(self):
        for count in (100, 110):
            with self.subTest(count=count):
                def model(_client, _model, messages, *_args, **_kwargs):
                    self.assertIn("summary", messages[1]["content"])
                    self.assertNotIn("old reply", [m["content"] for m in messages])
                    yield ModelChunk(content="continued")
                with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[150, count]), \
                     patch("agent.workflows.turn.nodes.summarize_context", return_value="summary") as summary, \
                     patch("agent.workflows.turn.nodes.stream", side_effect=model) as request:
                    self.runtime.enqueue("new")
                    self.registry.wait()
                summary.assert_called_once()
                request.assert_called_once()
                self.assertEqual(self.agent.state["execution"]["status"], "completed")
                records = self.runtime.session.events.read()
                saved = [e for e in records if e["type"] == "context.compacted"][-1]
                self.assertEqual(saved["afterTokens"], count)
                self.assertEqual(build_state(self.config, {}, records, self.runtime.session.workspace)["messages"], self.agent.state["messages"])

    def test_over_threshold_without_history_reaches_model_service(self):
        self.agent.state["messages"] = self.agent.state["messages"][:1]
        with patch("agent.workflows.turn.nodes.count_request_tokens", return_value=150), \
             patch("agent.workflows.turn.nodes.summarize_context") as summary, \
             patch("agent.workflows.turn.nodes.stream", side_effect=RuntimeError("upstream context limit")) as request:
            self.runtime.enqueue("large current input")
            self.registry.wait()
        summary.assert_not_called()
        request.assert_called_once()
        self.assertEqual(self.agent.state["execution"]["error"], "upstream context limit")

    def test_nonshrinking_summary_keeps_original_and_continues(self):
        def model(_client, _model, messages, *_args, **_kwargs):
            self.assertIn("old reply", [m["content"] for m in messages])
            yield ModelChunk(content="continued")
        with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[150, 170]), \
             patch("agent.workflows.turn.nodes.summarize_context", return_value="summary"), \
             patch("agent.workflows.turn.nodes.stream", side_effect=model):
            self.runtime.enqueue("new")
            self.registry.wait()
        records = self.runtime.session.events.read()
        self.assertNotIn("context.compacted", [e["type"] for e in records])
        self.assertEqual(next(e["usedTokens"] for e in records if e["type"] == "context.measured"), 150)
        self.assertEqual(self.agent.state["execution"]["status"], "completed")

    def test_failed_summary_or_persistence_never_replaces_messages(self):
        for failure in ["empty", "upstream", "disk"]:
            with self.subTest(failure=failure):
                before = copy.deepcopy(self.agent.state["messages"])
                append = self.runtime.session.events.append
                def save(kind, **kwargs):
                    if kind == "context.compacted" and failure == "disk":
                        raise OSError("disk full")
                    return append(kind, **kwargs)
                with patch("agent.workflows.turn.nodes.count_request_tokens", side_effect=[150, 50]), \
                     patch("agent.workflows.turn.nodes.summarize_context", return_value="" if failure == "empty" else "summary",
                           side_effect=RuntimeError("upstream summary error") if failure == "upstream" else None), \
                     patch.object(self.runtime.session.events, "append", side_effect=save):
                    self.runtime.enqueue(failure)
                    self.registry.wait()
                started = next(event for event in reversed(self.runtime.session.events.read())
                               if event['type'] == 'turn.started')
                self.assertEqual(self.agent.state["messages"],
                                 [*before, time_notice(started['currentTime']), {"role": "user", "content": failure}])
                self.assertEqual(self.agent.state["execution"]["status"], "failed")
                if failure == "upstream":
                    self.assertEqual(self.agent.state["execution"]["error"], "upstream summary error")
        kinds = [e["type"] for e in self.runtime.session.events.read()]
        self.assertNotIn("context.compacted", kinds)
        self.assertEqual(kinds.count("context.compaction.failed"), 3)
        self.assertNotIn("context.measured", kinds)

    def test_stop_during_summary_keeps_messages_and_publishes_cancelled(self):
        entered = threading.Event()
        def summary(*args, **kwargs):
            context = args[-1]
            stopped = threading.Event()
            remove = context.cancellation.add_callback(stopped.set)
            try:
                entered.set()
                self.assertTrue(stopped.wait(5))
                context.cancellation.raise_if_cancelled()
            finally:
                remove()
        with patch("agent.workflows.turn.nodes.count_request_tokens", return_value=150), \
             patch("agent.workflows.turn.nodes.summarize_context", side_effect=summary):
            self.runtime.enqueue("new")
            self.assertTrue(entered.wait(3))
            self.runtime.stop()
            self.registry.wait()
        self.assertEqual(self.agent.state["messages"][-1], {"role": "user", "content": "new"})
        kinds = [e["type"] for e in self.runtime.session.events.read()]
        self.assertIn("context.compaction.cancelled", kinds)
        self.assertNotIn("context.measured", kinds)
        self.assertNotIn("context.compacted", kinds)
        self.assertEqual(self.agent.state["execution"]["status"], "cancelled")

    def test_disabled_makes_no_count_or_summary_requests(self):
        self.agent.context_config = {"enabled": False}
        with patch("agent.workflows.turn.nodes.count_request_tokens") as counter, \
             patch("agent.workflows.turn.nodes.summarize_context") as summary, \
             patch("agent.workflows.turn.nodes.stream", return_value=(chunk for chunk in [ModelChunk(content="ok")])):
            self.runtime.enqueue("new")
            self.registry.wait()
        counter.assert_not_called()
        summary.assert_not_called()
        self.assertNotIn("context.measured", [event["type"] for event in self.runtime.session.events.read()])

    def test_cli_one_shot_consumes_the_same_runtime_events(self):
        from agent.cli.main import main
        channel = self.runtime.bus.subscribe()
        output = io.StringIO()
        with patch('sys.argv', ['chat-ai', 'new', '--session', self.runtime.session.id]), \
             patch('agent.cli.main.load', return_value=self.config), \
             patch('agent.cli.main.SessionRegistry', return_value=self.registry), \
             patch('agent.workflows.turn.nodes.count_request_tokens', side_effect=[150, 50]), \
             patch('agent.workflows.turn.nodes.summarize_context', return_value='summary'), \
             patch('agent.workflows.turn.nodes.stream', return_value=(chunk for chunk in [ModelChunk(content='ok')])), \
             redirect_stdout(output):
            main()
        self.assertIn('[正在自动压缩上下文…]', output.getvalue())
        self.assertIn('[上下文已自动压缩]', output.getvalue())
        kinds = []
        while not channel.empty():
            kinds.append(channel.get_nowait()['type'])
        self.assertIn('context.compaction.started', kinds)
        self.assertIn('context.compacted', kinds)
