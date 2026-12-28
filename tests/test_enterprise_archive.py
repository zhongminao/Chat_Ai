"""The enterprise source archive omits Skill code and machine-local Skill data."""
from io import BytesIO
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from unittest import TestCase


ARCHIVE = Path(__file__).resolve().parents[1] / 'deploy/enterprise/archive.sh'


class EnterpriseArchiveTests(TestCase):
    def test_excludes_skill_sources_and_index_but_keeps_enterprise_components(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        keep = {'agent/tools/router.py', 'prompts/main_agent.md', 'deploy/enterprise/oidc/gateway.py',
                'deploy/enterprise/runner/code-map.py', 'agent/workflows/web_search/nodes.py',
                'services/bge_reranker/server.py', 'services/bge_reranker/README.md'}
        omit = {'prompts/memory.md', 'agent/workflows/skill_search/index.py', 'skills/tools/SKILL.md',
                'agent/skills/tools/guide.md', 'agent/example/SKILL.md', 'agent/skill_index.sqlite3-wal',
                'storage/skill_index.sqlite3', 'local/config.yaml', 'deploy/enterprise/private/providers.json',
                'services/bge_embedding/server.py', 'services/bge_reranker/private-weights.safetensors'}
        for name in keep | omit:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('synthetic fixture')
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'add', '-f', '.'], check=True)
        tree = subprocess.check_output(['git', '-C', str(root), 'write-tree'], text=True).strip()
        archive = subprocess.check_output(['bash', str(ARCHIVE), str(root), tree])
        with tarfile.open(fileobj=BytesIO(archive)) as tar:
            self.assertEqual({item.name for item in tar if item.isfile()}, keep)
