from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent.agentsessionstate.config import load
from agent.cli import qwen4_baselines
from agent.core.session_registry import SessionRegistry
from agent.model.openai_compatible import build_request_options
from agent.model.providers import create
from agent.model.qwen4_prefix import MODEL, PROVIDER, request_tools


class Qwen4PrefixTests(unittest.TestCase):
    def test_live_request_uses_same_static_prefix_across_sessions_and_preserves_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = SessionRegistry(replace(load(), storage_dir=Path(tmp), mcp={}, context={}))
            target = registry.catalog.resolve(PROVIDER, MODEL)
            provider = create(PROVIDER, model=MODEL)
            sessions = [registry.create(model=target.as_dict()) for _ in range(2)]
            sessions += [registry.create(parent_session_id=rt.session.id, model=target.as_dict()) for rt in sessions]
            captured = []

            class Client:
                def stream(self, body, context):
                    captured.append(body)
                    return (chunk for chunk in [])

            try:
                # Run the real turn/request/notice path, replacing only HTTP I/O;
                # child setup uses start() so no delegated jobs or tools run.
                with patch.object(type(registry.catalog), 'get_binding', return_value=(Client(), provider)):
                    for i, runtime in enumerate(sessions):
                        agent = runtime.agent
                        if i % 2:
                            agent.tools.schemas.reverse()
                        runtime.start(agent.prepare_input(f"synthetic input {i}"))
                        runtime.queue.join()
                        body = captured[-1]
                        workspace = str(runtime.session.workspace)
                        self.assertEqual(agent.tools.workspace, runtime.session.workspace)
                        self.assertIn(workspace, agent.state['messages'][0]['content'])
                        self.assertEqual(body['messages'][0], agent.state['messages'][0])
                        self.assertTrue(body['messages'][0]['content'].endswith(workspace))
                        self.assertEqual(body['messages'][0]['content'].count(workspace), 1)
                        self.assertIn('[Runtime notice rules]', body['messages'][0]['content'])
                        self.assertTrue(body['messages'][1]['content'].startswith('[Runtime notice]\n[Runtime time]'))
                        self.assertIn(f'synthetic input {i}', body['messages'][2]['content'])
                # Children may make a second request under the completion rule.
                first = {body["messages"][2]["content"]: body for body in captured}
                for a, b in ((0, 1), (2, 3)):
                    x, y = (first[f'synthetic input {i}'] for i in (a, b))
                    self.assertEqual(x['messages'][0]['content'].removesuffix(str(sessions[a].session.workspace)),
                                     y['messages'][0]['content'].removesuffix(str(sessions[b].session.workspace)))
                    self.assertEqual(x['tools'], y['tools'])
                self.assertNotEqual(first['synthetic input 0']['tools'], first['synthetic input 2']['tools'])
            finally:
                for rt in sessions:
                    rt.queue.put(None)
                for rt in sessions:
                    rt.worker.join()
                registry.catalog.close()
                registry.store.database.close()

    def test_only_qwen4_sorts_tools_without_changing_system_message(self):
        messages = [{'role': 'system', 'content': 'Keep policy. Workspace: /actual'},
                    {'role': 'system', 'content': '[Runtime time] test'},
                    {'role': 'user', 'content': 'please test'}]
        tools = [{'type': 'function', 'function': {'name': 'some_tool', 'description': 'same',
                  'parameters': {'properties': {'z': {}, 'a': {'enum': ['B', 'A']}}, 'type': 'object'}}}]
        original = deepcopy((messages, tools))
        for model in ({'provider': 'gpt', 'name': MODEL}, {'provider': PROVIDER, 'name': 'Other'},
                      {'provider': 'local-qwen3p6-35b', 'name': 'Qwen3.6-35B-A3B'}):
            self.assertIs(request_tools(model, tools), tools)
        schemas = request_tools({'provider': PROVIDER, 'name': MODEL}, tools)
        for provider in (create(PROVIDER), create('gpt')):
            body = build_request_options(MODEL, messages, schemas, provider)
            self.assertEqual(body['messages'][0], messages[0])
            self.assertEqual(body['messages'][-1], messages[-1])
        self.assertEqual((messages, tools), original)
        fields = schemas[0]['function']['parameters']['properties']
        self.assertEqual(list(fields), ['a', 'z'])
        self.assertEqual(fields['a']['enum'], ['B', 'A'])

    def test_export_refuses_unreviewed_mcp_schema(self):
        with self.assertRaisesRegex(ValueError, 'reviewed web-only baseline'):
            qwen4_baselines.export(replace(load(), mcp={}), 'host', 'A')
