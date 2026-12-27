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
        self.web = module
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

    def test_archive_search_only_matches_the_current_accounts_archived_conversations(self):
        store = self.registry.store
        mine = store.open(self.a).events
        mine.append('turn.started', prompt='My Prompt')
        mine.append('model.started')
        mine.append('message.delta', text='月球')
        mine.append('message.delta', text='基地')
        mine.append('model.completed', reasoning_content='Hidden thought')
        mine.append('turn.completed', answer='Displayed answer')
        other = store.open(self.b).events
        other.append('turn.started', prompt='Bob private phrase')
        other.append('turn.completed', answer='月球基地')
        store.update(self.a, title='Visible TITLE', archived=True)
        store.update(self.b, archived=True)
        active = self.registry.create(owner_id=store.metadata(self.a)['owner_id']).session
        active.events.append('turn.started', prompt='月球基地 elsewhere')
        active.events.append('turn.completed', answer='Title')

        def search(actor, query):
            response = self.client.post('/api/archives/search', headers=actor, json={'query': query})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            return response.json()['ids']

        for query in ('  TITLE  ', '月球基地', 'My prompt', 'displayed answer'):
            self.assertEqual(search(self.alice, query), [self.a])
        self.assertEqual(search(self.bob, '月球基地'), [self.b])
        self.assertEqual(search(self.alice, 'Bob private phrase'), [])
        self.assertEqual(search(self.alice, 'Hidden thought'), [])
        self.assertEqual(self.client.post('/api/archives/search', json={'query': 'TITLE'}).status_code, 401)
        self.assertEqual(self.client.post('/api/archives/search', headers=self.alice,
                                          json={'query': 'x' * 201}).status_code, 422)

    def close_registry(self):
        for rt in self.registry.items.values():
            rt.processes.close()
            rt.queue.put(None)
            rt.worker.join(3)
        self.registry.store.database.close()

    def test_member_and_admin_can_chat_without_eager_sandbox_or_host_tools(self):
        catalog = self.client.get('/api/models', headers=self.bob).json()
        self.assertEqual(catalog, self.client.get('/api/models', headers=self.alice).json())
        self.assertTrue(catalog['defaultModel']['name'])
        for actor, session in ((self.alice, self.a), (self.bob, self.b)):
            with (self.subTest(session=session),
                patch('agent.enterprise.sandbox.Sandbox.prepare', side_effect=AssertionError('No tool requested')) as prepare,
                patch('agent.tools.router.execute', side_effect=AssertionError('No host tools')) as host,
                patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
                patch('agent.workflows.turn.nodes.stream', side_effect=lambda *a, **kw: (chunk for chunk in (ModelChunk(content='model reply', finish_reason='stop'),))) as stream,
            ):
                base = f'/api/sessions/{session}'
                enabled = self.settings.sandbox is not None
                self.assertIs(self.client.get('/api/account', headers=actor).json()['tools_enabled'], enabled)
                self.assertEqual(self.client.post(base + '/access', headers=actor, json={'mode': 'audit'}).status_code,
                                 200 if enabled else 503)
                response = self.client.post(base + '/messages', headers=actor,
                                            json={'client_message_id': str(uuid4()), 'content': 'hello'})
                self.assertTrue(response.json()['accepted'], response.text)
                self.registry.wait()
                call = stream.call_args.args
                if not enabled:
                    self.assertEqual(call[3], [])
                    self.assertIn('No tools', call[2][0]['content'])
                self.assertFalse({'enable_mcp', 'search_skills'} & {tool['function']['name'] for tool in call[3]})
                self.assertIn('不可用', self.registry.get(session).agent.tools.call('search_skills', {'query': 'test'}))
                events = self.registry.get(session).session.events.read()
                self.assertEqual(events[-1]['type'], 'turn.completed', events[-1])
                self.assertEqual(events[-1]['answer'], 'model reply')
                prepare.assert_not_called()
                host.assert_not_called()

    def test_text_only_rejects_unexpected_tool_calls(self):
        if self.settings.sandbox is not None:
            return

        def model(*_args, **_kwargs):
            yield ModelChunk(tool_deltas=(ToolCallDelta(id='unexpected', name='bash', arguments='{}'),))

        with (patch('agent.tools.router.ToolRouter.call') as tool,
              patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', side_effect=model)):
            url = f'/api/sessions/{self.b}/messages'
            response = self.client.post(url, headers=self.bob,
                                        json={'client_message_id': str(uuid4()), 'content': 'hello'})
            self.assertEqual(response.status_code, 200)
            self.registry.wait()
            last = self.registry.get(self.b).session.events.read()[-1]
            self.assertEqual(last['type'], 'turn.failed')
            self.assertIn('text-only', last['reason'])
            tool.assert_not_called()

    def test_model_discovery_is_opt_in_and_startup_only(self):
        self.assertEqual(self.startup_discoveries, int(self.settings.model_discovery))

    def test_create_returns_the_selected_catalog_default(self):
        default = self.client.get('/api/models', headers=self.bob).json()['defaultModel']
        response = self.client.post('/api/sessions', headers=self.bob)
        self.assertEqual(response.status_code, 200)
        created = response.json()
        self.assertEqual(created['model'], default)
        self.assertEqual(self.registry.store.metadata(created['id'])['model'], default)

    def test_explicit_model_refresh_is_opt_in_and_throttled(self):
        with patch.object(self.web, 'refresh_catalog') as refresh:
            for path in ('/api/models', '/api/models?refresh=true', '/api/models?refresh=true'):
                self.assertEqual(self.client.get(path, headers=self.bob).status_code, 200)
            self.assertEqual(refresh.call_count, int(self.settings.model_discovery))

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
        payload = {'client_message_id': identifier, 'content': 'text only'}
        self.assertEqual(self.client.post(path, json=payload).status_code, 401)
        self.assertEqual(self.client.post(path, json=payload, headers=self.bob).status_code, 404)
        rt = self.registry.get(self.a)
        with self.assertRaisesRegex(RuntimeError, 'authenticated Web account'):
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
        self.assertIs(me['tools_enabled'], True)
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

        with (patch.object(Sandbox, 'prepare', autospec=True, side_effect=AssertionError('Do not prepare eagerly')) as prepare,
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
            prepare.assert_not_called()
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


class EnterpriseFeatureTests(TestCase):
    setUp = EnterpriseAccessTests.setUp
    close_registry = EnterpriseAccessTests.close_registry
    settings = replace(EnterpriseExecutionTests.settings, file_uploads=True, mcp={
        'reference': {'url': 'https://tools.example.invalid/mcp', 'tools': ['lookup']},
    })

    def test_member_upload_reaches_only_its_sandbox(self):
        from agent.enterprise.sandbox import Sandbox

        base = f'/api/sessions/{self.b}'
        self.assertTrue(self.client.get('/api/account', headers=self.bob).json()['files_enabled'])
        data = {'file': ('hello.txt', b'file content')}
        self.assertEqual(self.client.post(base + '/files', headers=self.alice, files=data).status_code, 404)
        self.assertEqual(self.client.post(base + '/files', headers=self.bob, files={
            'file': ('oversize.bin', b'x' * (4 * 1024 * 1024 + 1)),
        }).status_code, 413)
        response = self.client.post(base + '/files', headers=self.bob, files=data)
        self.assertEqual(response.status_code, 200, response.text)
        file = response.json()['file']
        self.assertNotIn('path', file)
        identifier = file['id']
        target = f'/workspace/.uploads/{identifier}.txt'
        with (patch.object(Sandbox, 'import_attachment', autospec=True, return_value=target) as relay,
              patch('agent.tools.mcp.client.McpClient._list', return_value=[]),
              patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())),
              patch('agent.workflows.turn.nodes.stream', return_value=iter([ModelChunk(content='ok', finish_reason='stop')]))):
            request = {'client_message_id': str(uuid4()), 'files': [identifier], 'content': 'read this'}
            foreign = self.client.post(f'/api/sessions/{self.a}/messages', headers=self.alice, json=request)
            self.assertEqual(foreign.status_code, 404)
            relay.assert_not_called()
            for _ in range(2):
                result = self.client.post(base + '/messages', json=request, headers=self.bob)
                self.assertEqual(result.status_code, 200, result.text)
                self.registry.wait()
            rt = self.registry.get(self.b)
            relay.assert_called_once_with(rt.sandbox, f'{identifier}.txt', b'file content')
            start = next(e for e in rt.session.events.read() if e['type'] == 'turn.started')
            self.assertIn(target, start['prompt'])
            self.assertNotIn(str(self.root), start['prompt'])

    def test_artifact_download_permissions_headers_and_no_host_fallback(self):
        from agent.enterprise.artifacts import ArtifactTooLarge
        from agent.enterprise.sandbox import Sandbox

        runtime = self.registry.items[self.b]
        name = '报告 #?.html'
        (runtime.session.workspace / name).write_text('private host data')
        data = b'<script>alert(1)</script>\x00\xff'
        url = f'/api/sessions/{self.b}/files/artifact'
        params = {'path': '/workspace/' + name}
        with (patch.object(self.registry, 'get', side_effect=AssertionError('no runtime creation')),
              patch.object(Sandbox, '_kubectl', side_effect=AssertionError('no Pod creation')),
              patch.object(Sandbox, 'export_artifact', autospec=True, return_value=data) as export):
            self.assertEqual(self.client.get(url, params=params).status_code, 401)
            self.assertEqual(self.client.get(url, params=params, headers=self.alice).status_code, 404)
            self.assertEqual(self.client.get(url, params={'path': '/etc/passwd'}, headers=self.bob).status_code, 404)
            export.assert_not_called()
            response = self.client.get(url, params=params, headers={**self.bob, 'range': 'bytes=0-5'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.content, data)
            self.assertEqual(response.headers['content-type'], 'application/octet-stream')
            self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
            self.assertEqual(response.headers['content-security-policy'], 'sandbox')
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual(response.headers['content-disposition'],
                             "attachment; filename*=UTF-8''%E6%8A%A5%E5%91%8A%20%23%3F.html")
            export.assert_called_once_with(runtime.sandbox, '/workspace/' + name)
            admin_url = f'/api/sessions/{self.a}/files/artifact'
            self.assertEqual(self.client.get(admin_url, params=params, headers=self.alice).status_code, 200)
            self.assertEqual(self.client.get(admin_url, params=params, headers=self.bob).status_code, 404)
            self.assertEqual(self.client.post(f'/api/sessions/{self.a}/files', headers=self.alice,
                                             files={'file': ('admin.txt', b'own')}).status_code, 200)
            export.side_effect = FileNotFoundError
            self.assertEqual(self.client.get(url, params=params, headers=self.bob).status_code, 404)
            export.side_effect = ArtifactTooLarge
            self.assertEqual(self.client.get(url, params=params, headers=self.bob).status_code, 413)
            with patch.object(self.registry.accounts, 'authorized', side_effect=[True, False]):
                export.side_effect = None
                response = self.client.get(url, params=params, headers=self.bob)
                self.assertEqual(response.status_code, 403)
                self.assertNotIn(data, response.content)
            self.app.state.file_uploads = False
            self.assertEqual(self.client.get(url, params=params, headers=self.bob).status_code, 403)
            self.app.state.file_uploads = True

            old = self.registry.items.pop(self.b)
            try:
                export.reset_mock()
                self.assertEqual(self.client.get(url, params=params, headers=self.bob).status_code, 404)
                export.assert_not_called()
            finally:
                self.registry.items[self.b] = old

    def test_upload_checks_actual_multipart_bytes_and_rechecks_admission_on_save(self):
        from agent.enterprise.attachments import MAX_FILE_BYTES, MAX_REQUEST_BYTES
        from agent.storage.files import FileStore

        url = f'/api/sessions/{self.b}/files'
        content = b'--abc\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\nhello\r\n--abc--\r\n'
        headers = {**self.bob, 'content-type': 'multipart/form-data; boundary=abc'}
        store = FileStore(self.registry.store.path(self.b))
        for size, status in ((None, 411), ('bogus', 411), (MAX_REQUEST_BYTES + 1, 413),
                             (len(content) - 1, 413), (len(content) + 1, 400)):
            with self.subTest(size=size):
                declared = {'content-length': str(size)} if size is not None else {'transfer-encoding': 'chunked'}
                response = self.client.post(url, headers={**headers, **declared}, content=content)
                self.assertEqual(response.status_code, status, response.text)
                self.assertFalse(store.root.exists())
        duplicate_headers = [*headers.items(), ('content-length', str(len(content))), ('content-length', str(len(content)))]
        self.assertEqual(self.client.post(url, headers=duplicate_headers, content=content).status_code, 411)
        response = self.client.post(url, headers=headers, content=content.rsplit(b'--abc--', 1)[0])
        self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse(store.root.exists())
        # Content-Length is valid and under the multipart cap, but the actual file exceeds 4 MiB.
        response = self.client.post(url, headers=self.bob, files={'file': ('large.bin', b'x' * (MAX_FILE_BYTES + 1))})
        self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(list(store.root.iterdir()), [])
        with patch.object(self.registry.accounts, 'authorized', return_value=False):
            response = self.client.post(url, headers=headers, content=content)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(list(store.root.iterdir()), [])

    def test_member_gets_only_reviewed_mcp_tools(self):
        from types import SimpleNamespace

        rt = self.registry.get(self.b)
        specs = [SimpleNamespace(name=name, description='', input_schema={}) for name in ('lookup', 'not_allowed')]
        with patch('agent.tools.mcp.client.McpClient._list', return_value=specs) as discover:
            rt.session.events.append('mcp.enabled', alias='dynamic_ignored', url='https://other.invalid/mcp')
            tools = rt.agent.tools
        discover.assert_called_once_with('https://tools.example.invalid/mcp')
        self.assertIn('mcp_reference_lookup', {item['function']['name'] for item in tools.schemas})
        self.assertIn('不可用', tools.call('mcp_reference_not_allowed', {}))
        self.assertIn('不可用', tools.call('enable_mcp', {'url': 'https://other.invalid/mcp'}))
