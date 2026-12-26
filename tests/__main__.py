"""Run unittest with disposable storage and a synthetic model catalog."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml


def main():
    root = Path(__file__).resolve().parents[1]
    config = yaml.safe_load((root / 'config.example.yaml').read_text())
    for section, key in ((config, 'system_prompt_file'), (config, 'child_system_prompt_file'),
                         (config['context'], 'prompt_file')):
        section[key] = str(root / section[key])
    config['spill'] = {'max_line_chars': 3000}
    config.update(approval={'mode': 'full_access'}, providers_file=str(root / 'tests/fixtures/providers.yaml'),
                  skill_search={'embed_url': '', 'rerank_url': ''})
    for name in list(os.environ):
        if name.startswith('CHAT_AI_') and not name.startswith('CHAT_AI_TEST_'):
            del os.environ[name]
    if len(sys.argv) == 1:
        sys.argv.extend(('discover', '-s', 'tests', '-v'))
    with TemporaryDirectory(prefix='chat-ai-test-') as directory:
        path = Path(directory) / 'config.yaml'
        path.write_text(yaml.safe_dump(config))
        os.environ['CHAT_AI_CONFIG'] = str(path)
        return unittest.main(module=None, exit=False).result.wasSuccessful()


if __name__ == '__main__':
    raise SystemExit(0 if main() else 1)
