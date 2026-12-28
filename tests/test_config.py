"""Project config resolves paths/prompts and loads model identity and manual policy from providers."""
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import yaml

from agent.core.agent_factory import build_state
from agent.enterprise.settings import SandboxSettings
from agent.agentsessionstate.config import Config, load
from agent.agentsessionstate.prompts import read_memory


class PromptConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / 'session-data/sessions/example/workspace'
        (self.root / 'prompts').mkdir()
        self.main = self.root / 'prompts/main_agent.md'
        self.child = self.root / 'prompts/child_agent.md'
        self.main.write_text('主提示词，保留 JSON：{"ok": true}\n\n{{memory}}\n\n工作目录：{{workspace}}\n', encoding='utf-8')
        self.child.write_text('child\n\n{{memory}}\n\nWorkspace: {{workspace}}\n', encoding='utf-8')
        self.path = self.root / 'config.yaml'
        self.providers = self.root / 'providers.yaml'
        self.providers.write_text(yaml.safe_dump({
            'default_provider': 'gpt',
            'providers': {
                'gpt': {
                    'base_url': 'http://127.0.0.1:1/v1',
                    'default_model': 'gpt-test-high',
                    'defaults': {'thinking': 'enabled'},
                    'models': {'gpt-test-high': {'thinking': 'disabled'}},
                },
            },
        }), encoding='utf-8')
        self.data = {
            'system_prompt_file': './prompts/main_agent.md',
            'child_system_prompt_file': './prompts/child_agent.md',
            'providers_file': './providers.yaml',
            'storage_dir': './session-data',
        }

    def config(self):
        self.path.write_text(yaml.safe_dump(self.data), encoding='utf-8')
        return load(self.path)

    def test_provider_policy_is_loaded_from_relative_providers_file(self):
        config = self.config()
        self.assertEqual(config.providers_file, self.providers)
        self.assertEqual(config.model, {
            'provider': 'gpt', 'name': 'gpt-test-high',
            'thinking': 'disabled',
        })
        self.assertNotIn('model_overrides', Config.__dataclass_fields__)
        self.assertEqual(build_state(config, {}, [], self.workspace)['model'], config.model)

    def test_config_constructs_catalog_with_only_the_providers_path(self):
        with patch('agent.agentsessionstate.config.ModelCatalog') as catalog:
            catalog.return_value.default.return_value.as_dict.return_value = {'provider': 'gpt'}
            self.config()
        catalog.assert_called_once_with(self.providers)

    def test_unlisted_default_model_inherits_provider_defaults(self):
        providers = yaml.safe_load(self.providers.read_text(encoding='utf-8'))
        providers['providers']['gpt']['default_model'] = 'gpt-test-medium'
        self.providers.write_text(yaml.safe_dump(providers), encoding='utf-8')
        self.assertEqual(self.config().model, {
            'provider': 'gpt', 'name': 'gpt-test-medium',
            'thinking': 'enabled',
        })

    def test_environment_selects_config_when_no_path_is_given(self):
        self.config()
        with patch.dict(os.environ, {"CHAT_AI_CONFIG": str(self.path)}):
            self.assertEqual(load().storage_dir, self.root / "session-data")

    def test_explicit_path_takes_priority_over_environment(self):
        self.config()
        with patch.dict(os.environ, {"CHAT_AI_CONFIG": str(self.root / "missing.yaml")}):
            self.assertEqual(load(self.path).storage_dir, self.root / "session-data")

    def test_relative_utf8_files_are_loaded_and_factory_selects_by_role(self):
        config = self.config()
        self.assertEqual(config.storage_dir, self.root / "session-data")
        self.assertEqual(config.system_prompt_file, self.main)
        main = build_state(config, {}, [], self.workspace)
        child = build_state(config, {'parent_session_id': 'parent', 'system_prompt': 'legacy override'}, [], self.workspace)
        self.assertIn('主提示词，保留 JSON：{"ok": true}', main['messages'][0]['content'])
        self.assertTrue(main['messages'][0]['content'].endswith(f'工作目录：{self.workspace}'))
        self.assertTrue(child['messages'][0]['content'].endswith(f'child\n\nWorkspace: {self.workspace}'))

    def test_reopening_history_uses_the_current_prompt_file(self):
        config = self.config()
        saved = [{'role': 'system', 'content': 'old prompt'}, {'role': 'user', 'content': 'saved context'}]
        events = [{'type': 'context.compacted', 'messages': saved}]
        self.main.write_text('updated\n\n{{memory}}\n\nWorkspace: {{workspace}}', encoding='utf-8')
        restored = build_state(config, {}, events, self.workspace)['messages']
        self.assertTrue(restored[0]['content'].endswith(f'updated\n\nWorkspace: {self.workspace}'))
        self.assertEqual(restored[1:], saved[1:])

    def test_memory_is_opt_in_missing_is_ignored_and_slots_inside_memory_stay_literal(self):
        memory = self.main.with_name('memory.md')
        memory.write_bytes(b'\xff')
        disabled = self.config()
        self.assertNotIn('固定记忆', build_state(disabled, {}, [], self.workspace)['messages'][0]['content'])
        self.data['memory'] = {'enabled': True}
        enabled = self.config()
        self.assertEqual(enabled.memory_prompt_file, memory)
        with self.assertRaisesRegex(ValueError, 'memory.prompt_file'):
            build_state(enabled, {}, [], self.workspace)
        memory.unlink()
        self.assertNotIn('固定记忆', build_state(enabled, {}, [], self.workspace)['messages'][0]['content'])
        memory.write_text('测试 {{workspace}} {{memory}}', encoding='utf-8')
        prompt = build_state(enabled, {}, [], self.workspace)['messages'][0]['content']
        self.assertIn('## 固定记忆\n测试 {{workspace}} {{memory}}', prompt)
        self.assertTrue(prompt.endswith(f'工作目录：{self.workspace}'))

    def test_memory_checks_the_untrimmed_limits_in_unicode_characters(self):
        path = self.main.with_name('memory.md')
        for valid in ('字' * 1024, '字\n' * 200, ('字' * 999 + '\n') * 10):
            path.write_text(valid, encoding='utf-8')
            self.assertEqual(read_memory(path), valid)
        for invalid in (' ' * 1025, '\n' * 201, ('字' * 999 + '\n') * 10 + '字', ('字' * 999 + '\r\n') * 10):
            path.write_bytes(invalid.encode())
            with self.assertRaisesRegex(ValueError, 'memory.prompt_file'):
                read_memory(path)

    def test_enterprise_memory_is_opt_in_and_only_the_pod_workspace_is_rendered(self):
        self.data['enterprise'] = {'issuer': 'https://id.example/realm', 'origin': 'https://chat.example',
                                   'bootstrap_subject': 'admin'}
        self.data['memory'] = {'enabled': True, 'prompt_file': './curated.md'}
        (self.root / 'curated.md').write_text('enterprise notes')
        with patch.dict(os.environ, {'CHAT_AI_ENTERPRISE_PROXY_SECRET': 'test-only-' * 4}):
            config = self.config()
        for sandbox in (None, SandboxSettings('image', '/test/broker.yaml', '/test/k3s')):
            variant = replace(config, enterprise=replace(config.enterprise, sandbox=sandbox))
            for owner in ('guest:sample', 'member', 'admin'):
                prompt = build_state(variant, {'owner_id': owner}, [], self.workspace)['messages'][0]['content']
                self.assertIn('enterprise notes', prompt)
                self.assertNotIn(str(self.workspace), prompt)
                if sandbox:
                    self.assertTrue(prompt.endswith('/workspace'))
                else:
                    self.assertIn('No tools are available.', prompt)
                    self.assertNotIn('/workspace', prompt)

    def test_old_placeholders_and_workspace_before_the_end_are_not_supported(self):
        for template in ('old {workspace}', 'old {workspace}\n\n{{memory}}\n\n{{workspace}}',
                         '{{memory}}\n\n{{workspace}}\n\nextra', '{{memory}}\n\n{{workspace}}\n{{workspace}}'):
            self.main.write_text(template, encoding='utf-8')
            with self.subTest(template=template), self.assertRaisesRegex(ValueError, '系统模板'):
                self.config()

    def test_missing_blank_and_invalid_utf8_prompt_files_are_rejected(self):
        for value in [None, '', 'missing.md']:
            with self.subTest(path=value):
                self.data['system_prompt_file'] = value
                with self.assertRaisesRegex(ValueError, 'system_prompt_file'):
                    self.config()
        self.data['system_prompt_file'] = './prompts/main_agent.md'
        for content in [b' \n', b'\xff']:
            with self.subTest(content=content):
                self.main.write_bytes(content)
                with self.assertRaisesRegex(ValueError, 'system_prompt_file'):
                    self.config()

    def test_spill_directory_accepts_workspace_paths_without_creating_them(self):
        for directory in [".spill", "logs/output"]:
            with self.subTest(directory=directory):
                self.data["spill"] = {"directory": directory}
                self.assertEqual(self.config().spill["directory"], directory)
                self.assertFalse(self.workspace.exists())

    def test_spill_directory_rejects_invalid_and_outside_paths(self):
        outside = self.root / "outside"
        outside.mkdir()
        for directory in ["../outside", "logs/../outside", str(outside), "~/.spill", "", None, 123]:
            with self.subTest(directory=directory):
                self.data["spill"] = {"directory": directory}
                with self.assertRaisesRegex(ValueError, "spill.directory"):
                    self.config()
        self.assertEqual(list(outside.iterdir()), [])

    def test_structured_mcp_and_web_search_window(self):
        self.data["mcp"] = {"web": {"url": "http://web/mcp", "search": {"context_chars": 220}},
                            "other": {"url": "http://other/mcp"}}
        self.assertEqual(self.config().mcp, self.data["mcp"])
        self.data["mcp"] = {}
        self.assertEqual(self.config().mcp, {})

    def test_enterprise_ignores_daily_skill_search_settings(self):
        self.data['skill_search'] = {'embed_url': 'https://daily.example/embed',
                                     'rerank_url': 'https://daily.example/rerank'}
        self.assertEqual(self.config().skill_search, self.data['skill_search'])
        self.data['enterprise'] = {'issuer': 'https://id.example/realm', 'origin': 'https://chat.example',
                                   'bootstrap_subject': 'admin'}
        with patch.dict(os.environ, {'CHAT_AI_ENTERPRISE_PROXY_SECRET': 'test-only-' * 4}):
            self.assertEqual(self.config().skill_search, {})

    def test_enterprise_web_reranks_only_with_a_trusted_endpoint_and_allowed_search(self):
        enterprise = {'issuer': 'https://id.example/realm', 'origin': 'https://chat.example',
                      'bootstrap_subject': 'admin'}
        self.data['enterprise'] = enterprise
        self.data['mcp'] = {'web': {'url': 'https://daily.example/mcp',
                                    'search': {'rerank_url': 'https://daily.example/rerank'}}}
        with patch.dict(os.environ, {'CHAT_AI_ENTERPRISE_PROXY_SECRET': 'test-only-' * 4}):
            self.assertEqual(self.config().enterprise.web_rerank_url, '')
            enterprise['web_rerank_url'] = 'http://127.0.0.1:8779/rerank'
            with self.assertRaisesRegex(ValueError, 'enterprise.mcp.web search'):
                self.config()
            enterprise['mcp'] = {'web': {'url': 'https://public.example/mcp', 'tools': ['search']}}
            self.assertEqual(self.config().enterprise.web_rerank_url, enterprise['web_rerank_url'])
            for url in (None, 'http://192.0.2.20/rerank', 'https://user@public.example/rerank',
                        'https://public.example/rerank?url=x', 'https://public.example/rerank#redirect'):
                with self.subTest(url=url), self.assertRaisesRegex(ValueError, 'enterprise.web_rerank_url'):
                    enterprise['web_rerank_url'] = url
                    self.config()

    def test_invalid_mcp_configuration_is_rejected(self):
        for servers in [{"web": "http://web/mcp"}, {"web": {}}, {"web": {"url": " "}},
                        {"web": {"url": "http://web/mcp", "search": None}}]:
            with self.subTest(servers=servers):
                self.data["mcp"] = servers
                with self.assertRaisesRegex(ValueError, "mcp"):
                    self.config()
        for value in [0, -1, True, "200", 1.5]:
            with self.subTest(value=value):
                self.data["mcp"] = {"web": {"url": "http://web/mcp", "search": {"context_chars": value}}}
                with self.assertRaisesRegex(ValueError, "mcp.web.search.context_chars"):
                    self.config()
