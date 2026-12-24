"""Run the enterprise migration's compatibility baseline against disposable state."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml


ROOT = Path(__file__).resolve().parents[1]
MODULES = (
    'test_session_api', 'test_session_events', 'test_session_stream',
    'test_session_properties', 'test_session_deletion', 'test_web_shutdown',
    'test_file_upload_api', 'test_workspace_files',
    'test_model_http_client', 'test_responses', 'test_bash_sessions', 'test_enterprise_access',
    'test_enterprise_sandbox',
)


def main() -> int:
    with TemporaryDirectory(prefix='chat-ai-enterprise-baseline-') as directory:
        root = Path(directory)
        providers = yaml.safe_load((ROOT / 'agent/model/providers/providers.yaml').read_text())
        for provider in providers['providers'].values():
            # Retain route names and model policy for tests, not real endpoints or keys.
            route = provider['base_url'].split('/', 3)[-1]
            provider.update(base_url=f'http://127.0.0.1:1/{route}', api_key_default='test-only')
            provider.pop('base_url_env', None)
            provider.pop('api_key_env', None)
        (root / 'providers.yaml').write_text(yaml.safe_dump(providers, sort_keys=False))
        config = yaml.safe_load((ROOT / 'config.yaml').read_text())
        config.update(storage_dir='storage', providers_file='providers.yaml', mcp={},
                      skill_search={'embed_url': '', 'rerank_url': ''})
        for owner, key in ((config, 'system_prompt_file'), (config, 'child_system_prompt_file'),
                           (config['context'], 'prompt_file')):
            owner[key] = str(ROOT / owner[key])
        (root / 'config.yaml').write_text(yaml.safe_dump(config))
        env = {k: v for k, v in os.environ.items() if not k.startswith('CHAT_AI_')}
        env.update(CHAT_AI_CONFIG=str(root / 'config.yaml'), PYTHONDONTWRITEBYTECODE='1')
        return subprocess.call([sys.executable, '-m', 'unittest', '-v',
                                *(f'tests.{module}' for module in MODULES)], cwd=ROOT, env=env)


if __name__ == '__main__':
    raise SystemExit(main())
