import asyncio
import json
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx

from gateway import Gateway
from stream_observability import HEADER, logger


class StreamObservabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.sent = []
        self.inbound = asyncio.Queue()
        self.inbound.put_nowait({'type': 'http.request', 'body': b'private-prompt'})
        self.enterContext(patch.dict(os.environ, {'OBS_TEST_KEY': 'private-upstream-key'}))
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.response))
        self.addAsyncCleanup(client.aclose)
        self.gateway = Gateway({'gpt': {'base_url': 'https://provider.invalid/v1',
                                        'api_key_env': 'OBS_TEST_KEY'}}, client)
        self.ticks = 0
        self.enterContext(patch('stream_observability.monotonic_ns', side_effect=lambda: self.ticks * 1_000_000))

    async def response(self, request):
        self.requests.append(request)
        return httpx.Response(200, stream=self.stream)

    def call(self, path, send, headers=()):
        return self.gateway({'type': 'http', 'method': 'POST', 'path': '/gpt/v1/' + path,
                             'query_string': b'q=private-query', 'headers': headers},
                            self.inbound.get, send)

    async def test_nonempty_body_completion_and_real_backpressure(self):
        first_send = asyncio.Event()
        allow_send = asyncio.Event()
        case = self

        class Payload(httpx.AsyncByteStream):
            async def __aiter__(self):
                case.ticks = 10
                yield b'private-delta-1'
                case.ticks = 30
                yield b'private-delta-2'

        self.stream = Payload()

        async def send(message):
            self.sent.append(message)
            if message.get('body') == b'private-delta-1':
                first_send.set()
                await allow_send.wait()
                self.ticks = 25
            elif message.get('body'):
                self.ticks = 55

        identifier = uuid4().hex
        headers = [(HEADER.upper(), identifier.encode()), (b'authorization', b'private-client-key'),
                   (b'x-caller-header', b'private-header-value')]
        with self.assertLogs(logger, 'INFO') as logs:
            task = asyncio.create_task(self.call('responses', send, headers))
            try:
                await asyncio.wait_for(first_send.wait(), 1)
                self.assertEqual(self.ticks, 10)  # Cannot read chunk 2 while send 1 is blocked.
                self.assertEqual(len(self.sent), 2)
            finally:
                allow_send.set()
                await asyncio.wait_for(task, 1)
        self.assertEqual(len(logs.records), 1)
        record = logs.records[0].getMessage()
        self.assertEqual(json.loads(record.removeprefix('model_stream ')), {
            'request_id': identifier, 'protocol': 'responses', 'outcome': 'completed',
            'upstream_status': 200, 'downstream_status': 200, 'elapsed_ms': 55,
            'first_upstream_raw_body_ms': 10, 'first_downstream_body_complete_ms': 25,
            'max_upstream_raw_body_gap_ms': 20, 'max_downstream_body_gap_ms': 30,
            'upstream_raw_body_bytes': 30, 'upstream_raw_body_count': 2,
            'downstream_body_bytes': 30, 'downstream_body_count': 2,
        })
        self.assertNotIn('private-', record)
        self.assertNotIn('provider.invalid', record)
        self.assertNotIn(HEADER.decode(), self.requests[0].headers)
        self.assertNotIn('x-caller-header', self.requests[0].headers)
        self.assertEqual(self.requests[0].headers['authorization'], 'Bearer private-upstream-key')
        self.assertEqual(b''.join(item.get('body', b'') for item in self.sent), b'private-delta-1private-delta-2')

    async def test_invalid_duplicate_and_missing_ids_get_fresh_safe_values(self):
        valid = uuid4().hex.encode()
        for headers in ((), [(HEADER, b'private-invalid-header' * 1000)], [(HEADER, valid), (HEADER, valid)]):
            with self.subTest(headers_count=len(headers)):
                self.inbound.put_nowait({'type': 'http.request', 'body': b''})
                # A disabled route is a local HTTP error: no upstream body or request.
                self.gateway.providers['gpt']['enabled'] = False

                async def send(message):
                    self.sent.append(message)

                with self.assertLogs(logger, 'INFO') as logs:
                    await self.call('chat/completions', send, headers)
                self.assertEqual(len(logs.records), 1)
                summary = json.loads(logs.records[0].getMessage().removeprefix('model_stream '))
                self.assertEqual(summary['protocol'], 'chat_completions')
                self.assertNotEqual(summary['request_id'].encode(), valid)
                self.assertEqual(UUID(hex=summary['request_id']).version, 4)
                self.assertEqual(summary['outcome'], 'http_error')
                self.assertEqual(summary['downstream_status'], 503)
                self.assertIsNone(summary['first_upstream_raw_body_ms'])
                self.assertEqual(summary['upstream_raw_body_bytes'], 0)
                self.assertEqual(summary['downstream_body_count'], 1)
                self.assertNotIn('private-', logs.records[0].getMessage())
        self.assertEqual(self.requests, [])

    async def test_failed_send_is_not_counted_or_exposed_as_a_completed_body(self):
        class Payload(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'private-delta'

        self.stream = Payload()

        async def send(message):
            if message.get('body'):
                raise OSError('private-error')

        with self.assertLogs(logger, 'INFO') as logs:
            with self.assertRaisesRegex(OSError, '^Model stream downstream send failed$'):
                await self.call('chat/completions', send)
        self.assertEqual(len(logs.records), 1)
        summary = json.loads(logs.records[0].getMessage().removeprefix('model_stream '))
        self.assertEqual(summary['outcome'], 'downstream_error')
        self.assertEqual((summary['upstream_raw_body_count'], summary['downstream_body_count']), (1, 0))
        self.assertIsNone(summary['first_downstream_body_complete_ms'])
        self.assertNotIn('private-', logs.records[0].getMessage())

    async def test_disconnect_and_upstream_error_have_partial_counts(self):
        for failure in ('cancelled', 'upstream_error'):
            with self.subTest(failure=failure):
                first_send = asyncio.Event()

                class Payload(httpx.AsyncByteStream):
                    closed = False

                    async def __aiter__(self):
                        yield b'private-partial'
                        if failure == 'upstream_error':
                            raise httpx.RemoteProtocolError('private-query/private-delta')
                        await asyncio.Event().wait()

                    async def aclose(self):
                        self.closed = True

                self.stream = Payload()

                async def send(message):
                    if message.get('body'):
                        first_send.set()

                self.inbound.put_nowait({'type': 'http.request', 'body': b''})
                with self.assertLogs(logger, 'INFO') as logs:
                    task = asyncio.create_task(self.call('chat/completions', send))
                    await asyncio.wait_for(first_send.wait(), 1)
                    if failure == 'cancelled':
                        self.inbound.put_nowait({'type': 'http.disconnect'})
                        await asyncio.wait_for(task, 1)
                    else:
                        with self.assertRaisesRegex(httpx.RemoteProtocolError, '^Model stream connection failed$'):
                            await asyncio.wait_for(task, 1)
                self.assertTrue(self.stream.closed)
                self.assertEqual(len(logs.records), 1)
                summary = json.loads(logs.records[0].getMessage().removeprefix('model_stream '))
                self.assertEqual(summary['outcome'], failure)
                self.assertEqual(summary['upstream_raw_body_count'], 1)
                self.assertEqual(summary['downstream_body_count'], 1)
                self.assertEqual(summary['upstream_raw_body_bytes'], len(b'private-partial'))
                self.assertEqual(summary['downstream_body_bytes'], len(b'private-partial'))
                self.assertIsNone(summary['max_downstream_body_gap_ms'])
                self.assertNotIn('private-', logs.records[0].getMessage())
