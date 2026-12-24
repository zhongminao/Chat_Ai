"""Emit the trusted runner modules as a Kubernetes ConfigMap; run at repo root."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from agent.enterprise.sandbox import CODE_FILES, CODE_MAP, NAMESPACE

print(json.dumps({'apiVersion': 'v1', 'kind': 'ConfigMap',
                  'metadata': {'name': CODE_MAP, 'namespace': NAMESPACE},
                  'data': {name.replace('/', '--'): Path(name).read_text() for name in CODE_FILES}}))
