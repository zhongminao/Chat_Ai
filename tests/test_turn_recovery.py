"""Exercise recovery through the turn graph, journal, and web API with offline models."""
import copy
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.agentsessionstate.config import load
from agent.agentsessionstate.message_replay import restore_model_messages
from agent.core.session_registry import SessionRegistry
from agent.model.openai_compatible import OpenAICompatibleAdapter
from agent.model.protocol import ModelChunk, ModelStreamInterrupted, ToolCallDelta
from agent.web import app as web
from agent.web.events import initialize
from agent.web.history import history_page


class WireFixture:
    def __init__(self, protocol, chunks):
        self.protocol = protocol
        self.attempts = iter(chunks)
        self.requests = []
        self.closed = 0

    def stream(self, options, context):
        self.requests.append(copy.deepcopy(options))
        try:
            yield from next(self.attempts)
        finally:
            self.closed += 1

    stream_responses = stream

    def text(self, text):
        if self.protocol == 'responses':
            return {'type': 'response.output_text.delta', 'delta': text}
        return self.chat(NS(content=text))

    def done(self):
        if self.protocol == 'responses':
            return {'type': 'response.completed', 'response': {'status': 'completed', 'output': []}}
        return self.chat(NS(), 'stop')

    def tool(self, args, *, finish=False, call_id='test-call'):
        if self.protocol == 'responses':
            if not finish:
                return {'type': 'response.function_call_arguments.delta', 'output_index': 0,
                        'item_id': 'fc_item', 'delta': args}
            return {'type': 'response.completed', 'response': {'status': 'completed', 'output': [
                {'type': 'function_call', 'id': 'fc_item', 'call_id': call_id,
                 'name': 'read_file', 'arguments': args, 'status': 'completed'}]}}
        return self.chat(NS(tool_calls=[NS(index=0, id=call_id, function=NS(name='read_file', arguments=args))]),
                         'tool_calls' if finish else None)

    @staticmethod
    def chat(delta, finish=None):
        return NS(choices=[NS(delta=delta, finish_reason=finish)])


class TurnRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.registry = SessionRegistry(replace(load(), storage_dir=Path(directory), mcp={},
                                                context={'enabled': False}, approval_mode='full_access'))
        self.runtime = self.registry.create()
        self.release = threading.Event()
        self.addCleanup(self.close)
        self.enterContext(patch.object(web, 'registry', self.registry))
        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)
        self.endpoint = f'/api/sessions/{self.runtime.session.id}/resume'

    def close(self):
        self.release.set()
        for runtime in self.registry.items.values():
            runtime.stop()
            runtime.queue.put(None)
            runtime.worker.join(5)
        self.registry.store.database.close()

    def install_wire(self, fixture):
        return (patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(fixture, OpenAICompatibleAdapter())),
                patch('agent.model.catalog.ModelCatalog.protocol', return_value=fixture.protocol))

    def events(self, kind=None):
        rows = self.runtime.session.events.read()
        return rows if kind is None else [e for e in rows if e['type'] == kind]

    def assert_replay(self):
        messages = self.runtime.state['messages']
        self.assertEqual(restore_model_messages(self.events(), messages[0]), messages)

    def test_both_protocols_continue_eof_same_round_with_partial_text_and_no_tool(self):
        for protocol in ('chat_completions', 'responses'):
            with self.subTest(protocol=protocol):
                fixture = WireFixture(protocol, [])
                fixture.attempts = iter(([fixture.text('unfinished text'), fixture.tool('{')],
                                         [fixture.text('continuation'), fixture.done()]))
                bind, protocol_patch = self.install_wire(fixture)
                after = len(self.events())
                with bind, protocol_patch:
                    self.runtime.enqueue('keep my original input')
                    self.registry.wait()
                rows = self.events()[after:]
                kinds = [e['type'] for e in rows]
                self.assertEqual(kinds.count('turn.started'), 1)
                self.assertEqual(kinds.count('model.recovering'), 1)
                index = kinds.index('model.recovering')
                self.assertEqual(kinds[index - 1:index + 2], ['model.interrupted', 'model.recovering', 'model.started'])
                self.assertEqual(rows[index - 1]['answer'], 'unfinished text')
                self.assertEqual(rows[index + 1]['round'], rows[index - 1]['round'])
                self.assertEqual({e['runId'] for e in rows if 'runId' in e}, {rows[0]['runId']})
                self.assertNotIn('tool.requested', kinds)
                self.assertEqual(rows[-1]['type'], 'turn.completed')
                self.assertEqual(fixture.closed, 2)
                self.assertIn('unfinished text', str(fixture.requests[1]))
                self.assert_replay()

    def test_manual_resume_is_idempotent_retains_tools_and_survives_reopen(self):
        fixture = WireFixture('responses', [])
        args = '{"path":"present.txt"}'
        self.runtime.session.workspace.joinpath('present.txt').write_text('real result from first tool')
        entered = threading.Event()

        def resumed():
            entered.set()
            if not self.release.wait(5):
                raise AssertionError('test failed to release resumed stream')
            yield fixture.text('finish with saved result')
            yield fixture.done()

        fixture.attempts = iter(([fixture.tool(args, finish=True)],
                                 [fixture.text('left off'), fixture.tool('{', call_id='discard')],
                                 [fixture.text('still disconnected')], resumed()))
        bind, protocol_patch = self.install_wire(fixture)
        with bind, protocol_patch:
            self.runtime.enqueue('original prompt')
            self.registry.wait()
            failed, = self.events('turn.failed')
            start, = self.events('turn.started')
            self.assertEqual(failed['runId'], start['runId'])
            self.assertTrue(failed['recoverable'])
            self.assertTrue(failed['dispatchedTools'])
            self.assertEqual(len(self.events('model.recovering')), 1)
            self.assertEqual(len(self.events('tool.requested')), 1)
            self.assertEqual(len(self.events('tool.started')), 1)
            self.assertEqual(len(self.events('tool.completed')), 1)
            self.assertNotIn('tools', fixture.requests[-1])
            self.assert_replay()

            # New runtime reloads from the actual JSONL; no in-memory checkpoint needed.
            self.runtime.queue.put(None)
            self.runtime.worker.join(5)
            del self.registry.items[self.runtime.session.id]
            self.runtime = self.registry.get(self.runtime.session.id)
            payload = {'run_id': start['runId'], 'failed_seq': failed['seq']}
            self.assertEqual(self.client.post(self.endpoint, json={'run_id': start['runId']}).status_code, 422)
            self.assertEqual(self.client.post(self.endpoint, json={**payload, 'failed_seq': failed['seq'] - 1}).status_code, 409)
            self.assertEqual(self.client.post(self.endpoint, json=payload).json(), {'accepted': True})
            self.assertTrue(entered.wait(5))
            self.assertEqual(self.client.post(self.endpoint, json=payload).json(), {'accepted': True})
            initial, _ = initialize(self.runtime, failed['seq'])
            self.assertTrue(initial['busy'])
            self.assertEqual(initial['runId'], start['runId'])
            self.assertEqual(self.registry.store.list_summaries()[0]['status'], 'running')
            with patch('agent.web.history.PAGE_EVENTS', 3):
                self.assertEqual(history_page(self.runtime.session.events)['min_seq'], start['seq'])
            self.release.set()
            self.registry.wait()
            self.assertEqual(self.client.post(self.endpoint, json=payload).json(), {'accepted': True})
        self.assertEqual(fixture.closed, 4)
        self.assertNotIn('tools', fixture.requests[-1])
        self.assertIn('real result from first tool', str(fixture.requests[-1]))
        self.assertIn('still disconnected', str(fixture.requests[-1]))
        self.assertEqual(len(self.events('turn.started')), 1)
        resumed_event, = self.events('turn.resumed')
        self.assertEqual((resumed_event['runId'], resumed_event['failedSeq']), (start['runId'], failed['seq']))
        self.assertEqual(len(self.events('tool.requested')), 1)
        self.assertEqual(self.events()[-1]['type'], 'turn.completed')
        self.assert_replay()

    def test_progress_is_throttled_and_long_effective_stream_is_not_cancelled(self):
        elapsed = [0]

        def slow(*_, context, **__):
            yield ModelChunk(content='  ')
            yield ModelChunk(reasoning='first reasoning')
            yield ModelChunk(reasoning='same clock')
            for i, text in enumerate((' ', '{', '"path":', '"missing"}')):
                elapsed[0] = i * 55 + 1
                context.cancellation.raise_if_cancelled()
                yield ModelChunk(tool_deltas=(ToolCallDelta(0, 'call', 'read_file', text),)) if i == 0 else (
                    ModelChunk(tool_deltas=(ToolCallDelta(0, arguments=text),)))
            yield ModelChunk(finish_reason='tool_calls')

        attempts = []

        def model(*args, **kwargs):
            attempts.append(True)
            if len(attempts) == 1:
                yield from slow(*args, **kwargs)
            else:
                yield ModelChunk(content='done', finish_reason='stop')

        with patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())), \
             patch('agent.workflows.turn.nodes.monotonic', side_effect=lambda: elapsed[0]), \
             patch('agent.workflows.turn.nodes.stream', side_effect=model):
            self.runtime.enqueue('slow but valid')
            self.registry.wait()
        first_round = [e for e in self.events('model.progress') if e['round'] == 0]
        self.assertEqual(len(first_round), 4)
        self.assertEqual(len(self.events('tool.completed')), 1)
        self.assertFalse(self.events('model.recovering'))
        self.assertEqual(self.events()[-1]['type'], 'turn.completed')
        self.assert_replay()

    def test_application_error_is_not_a_disconnect_and_stop_wins(self):
        fixture = WireFixture('responses', [[{'type': 'response.failed'}]])
        bind, protocol_patch = self.install_wire(fixture)
        with bind, protocol_patch:
            self.runtime.enqueue('do not retry explicit model failure')
            self.registry.wait()
        failed, = self.events('turn.failed')
        self.assertFalse(failed.get('recoverable'))
        self.assertFalse(self.events('model.recovering'))
        self.assertEqual(fixture.closed, 1)

        def stop_then_fail(*args, **kwargs):
            yield ModelChunk(content='until stopped')
            self.runtime.stop()
            raise ModelStreamInterrupted('not a reason to ignore Stop')

        with patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())), \
             patch('agent.workflows.turn.nodes.stream', side_effect=stop_then_fail):
            self.runtime.enqueue('stop wins')
            self.registry.wait()
        self.assertEqual(self.events()[-1]['type'], 'turn.cancelled')
        self.assertFalse(self.events('model.recovering'))
        self.assert_replay()
