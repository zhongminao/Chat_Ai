"""Exercise the real Web route table with two fake proxy-authenticated accounts."""
import asyncio
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from uuid import uuid4
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.agentsessionstate.config import load
from agent.core.session_registry import SessionRegistry
from agent.enterprise.settings import EnterpriseSettings, SandboxSettings
from agent.storage.session import SessionStore
from agent.model.protocol import ModelChunk, ToolCallDelta


SETTINGS = EnterpriseSettings('https://id.example/realm', 'https://chat.example', 'alice-sub', 'test-only-' * 4)


def headers(subject):
    return {'x-chat-ai-proxy-secret': SETTINGS.proxy_secret, 'x-chat-ai-oidc-subject': subject,
            'origin': SETTINGS.origin}


class EnterpriseAccessTests(TestCase):
    settings = SETTINGS

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        config = replace(load(), storage_dir=self.root, enterprise=self.settings, mcp={})
        self.registry = SessionRegistry(config)
        self.addCleanup(self.close_registry)
        spec = importlib.util.spec_from_file_location('agent.web._enterprise_test_app',
                                                       Path(__file__).resolve().parents[1] / 'agent/web/app.py')
        module = importlib.util.module_from_spec(spec)
        with patch('agent.core.session_registry.SessionRegistry', return_value=self.registry):
            spec.loader.exec_module(module)
        self.app = module.app
        with patch.object(module, 'refresh_catalog') as discovery:
            self.client = self.enterContext(TestClient(self.app))
            self.startup_discoveries = discovery.call_count
            self.assertEqual(self.client.get('/api/models', headers=headers('alice-sub')).status_code, 200)
            self.assertEqual(discovery.call_count, self.startup_discoveries)
        self.alice, self.bob = headers('alice-sub'), headers('bob-sub')
        response = self.client.post('/api/accounts', json={'subject': 'bob-sub', 'name': 'Bob', 'role': 'member'},
                                    headers=self.alice)
        self.assertEqual(response.status_code, 200, response.text)
        self.bob_account = response.json()['id']
        self.a = self.client.post('/api/sessions', json={'owner_id': self.bob_account}, headers=self.alice).json()['id']
        self.b = self.client.post('/api/sessions', headers=self.bob).json()['id']

    def close_registry(self):
        for rt in self.registry.items.values():
            rt.processes.close()
            rt.queue.put(None)
            rt.worker.join(3)
        self.registry.store.database.close()

    def test_model_discovery_is_opt_in_and_startup_only(self):
        self.assertEqual(self.startup_discoveries, int(self.settings.model_discovery))

    def test_authentication_origin_and_admin(self):
        for bad in ({}, {'x-chat-ai-oidc-subject': 'alice-sub'},
                    {**self.alice, 'x-chat-ai-proxy-secret': 'wrong'}):
            self.assertEqual(self.client.get('/api/account', headers=bad).status_code, 401)
            self.assertEqual(self.client.get('/api/sessions', headers=bad).status_code, 401)
        self.assertEqual(self.client.get('/api/account', headers=headers('not-on-list')).status_code, 403)
        self.assertEqual(self.client.get('/api/accounts', headers=self.bob).status_code, 403)
        self.assertEqual(self.client.post('/api/sessions', headers={**self.alice, 'origin': 'https://other.example'}).status_code, 403)
        self.assertEqual(self.client.get('/api/accounts', headers=self.alice).status_code, 200)
        me = self.client.get('/api/account', headers=self.alice)
        self.assertEqual(me.json()['role'], 'admin')
        self.assertEqual(me.headers['cache-control'], 'no-store')
        path = '/api/accounts/' + self.bob_account
        self.assertEqual(self.client.patch(path, json={'active': False}, headers=self.alice).status_code, 200)
        self.assertEqual(self.client.get(f'/api/sessions/{self.b}/history', headers=self.bob).status_code, 403)
        self.assertEqual(self.client.patch('/api/accounts/' + me.json()['id'], json={'active': False}, headers=self.alice).status_code, 409)
        self.assertEqual(self.client.patch(path, json={'active': True}, headers=self.alice).status_code, 200)
        self.assertEqual(self.client.get('/api/sessions', headers=self.bob).status_code, 200)

    def test_session_and_subagent_resources_are_private(self):
        child = self.registry.create(parent_session_id=self.b, owner_id='ignored').session.id
        self.assertTrue(self.registry.store.owns(child, self.bob_account))
        for actor, own, foreign in ((self.alice, {self.a}, self.b), (self.bob, {self.b, child}, self.a)):
            listed = self.client.get('/api/sessions', headers=actor).json()['sessions']
            self.assertEqual({item['id'] for item in listed}, own)
            path = f'/api/sessions/{foreign}'
            for method, suffix, body in (
                ('GET', '/history', None), ('GET', '/events', None), ('GET', '/watch', None),
                ('GET', '/processes', None), ('POST', '/processes/any/stop', None),
                ('POST', '/control/stop', None), ('GET', '/approvals', None), ('GET', '/questions', None),
                ('POST', '/access', {'mode': 'full_access'}), ('PATCH', '', {'title': 'changed'}),
                ('DELETE', '', None), ('GET', '/images', None), ('GET', '/images/x/content', None),
                ('HEAD', '/files/x/video', None), ('POST', '/messages', {'client_message_id': str(uuid4())}),
            ):
                with self.subTest(method=method, suffix=suffix):
                    self.assertEqual(self.client.request(method, path + suffix, headers=actor, json=body).status_code, 404)
            response = self.client.get('/api/session-stream', params={'cursor': f'{foreign}:0'}, headers=actor)
            self.assertEqual(json.loads(response.text.removeprefix('data: ')), {'id': foreign, 'error': 'Session not found'})
        self.assertEqual(self.client.get(f'/api/sessions/{child}/history', headers=self.alice).status_code, 404)
        artifact = self.registry.get(self.b).session.workspace / 'artifact.txt'
        artifact.write_text('only Bob')
        for prefix in (f'/api/sessions/{self.b}/workspace', artifact.parent.as_posix()):
            self.assertEqual(self.client.get(prefix + '/artifact.txt', headers=self.bob).text, 'only Bob')
            self.assertEqual(self.client.head(prefix + '/artifact.txt', headers=self.alice).status_code, 404)
        self.assertEqual(self.client.get('/api/sessions/missing/history', headers=self.alice).json(),
                         self.client.get(f'/api/sessions/{self.b}/history', headers=self.alice).json())

    def test_mux_mixed_targets_never_leak(self):
        async def run():
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            incoming.put_nowait({'type': 'http.request', 'body': b''})
            scope = {'type': 'http', 'http_version': '1.1', 'method': 'GET', 'path': '/api/session-stream',
                     'query_string': urlencode([('cursor', f'{key}:0') for key in (self.a, self.b)]).encode(),
                     'headers': [(key.encode(), value.encode()) for key, value in self.alice.items()],
                     'asgi': {'spec_version': '2.3'}}
            task = asyncio.create_task(self.app(scope, incoming.get, outgoing.put))
            try:
                self.assertEqual((await asyncio.wait_for(outgoing.get(), 3))['status'], 200)
                packets = []
                for _ in range(3):
                    frame = await asyncio.wait_for(outgoing.get(), 3)
                    packets.append(json.loads(frame['body'].decode().removeprefix('data: ')))
                self.assertEqual([p for p in packets if p['id'] == self.b],
                                 [{'id': self.b, 'error': 'Session not found'}])
                self.assertEqual([p['event']['type'] for p in packets if p['id'] == self.a],
                                 ['session.init', 'session.ready'])
                self.assertEqual(self.registry.get(self.b).bus.subscribers, [])
            finally:
                incoming.put_nowait({'type': 'http.disconnect'})
                await asyncio.wait_for(task, 3)

        asyncio.run(run())

    def test_disabling_member_closes_open_streams(self):
        async def run(path, query, *, publish, reenable):
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            incoming.put_nowait({'type': 'http.request', 'body': b''})
            scope = {'type': 'http', 'http_version': '1.1', 'method': 'GET', 'path': path,
                     'query_string': query.encode(),
                     'headers': [(key.encode(), value.encode()) for key, value in self.bob.items()],
                     'asgi': {'spec_version': '2.3'}}
            task = asyncio.create_task(self.app(scope, incoming.get, outgoing.put))
            account_path = '/api/accounts/' + self.bob_account
            rt = self.registry.get(self.b)

            def set_active(value):
                response = self.client.patch(account_path, json={'active': value}, headers=self.alice)
                self.assertEqual(response.status_code, 200, response.text)

            try:
                start = await asyncio.wait_for(outgoing.get(), 3)
                self.assertEqual(start['status'], 200)
                for _ in range(2):
                    frame = await asyncio.wait_for(outgoing.get(), 3)
                    self.assertTrue(frame['more_body'])
                self.assertEqual(len(rt.bus.subscribers), 1)
                await asyncio.to_thread(set_active, False)
                if reenable:
                    await asyncio.to_thread(set_active, True)
                if publish:
                    rt.bus.publish({'seq': 1, 'type': 'message.delta', 'text': 'not for revoked stream'})
                end = await asyncio.wait_for(outgoing.get(), 3)
                self.assertEqual(end, {'type': 'http.response.body', 'body': b'', 'more_body': False})
                self.assertEqual(rt.bus.subscribers, [])
                if not reenable:
                    account = await asyncio.to_thread(self.client.get, '/api/account', headers=self.bob)
                    self.assertEqual(account.status_code, 403)
            finally:
                incoming.put_nowait({'type': 'http.disconnect'})
                await asyncio.wait_for(task, 3)
                await asyncio.to_thread(set_active, True)

        for path, query in ((f'/api/sessions/{self.b}/events', ''),
                            ('/api/session-stream', urlencode({'cursor': f'{self.b}:0'}))):
            with self.subTest(path=path, scenario='idle'), patch('agent.web.events.HEARTBEAT_SECONDS', .2):
                asyncio.run(run(path, query, publish=False, reenable=False))
            # Prevent a heartbeat from being the reason for closure in this case.
            with self.subTest(path=path, scenario='live after re-enable'):
                asyncio.run(run(path, query, publish=True, reenable=True))
        self.assertEqual(self.client.get('/api/account', headers=self.bob).status_code, 200)

    def test_runner_and_storage_fail_closed(self):
        path = f'/api/sessions/{self.a}/messages'
        identifier = str(uuid4())
        response = self.client.post(path, json={'client_message_id': identifier, 'content': 'no execution'}, headers=self.alice)
        self.assertEqual(response.status_code, 503)
        rt = self.registry.get(self.a)
        self.assertEqual(rt.session.events.read(), [])
        self.assertIsNone(rt._web_receipts.find(identifier))
        with self.assertRaisesRegex(RuntimeError, 'Isolated execution'):
            rt.start('no execution')
        with self.assertRaisesRegex(RuntimeError, 'Isolated execution'):
            self.registry.delegate(self.a, 'no execution')
        with self.assertRaisesRegex(RuntimeError, 'original OIDC issuer'):
            SessionStore(self.root)
        with self.assertRaisesRegex(RuntimeError, 'original OIDC issuer'):
            SessionStore(self.root, issuer='https://unrelated.example')


