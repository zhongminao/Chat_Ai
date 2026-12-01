"""Multiplex SSE wire framing, independent replay and connection cleanup."""
import asyncio
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from agent.agentsessionstate.config import load
from agent.core.session_registry import SessionRegistry
from agent.web import app as web
from agent.web import events as streaming


class SessionStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.registry = SessionRegistry(replace(load(), workspace=root, storage_dir=root, mcp={}))
        self.runtimes = []
        self.addCleanup(self.close_registry)
        self.stopping = threading.Event()
        self.enterContext(patch.object(web, 'registry', self.registry))
        self.enterContext(patch.object(web.app.state, 'stopping', self.stopping, create=True))

    def close_registry(self):
        for runtime in self.runtimes:
            if not runtime.closed:
                runtime.queue.put(None)
            runtime.worker.join(3)
        self.registry.store.database.close()
        self.temp.cleanup()

    def create(self):
        runtime = self.registry.create()
        self.runtimes.append(runtime)
        return runtime

    async def open_stream(self, cursors, *, send=None):
        incoming = asyncio.Queue()
        incoming.put_nowait({'type': 'http.request', 'body': b''})
        outgoing = asyncio.Queue()

        async def send_message(message):
            await outgoing.put(message)
            if send is not None:
                await send(message)

        scope = {'type': 'http', 'http_version': '1.1', 'method': 'GET', 'path': '/api/session-stream',
                 'query_string': urlencode([('cursor', f'{key}:{seq}') for key, seq in cursors.items()]).encode(),
                 'headers': [(b'last-event-id', b'999')], 'asgi': {'spec_version': '2.3'}}
        task = asyncio.create_task(web.app(scope, incoming.get, send_message))

        async def finish():
            if not task.done():
                incoming.put_nowait({'type': 'http.disconnect'})
                await asyncio.wait_for(task, 3)

        self.addAsyncCleanup(finish)
        start = await asyncio.wait_for(outgoing.get(), 3)
        self.assertEqual(start['status'], 200)
        headers = dict(start['headers'])
        self.assertTrue(headers[b'content-type'].startswith(b'text/event-stream'))
        self.assertEqual(headers[b'cache-control'], b'no-cache')
        self.assertEqual(headers[b'x-accel-buffering'], b'no')
        return incoming, outgoing, task

    async def frame(self, outgoing):
        message = await asyncio.wait_for(outgoing.get(), 3)
        self.assertEqual(message['type'], 'http.response.body')
        self.assertTrue(message['more_body'])
        return message['body'].decode()

    async def packet(self, outgoing):
        frame = await self.frame(outgoing)
        self.assertTrue(frame.startswith('data: '), frame)  # No SSE-wide id.
        self.assertTrue(frame.endswith('\n\n'))
        return json.loads(frame[6:])

    async def test_independent_cursors_replay_and_live_on_one_connection(self):
        # More targets than the HTTP/1 per-browser SSE connection limit.
        runtimes = [self.create() for _ in range(8)]
        a, b = runtimes[:2]
        log_a, log_b = a.session.events, b.session.events
        a1 = log_a.append('message.delta', text='a1')
        a2 = log_a.append('message.delta', text='a2')
        a3 = log_a.append('reasoning.delta', text='not display history')
        b1 = log_b.append('message.delta', text='b1')
        b2 = log_b.append('message.delta', text='b2')
        id_a, id_b = a.session.id, b.session.id
        cursors = {runtime.session.id: 0 for runtime in runtimes}
        cursors.update({id_a: a1['seq'], id_b: 100})  # Only b must reset.
        incoming, outgoing, task = await self.open_stream(cursors)
        events = {key: [] for key in cursors}
        ready = set()
        while ready != cursors.keys():
            packet = await self.packet(outgoing)
            self.assertEqual(set(packet), {'id', 'event'})
            session_id, item = packet['id'], packet['event']
            events[session_id].append(item)
            if item['type'] == 'session.ready':
                ready.add(session_id)

        def assert_replay(session_id, after, reset, records):
            state, *replay, end = events[session_id]
            self.assertEqual((state['type'], state['id'], state['after'], state['reset']),
                             ('session.init', session_id, after, reset))
            self.assertEqual(replay, records)
            self.assertEqual(end, {'type': 'session.ready', 'seq': state['seq']})

        assert_replay(id_a, 1, False, [a2, {key: value for key, value in a3.items() if key != 'text'}])
        assert_replay(id_b, 0, True, [b1, b2])
        for runtime in runtimes[2:]:
            assert_replay(runtime.session.id, 0, False, [])

        a4 = log_a.append('message.delta', text='a4')
        b3 = log_b.append('message.delta', text='b3')
        a5 = log_a.append('message.delta', text='a5')
        live = {id_a: [], id_b: []}
        for _ in range(3):
            packet = await self.packet(outgoing)
            live[packet['id']].append(packet['event'])
        self.assertEqual(live, {id_a: [a4, a5], id_b: [b3]})

        await incoming.put({'type': 'http.disconnect'})
        await asyncio.wait_for(task, 3)
        self.assertTrue(all(not runtime.bus.subscribers for runtime in runtimes))

    async def test_missing_failed_and_deleted_sessions_do_not_stop_healthy_stream(self):
        a, b, broken = [self.create() for _ in range(3)]
        id_a, id_b, broken_id = [rt.session.id for rt in (a, b, broken)]
        initialize = streaming.initialize
        private = '/private/path/events.jsonl'

        def initialize_with_failure(runtime, after):
            if runtime is broken:
                raise RuntimeError(private)
            return initialize(runtime, after)

        with patch.object(streaming, 'initialize', initialize_with_failure), self.assertLogs(streaming.logger):
            _, outgoing, task = await self.open_stream(dict.fromkeys([id_a, id_b, broken_id, 'missing'], 0))
            ready = set()
            errors = {}
            while ready != {id_a, id_b} or len(errors) != 2:
                packet = await self.packet(outgoing)
                if 'error' in packet:
                    errors[packet['id']] = packet['error']
                elif packet['event']['type'] == 'session.ready':
                    ready.add(packet['id'])
        self.assertEqual(errors, {'missing': 'Session not found', broken_id: 'Session event stream failed'})
        self.assertEqual(broken.bus.subscribers, [])

        await asyncio.to_thread(self.registry.delete, id_a)
        self.assertEqual(await self.packet(outgoing), {'id': id_a, 'error': 'Session not found'})
        self.assertEqual(a.bus.subscribers, [])
        event = b.session.events.append('message.delta', text='still live')
        self.assertEqual(await self.packet(outgoing), {'id': id_b, 'event': event})
        self.assertFalse(task.done())

    async def test_heartbeat_and_shutdown(self):
        a, b = [self.create() for _ in range(2)]
        _, outgoing, task = await self.open_stream({a.session.id: 0, b.session.id: 0})
        for _ in range(4):
            await self.packet(outgoing)
        with patch.object(streaming, 'HEARTBEAT_SECONDS', .01):
            self.assertEqual(await self.frame(outgoing), ': heartbeat\n\n')
        self.stopping.set()
        await asyncio.wait_for(task, 3)
        self.assertEqual(a.bus.subscribers, [])
        self.assertEqual(b.bus.subscribers, [])

    async def test_slow_initialization_does_not_delay_another_session_or_disconnect(self):
        slow, healthy = [self.create() for _ in range(2)]
        unblock, finished = threading.Event(), threading.Event()
        initialize = streaming.initialize

        def initialize_delayed(runtime, after):
            if runtime is not slow:
                return initialize(runtime, after)
            try:
                unblock.wait(3)
                return initialize(runtime, after)
            finally:
                finished.set()

        with patch.object(streaming, 'initialize', initialize_delayed):
            try:
                incoming, outgoing, task = await self.open_stream({slow.session.id: 0, healthy.session.id: 0})
                for kind in ('session.init', 'session.ready'):
                    packet = await self.packet(outgoing)
                    self.assertEqual((packet['id'], packet['event']['type']), (healthy.session.id, kind))
                self.assertEqual(len(slow.bus.subscribers), 1)
                await incoming.put({'type': 'http.disconnect'})
                await asyncio.wait_for(task, 1)
                self.assertEqual(slow.bus.subscribers, [])
                self.assertEqual(healthy.bus.subscribers, [])
            finally:
                unblock.set()
                await asyncio.to_thread(finished.wait, 1)

    async def test_disconnect_during_send_releases_subscription(self):
        a = self.create()

        async def block_send(message):
            if message['type'] == 'http.response.body':
                await asyncio.Event().wait()

        incoming, outgoing, task = await self.open_stream({a.session.id: 0}, send=block_send)
        self.assertEqual((await self.packet(outgoing))['event']['type'], 'session.init')
        self.assertEqual(len(a.bus.subscribers), 1)
        await incoming.put({'type': 'http.disconnect'})
        await asyncio.wait_for(task, 3)
        self.assertEqual(a.bus.subscribers, [])

    def test_invalid_cursors_and_all_missing_eof(self):
        with patch.object(web, 'refresh_catalog'), TestClient(web.app) as client:
            # This endpoint requires at least one cursor and rejects malformed
            # entries before opening a streaming response.
            self.assertEqual(client.get('/api/session-stream').status_code, 422)
            for params in [[('cursor', item)] for item in ('', 'missing', ':0', 'x:-1', 'x:1.5', 'x:y:1')]:
                with self.subTest(params=params):
                    self.assertEqual(client.get('/api/session-stream', params=params).status_code, 400)
            self.assertEqual(client.get('/api/session-stream', params=[('cursor', 'a:0'), ('cursor', 'a:1')]).status_code, 400)
            response = client.get('/api/session-stream', params=[('cursor', 'a:0'), ('cursor', 'b:1')])
            self.assertEqual(response.status_code, 200)
            self.assertCountEqual([json.loads(frame[6:]) for frame in response.text.strip().split('\n\n')],
                                  [{'id': 'a', 'error': 'Session not found'}, {'id': 'b', 'error': 'Session not found'}])
