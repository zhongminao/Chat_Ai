"""Run one disposable Bash command in the deployed gVisor sandbox."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from agent.enterprise.sandbox import Sandbox
from agent.enterprise.settings import load_sandbox


def smoke(config_path):
    config = json.loads(Path(config_path).read_text())
    # OIDC settings and the proxy secret belong to the separate HTTPS probe.
    settings = load_sandbox(config['enterprise'].get('sandbox'))
    if settings is None:
        raise SystemExit('Enterprise gVisor smoke requires sandbox configuration')
    with TemporaryDirectory(prefix='enterprise-smoke-') as directory:
        sandbox = Sandbox(settings, uuid4().hex, directory)
        try:
            result = sandbox.call('bash', {'command': 'id -u; uname -r; pwd', 'wait_for_exit': True}, None)
            lines = result.text.splitlines()
            if (result.execution is None or result.execution['exit_code'] != 0 or len(lines) != 3
                    or lines[0] != '65532' or 'gvisor' not in lines[1] or lines[2] != '/workspace'):
                raise SystemExit('Enterprise gVisor smoke failed')
        finally:
            sandbox.close()
    print('PASS: enterprise gVisor Bash')


if __name__ == '__main__':
    smoke(sys.argv[1])
