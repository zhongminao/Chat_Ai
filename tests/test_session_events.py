"""SSE handshake, replay/live boundary, reconnection and sequence recovery."""
import asyncio
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.requests import Request as HttpRequest

from agent.core.session_registry import SessionRegistry
from agent.model.protocol import ModelChunk, ToolCallDelta
from agent.web import app as web
from agent.web.events import session_events
from agent.web.history import history_page
from agent.agentsessionstate.config import load


class Request:
    async def is_disconnected(self):
        return False


def decode(frame):
    return json.loads(next(line[6:] for line in frame.splitlines() if line.startswith('data: ')))


class SessionEventsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = replace(load(), storage_dir=Path(self.temp.name), mcp={})
        self.registry = SessionRegistry(self.config)
        self.runtime = self.registry.create()
        self.addCleanup(self.close)

    def close(self):
        for runtime in self.registry.items.values():
            runtime.busy = False
            runtime.queue.put(None)
            runtime.worker.join(3)
        self.registry.store.database.close()
        self.temp.cleanup()

    async def close_stream(self, stream):
        await stream.aclose()

    async def frame(self, stream):
        return await asyncio.wait_for(anext(stream), 3)

    async def replay(self, after=0, runtime=None):
        stream = session_events(runtime or self.runtime, Request(), after)
        self.addAsyncCleanup(self.close_stream, stream)
        frames = []
        while True:
            frame = await self.frame(stream)
            frames.append(frame)
            if decode(frame)['type'] == 'session.ready':
                return stream, frames

    async def test_empty_session_initializes_without_constructing_agent_or_persisting_control_frames(self):
        _, frames = await self.replay()
        initial, ready = map(decode, frames)
        self.assertEqual(initial['id'], self.runtime.session.id)
        self.assertEqual((initial['seq'], initial['after'], initial['busy'], initial['reset']), (0, 0, False, False))
        self.assertTrue(frames[0].startswith('id: 0\n'))
        self.assertFalse(frames[1].startswith('id:'))
        self.assertEqual(ready, {'type': 'session.ready', 'seq': 0})
        self.assertIsNone(initial['contextUsage'])
        self.assertIsNone(self.runtime._agent)
        self.assertIsNone(self.runtime._state)
        self.assertEqual(self.runtime.session.events.read(), [])

    async def test_collaboration_payloads_are_visible_in_replay_and_live_events(self):
        log = self.runtime.session.events
        sent = log.append('tool.requested', tool='notify_agent', callId='send',
                          arguments={'to': 'parent', 'content': 'outbound feedback'})
        stream, frames = await self.replay()
        self.assertEqual(decode(frames[1]), sent)
        received = log.append('tool.completed', tool='read_agent_message', callId='read', result='received feedback')
        correction = log.append('mailbox.correction', messageId='letter', senderId='parent', content='new direction')
        self.assertEqual(decode(await self.frame(stream)), received)
        self.assertEqual(decode(await self.frame(stream)), correction)

    async def test_initial_state_restores_model_and_child_read_only_metadata(self):
        child = self.registry.create(parent_session_id=self.runtime.session.id)
        selected = {'provider': 'test', 'name': 'changed', 'thinking': 'disabled'}
        child.session.events.append('model.changed', new=selected)
        _, frames = await self.replay(runtime=child)
        state = decode(frames[0])
        self.assertEqual(state['model'], selected)
        self.assertEqual(state['parent_session_id'], self.runtime.session.id)
        self.assertEqual([decode(frame)['type'] for frame in frames],
                         ['session.init', 'model.changed', 'session.ready'])

    async def test_context_usage_precedes_history_page_without_rescanning(self):
        log = self.runtime.session.events
        old = {'usedTokens': 12, 'limitTokens': 100, 'estimated': True}
        usage = {'usedTokens': 25, 'limitTokens': 100, 'estimated': False}
        log.append('context.measured', **old)
        measured = log.append('context.measured', **usage)
        for index in range(1005):
            log.append('turn.completed', answer=str(index))
        page = history_page(log)
        self.assertGreater(page['min_seq'], measured['seq'])
        with patch.object(log, '_validate', side_effect=AssertionError('SSE initialization rescanned the journal')):
            _, frames = await self.replay(after=page['snapshot_seq'])
        self.assertEqual(decode(frames[0])['contextUsage'], usage)
        self.assertEqual([decode(frame)['type'] for frame in frames], ['session.init', 'session.ready'])

    async def test_model_change_invalidates_measurement_until_a_new_check(self):
        log = self.runtime.session.events
        usage = {'usedTokens': 25, 'limitTokens': 100, 'estimated': True}
        log.append('context.measured', **usage)
        changed = log.append('model.changed', new=self.config.model)
        _, frames = await self.replay(after=changed['seq'])
        self.assertIsNone(decode(frames[0])['contextUsage'])
        measured = log.append('context.measured', **{**usage, 'usedTokens': 40})
        _, frames = await self.replay(after=measured['seq'])
        self.assertEqual(decode(frames[0])['contextUsage'], {**usage, 'usedTokens': 40})

    async def test_context_usage_is_restored_from_journal_after_restart(self):
        usage = {'usedTokens': 25, 'limitTokens': 100, 'estimated': False}
        measured = self.runtime.session.events.append('context.measured', **usage)
        restarted = SessionRegistry(self.config)
        runtime = restarted.get(self.runtime.session.id)
        try:
            stream, frames = await self.replay(after=measured['seq'], runtime=runtime)
            self.assertEqual(decode(frames[0])['contextUsage'], usage)
            await stream.aclose()
        finally:
            runtime.queue.put(None)
            runtime.worker.join(3)
            restarted.store.database.close()

    async def test_writes_during_initial_read_are_delivered_after_replay_without_duplicates(self):
        log = self.runtime.session.events
        log.append('turn.started', prompt='hello')
        original = log.view_snapshot
        def during_read():
            snapshot = original()
            log.append('message.delta', durable=False, text='new')
            return snapshot
        with patch.object(log, 'view_snapshot', side_effect=during_read):
            stream, frames = await self.replay()
        self.assertEqual([decode(frame)['type'] for frame in frames],
                         ['session.init', 'turn.started', 'session.ready'])
        self.assertEqual(decode(frames[0])['seq'], 1)
        self.assertEqual(decode(await self.frame(stream))['seq'], 2)

    async def test_reconnect_sends_only_missing_events_and_refreshes_runtime_state_after_restart(self):
        log = self.runtime.session.events
        log.append('turn.started', prompt='hello')
        log.append('message.delta', durable=False, text='partial')
        restarted = SessionRegistry(self.config)
        runtime = restarted.get(self.runtime.session.id)
        try:
            stream, frames = await self.replay(after=1, runtime=runtime)
            initial = decode(frames[0])
            self.assertFalse(initial['busy'])
            self.assertEqual((initial['after'], initial['seq']), (1, 2))
            self.assertTrue(frames[0].startswith('id: 1\n'))
            self.assertEqual([decode(frame)['seq'] for frame in frames[1:-1]], [2])
            await stream.aclose()
        finally:
            runtime.queue.put(None)
            runtime.worker.join(3)
            restarted.store.database.close()

    async def test_cursor_ahead_of_database_resets_to_full_replay(self):
        self.runtime.session.events.append('turn.started', prompt='restored backup')
        _, frames = await self.replay(after=99)
        initial = decode(frames[0])
        self.assertTrue(initial['reset'])
        self.assertEqual(initial['after'], 0)
        self.assertTrue(frames[0].startswith('id: 0\n'))
        self.assertEqual(decode(frames[1])['seq'], 1)

    async def test_live_gap_is_recovered_from_sqlite_before_advancing_cursor(self):
        log = self.runtime.session.events
        log.append('turn.started', prompt='hello')
        stream, _ = await self.replay()
        with patch.object(log, 'on_append', None):
            second = log.append('message.delta', durable=False, text='second')
            third = log.append('message.delta', durable=False, text='third')
        self.runtime.bus.publish(third)
        self.runtime.bus.publish(second)
        self.assertEqual(decode(await self.frame(stream))['seq'], 2)
        self.assertEqual(decode(await self.frame(stream))['seq'], 3)
        fourth = log.append('turn.completed', answer='secondthird')
        self.assertEqual(decode(await self.frame(stream)), fourth)

    async def test_executed_tools_are_persisted_and_replayable_after_disconnect(self):
        marker = 'graph tool visibility check'
        fixture = Path(self.temp.name) / 'tool-fixture.txt'
        fixture.write_text(marker, encoding='utf-8')
        call_count = 0

        def model_stream(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                yield ModelChunk(tool_deltas=(
                    ToolCallDelta(index=0, id='fast', name='read_file', arguments=json.dumps({'path': str(fixture)})),
                    ToolCallDelta(index=1, id='bash', name='bash', arguments=json.dumps({
                        'command': f"while [ ! -f resume-tool ]; do sleep .01; done; printf '%s' '{marker}'",
                        'yield_time_ms': 5000,
                    })),
                ))
            else:
                yield ModelChunk(tool_deltas=(ToolCallDelta(
                    id='report', name='submit', arguments=json.dumps({'content': 'Final report'}),
                ),))

        with patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())), \
             patch('agent.workflows.turn.nodes.stream', side_effect=model_stream):
            stream, _ = await self.replay()
            self.runtime.enqueue('Run the test fixtures')
            received = []
            while True:
                event = decode(await self.frame(stream))
                received.append(event)
                self.assertNotIn(event['type'], ('turn.completed', 'turn.failed', 'turn.cancelled'), event)
                if event['type'] == 'tool.process' and event['process']['reason'] == 'running':
                    await stream.aclose()
                    break
            self.assertTrue(self.runtime.busy)
            (self.runtime.session.workspace / 'resume-tool').touch()
            await asyncio.wait_for(asyncio.to_thread(self.registry.wait), 5)

        cursor = received[-1]['seq']
        _, frames = await self.replay(after=cursor)
        caught_up = received + [decode(frame) for frame in frames[1:-1]]
        self.assertEqual(caught_up, history_page(self.runtime.session.events)['events'])
        self.assertEqual(caught_up[-1]['type'], 'turn.completed')
        for call_id in ('fast', 'bash'):
            requested = [e for e in caught_up if e['type'] == 'tool.requested' and e['callId'] == call_id]
            completed = [e for e in caught_up if e['type'] == 'tool.completed' and e['callId'] == call_id]
            self.assertEqual(len(requested), 1)
            self.assertEqual(len(completed), 1)
            self.assertLess(requested[0]['seq'], completed[0]['seq'])
            self.assertEqual(requested[0]['runId'], completed[0]['runId'])
            self.assertIn(marker, completed[0]['result'])
        self.assertIn('report.submitted', [e['type'] for e in caught_up])

    async def test_terminal_event_does_not_reinitialize_as_running_before_worker_finalization(self):
        self.runtime.session.events.append('turn.started', prompt='done')
        self.runtime.session.events.append('turn.completed', answer='done')
        self.runtime.busy = True
        _, frames = await self.replay()
        self.assertFalse(decode(frames[0])['busy'])

    async def test_disconnect_releases_subscription(self):
        stream, _ = await self.replay()
        self.assertEqual(len(self.runtime.bus.subscribers), 1)
        await stream.aclose()
        self.assertEqual(self.runtime.bus.subscribers, [])

    async def test_shutdown_token_closes_live_stream_and_releases_subscription(self):
        stopping = threading.Event()
        stream = session_events(self.runtime, Request(), 0, stopping=stopping)
        self.addAsyncCleanup(self.close_stream, stream)
        self.assertEqual(decode(await self.frame(stream))['type'], 'session.init')
        self.assertEqual(decode(await self.frame(stream))['type'], 'session.ready')
        self.assertEqual(len(self.runtime.bus.subscribers), 1)
        waiting = asyncio.create_task(anext(stream))
        await asyncio.sleep(.02)
        stopping.set()
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(waiting, 1)
        self.assertEqual(self.runtime.bus.subscribers, [])

    async def test_last_event_id_header_resumes_without_skipping_unreceived_history(self):
        self.runtime.session.events.append('turn.started', prompt='hello')
        self.runtime.session.events.append('message.delta', durable=False, text='partial')
        request = HttpRequest({'type': 'http', 'headers': [(b'last-event-id', b'1')]})
        with patch.object(web, 'registry', self.registry):
            response = await web.events(self.runtime.session.id, request, after=0)
            stream = response.body_iterator
            try:
                initial = await self.frame(stream)
                self.assertTrue(initial.startswith('id: 1\n'))
                self.assertEqual(decode(initial)['after'], 1)
                self.assertEqual(decode(await self.frame(stream))['seq'], 2)
                self.assertEqual(decode(await self.frame(stream))['type'], 'session.ready')
            finally:
                await stream.aclose()

    def test_snapshot_route_removed_and_invalid_cursors_rejected(self):
        with patch.object(web, 'registry', self.registry), patch.object(web, 'session_store', self.registry.store), TestClient(web.app) as client:
            path = f'/api/sessions/{self.runtime.session.id}'
            self.assertEqual(client.get(path + '/conversation').status_code, 404)
            self.assertEqual(client.get(path + '/events?after=-1').status_code, 422)
            for value in ['invalid', '-1']:
                self.assertEqual(client.get(path + '/events', headers={'Last-Event-ID': value}).status_code, 400)
            self.assertEqual(client.get('/api/sessions/missing/events').status_code, 404)