class EnterpriseExecutionTests(EnterpriseAccessTests):
    settings = replace(SETTINGS, model_discovery=True, sandbox=SandboxSettings('local.example/sandbox@sha256:' + 'a' * 64, '/test/broker'))

    def test_runner_and_storage_fail_closed(self):
        from agent.enterprise.sandbox import Sandbox
        me = self.client.get('/api/account', headers=self.bob).json()
        self.assertIs(me['execution_enabled'], True)
        self.assertEqual(self.client.post(f'/api/sessions/{self.b}/messages',
                         json={'client_message_id': str(uuid4()), 'files': ['unsupported']}, headers=self.bob).status_code, 400)
        rt = self.registry.get(self.b)
        from agent.tools.result import ToolResult

        model_calls = 0

        def model(*_args, **_kwargs):
            nonlocal model_calls
            model_calls += 1
            if model_calls == 1:
                yield ModelChunk(tool_deltas=(ToolCallDelta(
                    id='sandbox-tool', name='write_file', arguments=json.dumps({'path': 'marker.txt', 'content': 'only Bob'})),))
            else:
                yield ModelChunk(content='sandbox path', finish_reason='stop')

        with (patch.object(Sandbox, 'prepare', autospec=True) as prepare,
              patch.object(Sandbox, 'call', autospec=True, return_value=ToolResult('sandbox write')) as invoke,
              patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', side_effect=model)):
            identifier = str(uuid4())
            url = f'/api/sessions/{self.b}/messages'
            payload = {'client_message_id': identifier, 'content': 'only Bob'}
            self.assertEqual(self.client.post(url, json=payload, headers=self.alice).status_code, 404)
            response = self.client.post(url, json=payload, headers=self.bob)
            self.assertTrue(response.json()['accepted'], response.text)
            self.registry.wait()
            self.assertEqual(prepare.call_args.args, (rt.sandbox,))
            self.assertEqual(invoke.call_args.args[:3], (rt.sandbox, 'write_file', {'path': 'marker.txt', 'content': 'only Bob'}))
            self.assertEqual(rt.session.events.read()[-1]['type'], 'turn.completed')
            self.assertTrue(self.client.post(url, json=payload, headers=self.bob).json()['accepted'])
            self.assertEqual(invoke.call_count, 1)
            self.assertFalse((rt.session.workspace / 'marker.txt').exists())
        with patch.object(Sandbox, 'close', autospec=True) as close:
            response = self.client.patch('/api/accounts/' + self.bob_account, json={'active': False}, headers=self.alice)
            self.assertEqual(response.status_code, 200)
            self.assertIn(rt.sandbox, [args.args[0] for args in close.call_args_list])
            self.assertNotIn(self.registry.get(self.a).sandbox, [args.args[0] for args in close.call_args_list])
        self.assertEqual(self.client.post(url, json=payload, headers=self.bob).status_code, 403)
        with self.assertRaisesRegex(RuntimeError, 'Isolated execution'):
            self.registry.delegate(self.b, 'not enabled yet')
