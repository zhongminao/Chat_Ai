import tempfile
import threading
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from fastapi import FastAPI
from PIL import Image

from agent.core.session_registry import SessionRegistry
from agent.web import app as web
from agent.agentsessionstate.config import load
from agent.model.protocol import ModelChunk
from agent.storage.session import SessionStore
from agent.web.images import image_router


class SessionApiTests(unittest.TestCase):
    def test_single_model_provider_display_uses_service_title_and_default_model(self):
        from agent.model.catalog import ModelCatalog
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "providers.yaml"
            path.write_text("""providers:
  local-qwen3-coder-30b:
    display_name: 本地 Qwen3-Coder-30B (llama.cpp · Q4)
    base_url: http://127.0.0.1:18080/v1
    default_model: qwen3-coder-30b
    token_counter: llama_cpp
""", encoding="utf-8")
            catalog = ModelCatalog(path)
            with patch.object(web, "registry", SimpleNamespace(catalog=catalog)), \
                 patch("agent.model.discovery.get_json", return_value={"data": [{"id": "qwen3-coder-30b"}]}):
                response = web.models()
                group = response["models"][0]
                self.assertEqual(response["defaultModel"]["name"], "qwen3-coder-30b")
            self.assertEqual(group["displayName"], "本地 Qwen3-Coder-30B (llama.cpp · Q4)")
            self.assertEqual(group["models"], [{"id": "qwen3-coder-30b", "name": "qwen3-coder-30b", "enabled": True, "vision": False}])

    def test_child_list_status_uses_summaries_without_reading_events(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = SessionRegistry(replace(load(), storage_dir=Path(directory), mcp={}))
            parent = registry.store.create()
            children = {}
            for status, event in [('idle', None), ('submitted', 'report.submitted'),
                                  ('failed', 'turn.failed'), ('cancelled', 'turn.cancelled')]:
                child = registry.store.create(parent_session_id=parent.id)
                if event:
                    child.events.append(event, content='report', reason='stopped')
                children[status] = child.id
            active = registry.store.create(parent_session_id=parent.id)
            registry.items[active.id] = SimpleNamespace(busy=True)
            with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), \
                 patch('agent.storage.event_log.EventLog.read', side_effect=AssertionError('no event reads')):
                items = {item['id']: item for item in web.sessions()['sessions']}
            self.assertEqual(items[parent.id]['status'], 'idle')
            for status, identifier in children.items():
                self.assertEqual(items[identifier]['status'], status)
                self.assertFalse(items[identifier]['busy'])
            self.assertEqual(items[active.id]['status'], 'running')
            self.assertTrue(items[active.id]['busy'])
            registry.store.database.close()

    def test_image_upload_and_download_without_rename(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = SessionRegistry(replace(load(), storage_dir=Path(directory), mcp={}))
            runtime = registry.create()
            app = FastAPI()
            app.include_router(image_router(registry.store))
            data = BytesIO()
            Image.new('RGB', (20, 10), 'blue').save(data, format='PNG')
            try:
                with TestClient(app) as client:
                    prefix = f'/api/sessions/{runtime.session.id}/images'
                    uploaded = client.post(prefix, files={'file': ('plot.png', data.getvalue(), 'image/png')})
                    self.assertEqual(uploaded.status_code, 200)
                    image = uploaded.json()['image']
                    path = prefix + '/' + image['id']
                    self.assertEqual(client.patch(path, json={'name': '结果图'}).status_code, 404)
                    self.assertEqual(client.get(path + '/content').content, data.getvalue())
                    self.assertEqual(client.get(path + '/content?preview=true').headers['content-type'], 'image/png')
                    reopened = SessionStore(Path(directory))
                    try:
                        restored = reopened.open(runtime.session.id)
                        self.assertEqual(restored.images.list()[0]['name'], 'plot.png')
                        self.assertEqual(restored.events.read(), [])
                    finally:
                        reopened.database.close()
                    self.assertEqual(client.get(prefix + '/missing/content').status_code, 404)
            finally:
                registry.delete(runtime.session.id)
                runtime.worker.join(5)

    def test_model_switch_changes_state_without_initializing_mcp_or_model_clients(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(load(), approval_mode="full_access", storage_dir=Path(directory), mcp={'offline': {'url': 'http://127.0.0.1:1/mcp'}})
            registry = SessionRegistry(config)
            with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), TestClient(web.app) as client:
                identifier = client.post('/api/sessions').json()['id']
                path = f'/api/sessions/{identifier}'
                runtime = registry.get(identifier)
                selected = runtime.state['model']
                with patch('agent.core.agent_factory.McpClient', side_effect=AssertionError('MCP must stay disconnected')), \
                     patch('agent.model.catalog.ModelCatalog.get_binding', side_effect=AssertionError('no model client needed')):
                    response = client.post(path + '/model', json={'provider': selected['provider'], 'model': selected['name']})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['model'], selected)
                    self.assertIsNone(runtime._agent)
                    self.assertEqual(client.get(path + '/conversation').status_code, 404)
                    runtime.busy = True
                    try:
                        self.assertEqual(client.post(path + '/model', json={'provider': selected['provider'], 'model': selected['name']}).status_code, 409)
                    finally:
                        runtime.busy = False
                self.assertEqual([event['type'] for event in runtime.session.events.read()], ['model.changed'])
                self.assertEqual(client.delete(path).status_code, 200)
                runtime.worker.join(5)

    def test_deepseek_catalog_exposes_normalized_gateway_efforts_only(self):
        with patch('agent.model.discovery.get_json', return_value={'data': [
            {'id': 'deepseek-flash', 'reasoning_efforts': ['none', 'low', 'high', 'max'],
             'default_reasoning_effort': 'none'},
            {'id': 'unconfigured', 'effort': {'supported_levels': ['low', 'high'], 'default_level': 'high'}},
        ]}):
            from agent.model.catalog import ModelCatalog
            catalog = ModelCatalog(load().providers_file)
            with patch.object(web, 'registry', SimpleNamespace(catalog=catalog)):
                group = next(group for group in web.models()['models'] if group['provider'] == 'deepseek')
        option = group['models'][0]
        self.assertEqual(option['reasoning_efforts'], ['none', 'low', 'high', 'max'])
        self.assertEqual(option['default_reasoning_effort'], 'none')
        self.assertNotIn('reasoning_efforts', group['models'][1])
        self.assertNotIn('default_reasoning_effort', group['models'][1])

    def test_reasoning_effort_is_validated_and_restored_from_history(self):
        def model_list(url, key, timeout):
            if '/gpt-chat/' in url:
                return {'data': [{'id': 'gpt-6.1-sol', 'reasoning_efforts': ['low', 'medium'],
                                  'default_reasoning_effort': 'medium'}]}
            if '/gpt-res/' in url:
                return {'data': [{'id': 'gpt-6.3-astra', 'reasoning_efforts': ['medium', 'xhigh'],
                                  'default_reasoning_effort': 'medium'}]}
            if '/deepseek/' in url:
                return {'data': [{'id': 'deepseek-flash', 'reasoning_efforts': ['none', 'max'],
                                  'default_reasoning_effort': 'none'}]}
            return {'data': []}

        with tempfile.TemporaryDirectory() as directory, \
                patch('agent.model.discovery.get_json', side_effect=model_list):
            config = replace(load(), storage_dir=Path(directory), mcp={})
            registry = SessionRegistry(config)
            with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), TestClient(web.app) as client:
                identifier = client.post('/api/sessions').json()['id']
                path = f'/api/sessions/{identifier}'
                runtime = registry.get(identifier)
                from agent.core.agent_factory import build_state
                for provider, model, level, thinking in (
                    ('gpt', 'gpt-6.1-sol', 'low', 'disabled'),
                    ('gpt-res', 'gpt-6.3-astra', 'xhigh', 'disabled'),
                    ('deepseek', 'deepseek-flash', 'max', 'enabled'),
                    ('deepseek', 'deepseek-flash', 'none', 'disabled'),
                ):
                    target = {'provider': provider, 'model': model}
                    self.assertEqual(client.post(path + '/model', json={**target, 'reasoning_effort': 'invalid'}).status_code, 400)
                    response = client.post(path + '/model', json={**target, 'reasoning_effort': level})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['model'], {
                        'provider': provider, 'name': model, 'reasoning_effort': level, 'thinking': thinking,
                    })
                    restored = build_state(config, runtime.meta, runtime.session.events.read(), runtime.session.workspace, registry.catalog)
                    self.assertEqual(restored['model'], response.json()['model'])
                self.assertEqual(client.delete(path).status_code, 200)
                runtime.worker.join(5)

    def test_first_message_title_is_available_while_reply_is_still_running(self):
        entered, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            config = replace(load(), approval_mode="full_access", storage_dir=Path(directory), mcp={})
            registry = SessionRegistry(config)

            def stream(*args, **kwargs):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test did not release model')
                yield ModelChunk(content='你好！')

            with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), \
                 patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())), \
                 patch('agent.workflows.turn.nodes.stream', side_effect=stream), TestClient(web.app) as client:
                identifier = client.post('/api/sessions').json()['id']
                runtime = registry.get(identifier)
                try:
                    before = client.get('/api/sessions').json()['sessions'][0]
                    self.assertEqual(before['title'], '新会话')
                    endpoint = f'/api/sessions/{identifier}/messages'
                    body = {'client_message_id': str(uuid4()), 'content': '你好'}
                    self.assertEqual(client.post(endpoint, json=body).status_code, 200)
                    self.assertTrue(entered.wait(5))
                    retry = client.post(endpoint, json=body)
                    self.assertEqual(retry.status_code, 200)
                    starts = [event for event in runtime.session.events.read() if event['type'] == 'turn.started']
                    self.assertEqual([event['clientMessageId'] for event in starts], [body['client_message_id']])
                    self.assertEqual(retry.json()['started_seq'], starts[0]['seq'])
                    self.assertEqual(client.post(endpoint, json={**body, 'content': 'changed'}).status_code, 409)
                    self.assertEqual(client.post(endpoint, json={**body, 'client_message_id': str(uuid4())}).status_code, 409)
                    during = client.get('/api/sessions').json()['sessions'][0]
                    self.assertTrue(during['busy'])
                    self.assertEqual(during['title'], '你好')
                    self.assertEqual(client.patch(f'/api/sessions/{identifier}', json={'title': '我的打招呼'}).status_code, 200)
                    self.assertEqual(client.get('/api/sessions').json()['sessions'][0]['title'], '我的打招呼')
                finally:
                    release.set()
                    registry.wait()
                    registry.delete(identifier)
                    runtime.worker.join(5)

    def test_list_uses_summaries_without_reconstructing_conversations(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(load(), approval_mode="full_access", storage_dir=Path(directory), mcp={})
            registry = SessionRegistry(config)
            runtime = registry.create()
            runtime.session.events.append('turn.started', prompt='list title', images=[])
            try:
                with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), \
                     patch('agent.storage.event_log.EventLog.read', side_effect=AssertionError('list must not load full history')), \
                     TestClient(web.app) as client:
                    item = client.get('/api/sessions').json()['sessions'][0]
                    self.assertEqual(item['title'], 'list title')
                    self.assertFalse(item['empty'])
                    self.assertIsNone(runtime._agent)
                    self.assertIsNone(runtime._state)
                    runtime.busy = True
                    self.assertEqual(client.get('/api/sessions').json()['sessions'][0]['status'], 'running')
                    runtime.busy = False
            finally:
                runtime.busy = False
                registry.delete(runtime.session.id)
                runtime.worker.join(5)

    def test_status_queries_do_not_start_inference_and_keep_independent_cursors(self):
        with tempfile.TemporaryDirectory() as directory:
            config = replace(load(), approval_mode="full_access", storage_dir=Path(directory), mcp={})
            registry = SessionRegistry(config)
            with patch.object(web, 'registry', registry), patch.object(web, 'session_store', registry.store), TestClient(web.app) as client:
                identifier = client.post('/api/sessions').json()['id']
                monitor = registry.monitor(identifier)
                monitor.update('bash:example', kind='bash', status='running')
                path = f'/api/sessions/{identifier}/watch'
                snapshot = client.get(path).json()
                self.assertEqual(snapshot['changes'][0]['kind'], 'bash')
                monitor.update('bash:example', kind='bash', status='completed', result_path='/tmp/output.log')
                query = f'{path}?cursor={snapshot["cursor"]}'
                self.assertEqual(client.get(query).json(), client.get(query).json())
                self.assertEqual(client.get(path + '?cursor=999').status_code, 400)
                self.assertEqual(client.get(path + '?timeout=200').status_code, 422)
                self.assertIsNone(registry.get(identifier)._agent)
                self.assertEqual(registry.get(identifier).session.events.read(), [])
                self.assertEqual(client.delete(f'/api/sessions/{identifier}').status_code, 200)


if __name__ == '__main__':
    unittest.main()
