"""The deploy-time sandbox probe has no dependency on Web/OIDC secrets."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent.tools.result import ToolResult
from deploy.enterprise.runner import release_smoke


class ReleaseSmokeTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'config.json'
        self.config = {'sandbox': {'image': 'example/python@sha256:' + 'a' * 64, 'kubeconfig': '/test/broker'}}
        self.enterContext(patch.dict(os.environ, clear=True))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.broker = self.enterContext(patch.object(release_smoke, 'Sandbox'))

    def write_config(self, enterprise):
        self.path.write_text(json.dumps({'enterprise': enterprise}))

    def test_calls_real_probe_contract_without_proxy_secret(self):
        self.write_config(self.config)
        instance = self.broker.return_value
        instance.call.return_value = ToolResult('65532\n5.15.0-gvisor\n/workspace\n', execution={'exit_code': 0})
        release_smoke.smoke(self.path)
        self.assertEqual(self.broker.call_args.args[0].kubeconfig, '/test/broker')
        instance.call.assert_called_once_with('bash', {'command': 'id -u; uname -r; pwd', 'wait_for_exit': True}, None)
        instance.close.assert_called_once_with()
        self.assertIn('PASS: enterprise gVisor Bash', self.output.getvalue())

    def test_refuses_missing_sandbox_settings(self):
        self.write_config({})
        with self.assertRaisesRegex(SystemExit, 'requires sandbox configuration'):
            release_smoke.smoke(self.path)
        self.broker.assert_not_called()

    def test_wrong_kernel_or_failed_command_still_fail_and_close(self):
        self.write_config(self.config)
        instance = self.broker.return_value
        for kernel, code in [('5.15.0-generic', 0), ('5.15.0-gvisor', 1)]:
            with self.subTest(kernel=kernel, code=code):
                instance.reset_mock()
                instance.call.return_value = ToolResult(f'65532\n{kernel}\n/workspace\n', execution={'exit_code': code})
                with self.assertRaisesRegex(SystemExit, 'gVisor smoke failed'):
                    release_smoke.smoke(self.path)
                instance.close.assert_called_once_with()
        self.assertNotIn('PASS', self.output.getvalue())
