import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent.core.cancellation import CancellationToken, ExecutionContext, RunCancelled
from agent.enterprise import runner, sandbox
from agent.enterprise.settings import SandboxSettings, load_sandbox
from agent.tools.router import ToolRouter


IMAGE = 'local.example/sandbox@sha256:' + 'a' * 64


class FakeSandbox(sandbox.Sandbox):
    def __init__(self, directory):
        super().__init__(SandboxSettings(IMAGE, '/test/broker'), 'a' * 32, directory)
        self.exists = False
        self.calls = []

    def _kubectl(self, verb, *args, **options):
        self.calls.append((verb, args, options))
        if verb == 'create':
            self.exists = True
            return b'fixed-uid'
        if verb == 'get' and self.exists:
            return json.dumps({'metadata': {'uid': 'fixed-uid'}, 'status': {'phase': 'Running',
               'containerStatuses': [{'ready': True, 'restartCount': 0}]}}).encode()
        if verb == 'exec':
            name = json.loads(options['data'])['tool']
            if name == 'bash':
                return json.dumps({'text': 'started', 'execution': {'status': 'running', 'session_id': 'b' * 32,
                                   'exit_code': None, 'tty': True}}).encode()
            return b'{"text":"sandbox file result"}'
        return b''


class SandboxTests(TestCase):
    def test_manifest_and_pinned_image(self):
        spec = sandbox.pod('agent-' + 'a' * 32, IMAGE)['spec']
        self.assertEqual(spec['runtimeClassName'], sandbox.RUNTIME)
        self.assertFalse(spec['automountServiceAccountToken'])
        self.assertFalse(spec['enableServiceLinks'])
        self.assertNotIn('hostNetwork', spec)
        self.assertEqual(spec['securityContext']['runAsUser'], 65532)
        self.assertEqual({key for volume in spec['volumes'] for key in volume}, {'name', 'configMap', 'emptyDir'})
        self.assertTrue(spec['containers'][0]['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(spec['containers'][0]['imagePullPolicy'], 'Never')
        with self.assertRaisesRegex(ValueError, 'pinned'):
            load_sandbox({'image': 'python:latest', 'kubeconfig': '/test/broker'})

    def test_runtime_pins_uid_and_does_not_retry_after_loss(self):
        with TemporaryDirectory() as directory:
            broker = FakeSandbox(directory)
            broker.prepare()
            self.assertEqual(broker.call('bash', {'command': 'echo ok'}, None).execution['status'], 'running')
            broker.exists = False
            result = broker.call('write_stdin', {'session_id': 'b' * 32, 'chars': ''}, None)
            self.assertEqual(result.execution['status'], 'error')
            with self.assertRaisesRegex(sandbox.SandboxUnavailable, 'interrupted'):
                broker.call('bash', {'command': 'never replay'}, None)
            with self.assertRaisesRegex(sandbox.SandboxUnavailable, 'interrupted'):
                FakeSandbox(directory).prepare()
            self.assertEqual([verb for verb, *_ in broker.calls].count('create'), 1)

    def test_only_sandbox_tools_can_access_paths_and_arguments_are_data(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            broker = FakeSandbox(root)
            tools = ToolRouter(root, sandbox=broker, processes=broker)
            self.assertEqual({schema['function']['name'] for schema in tools.schemas}, runner.TOOL_NAMES)
            argument = "/workspace/quote'; should-not-execute"
            self.assertEqual(tools.call('write_file', {'path': argument, 'content': 'sample'}).text,
                             'sandbox file result')
            _, argv, options = broker.calls[-1]
            self.assertNotIn(argument, argv)
            self.assertEqual(json.loads(options['data'])['args']['path'], argument)
            self.assertEqual(list(root.iterdir()), [root / '.enterprise-sandbox'])
            self.assertIn('不可用', tools.call('enable_mcp', {'url': 'http://ignored'}))
            with patch.object(runner, 'WORKSPACE', root):
                with self.assertRaisesRegex(ValueError, 'inside /workspace'):
                    runner.file_arguments('read_file', {'path': '/etc/passwd'})
                self.assertEqual(runner.file_arguments('write_file', {'path': 'file'})['path'], str(root / 'file'))

    def test_pipes_bound_output_and_honor_cancellation(self):
        import sys
        cmd = [sys.executable, '-c']
        payload = b'x' * 8193
        self.assertEqual(sandbox.exchange([*cmd, 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())'],
                                          payload, 2), payload)
        with self.assertRaisesRegex(sandbox.SandboxUnavailable, 'size limit'):
            sandbox.exchange([*cmd, 'print("x" * 200_000)'], b'', 2)
        cancellation = CancellationToken()
        cancellation.cancel()
        with self.assertRaises(RunCancelled):
            sandbox.exchange([*cmd, 'import time; time.sleep(30)'], b'', 2, ExecutionContext(cancellation))
