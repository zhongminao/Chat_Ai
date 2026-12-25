"""Enterprise model routes, allowlist, default and persisted history."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent.agentsessionstate.config import load
from agent.core.session_registry import SessionRegistry
from agent.agentsessionstate.commands import SwitchModel
from agent.model.catalog import ModelCatalog
from agent.model.discovery import refresh_catalog
from agent.enterprise.settings import EnterpriseSettings
from agent.web.events import initialize


PROFILE = Path(__file__).resolve().parents[1] / 'deploy/enterprise/private/providers.json'


class EnterpriseModelResumeTests(unittest.TestCase):
    def test_qwen4_then_gpt_62_sol_without_random_fallback(self):
        records = {'gpt-chat': ['gpt-6.2-sol', 'gpt-6.1-sol', 'unknown-upstream-model'],
                   'gpt-res': ['gpt-6.3-astra'], 'deepseek': ['deepseek-v4-pro']}

        local_status = None

        def discover(url, key, timeout):
            if '18084' in url:
                if local_status is None:
                    raise OSError('Qwen unavailable')
                return {'data': [{'id': 'Qwen4-35B-A3B', 'status': {'value': local_status}}]}
            route = url.split('/')[3]
            self.assertEqual(key, 'gateway')
            return {'data': [{'id': name} for name in records[route]]}

        with patch.dict('os.environ', {'CHAT_AI_DEFAULT_PROVIDER': ''}):
            catalog = ModelCatalog(PROFILE)
        self.addCleanup(catalog.close)
        with patch('agent.model.discovery.get_json', side_effect=discover):
            for local_status, expected in ((None, ('gpt', 'gpt-6.2-sol')),
                                           ('loading', ('gpt', 'gpt-6.2-sol')),
                                           ('loaded', ('qwen', 'Qwen4-35B-A3B'))):
                with self.subTest(status=local_status):
                    refresh_catalog(catalog)
                    target = catalog.new_session_default()
                    self.assertEqual((target.provider, target.name), expected)
            local_status = None
            records['gpt-chat'].remove('gpt-6.2-sol')
            refresh_catalog(catalog)
            self.assertEqual(catalog.new_session_default().provider, 'qwen')
            self.assertEqual(catalog.models_for('qwen'), [])
        self.assertEqual([m['id'] for m in catalog.models_for('gpt')], ['gpt-6.1-sol'])
        with self.assertRaisesRegex(ValueError, 'not allowed'):
            catalog.resolve('gpt', 'unknown-upstream-model')
        for provider, name, protocol, endpoint in (
            ('gpt', 'gpt-6.2-sol', 'chat_completions', '18100/gpt-chat/v1'),
            ('gpt-res', 'gpt-6.3-astra', 'responses', '18100/gpt-res/v1'),
            ('deepseek', 'deepseek-v4-pro', 'chat_completions', '18100/deepseek/v1'),
            ('qwen', 'Qwen4-35B-A3B', 'chat_completions', '18084/v1'),
        ):
            target = catalog.resolve(provider, name)
            self.assertEqual(catalog.protocol(target.as_dict()), protocol)
            with patch('agent.model.catalog.ModelHttpClient') as client:
                catalog.get_binding(target)
                self.assertEqual(client.call_args.kwargs['base_url'], 'http://127.0.0.1:' + endpoint)

    def test_private_profile_restores_runtime_and_sse_without_rewriting_history(self):
        cloud = {'provider': 'gpt-res', 'name': 'retired-model', 'reasoning_effort': 'high'}
        local = {'provider': 'qwen', 'name': 'Qwen4-35B-A3B', 'thinking': 'disabled'}
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', {'CHAT_AI_DEFAULT_PROVIDER': ''}):
            enterprise = EnterpriseSettings('https://example.invalid/id', 'https://example.invalid', 'admin', 'x' * 32,
                                            guests=True)
            registry = SessionRegistry(replace(load(), providers_file=PROFILE, storage_dir=Path(directory),
                                               enterprise=enterprise, mcp={}))
            try:
                self.assertEqual(set(registry.catalog.providers), {'qwen', 'gpt', 'gpt-res', 'deepseek'})
                for from_switch in (False, True):
                    with self.subTest(from_switch=from_switch):
                        created = registry.store.create(model=local if from_switch else cloud,
                                                        owner_id=registry.accounts.find('admin')['id'])
                        created.events.append('turn.started', prompt='old question')
                        created.events.append('model.started')
                        created.events.append('message.delta', text='old answer')
                        created.events.append('model.completed')
                        created.events.append('turn.completed', answer='old answer')
                        if from_switch:
                            created.events.append('model.changed', old=local, new=cloud, modelRouteExplicit=True)
                        before = created.events.path.read_bytes()
                        runtime = registry.get(created.id)
                        snapshot, _ = initialize(runtime, 0)
                        self.assertEqual(snapshot['model'], local)
                        self.assertIsNone(runtime._state)
                        self.assertEqual(runtime.state['model'], local)
                        self.assertEqual([message['content'] for message in runtime.state['messages'][1:]],
                                         ['old question', 'old answer'])
                        self.assertEqual(created.events.path.read_bytes(), before)
                        self.assertEqual(registry.store.metadata(created.id)['model'], local if from_switch else cloud)
                chosen = runtime.dispatch(SwitchModel(provider='gpt-res', model='gpt-6.3-astra'))
                self.assertEqual((chosen['provider'], chosen['name']), ('gpt-res', 'gpt-6.3-astra'))
                self.assertEqual(initialize(runtime, 0)[0]['model'], chosen)
                with self.assertRaisesRegex(ValueError, 'not allowed'):
                    runtime.dispatch(SwitchModel(provider='gpt', model='outside-profile'))
            finally:
                for runtime in registry.items.values():
                    runtime.queue.put(None)
                    runtime.worker.join(5)
                registry.store.database.close()
                registry.catalog.close()
