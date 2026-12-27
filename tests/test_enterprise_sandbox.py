import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent.core.cancellation import CancellationToken, ExecutionContext, RunCancelled
from agent.enterprise import artifacts, runner, sandbox
from agent.enterprise.settings import SandboxSettings, load_sandbox
from agent.tools.router import ToolRouter


IMAGE = 'local.example/sandbox@sha256:' + 'a' * 64


class FakeSandbox(sandbox.Sandbox):
    def __init__(self, directory):
        super().__init__(SandboxSettings(IMAGE, '/test/broker'), 'a' * 32, directory)
        self.exists = False
        self.pod_uid = 'fixed-uid'
        self.artifact_reply = b'\x00'
        self.calls = []

    def _kubectl(self, verb, *args, **options):
        self.calls.append((verb, args, options))
        if verb == 'create':
            self.exists = True
            return b'fixed-uid'
        if verb == 'get' and self.exists:
            return json.dumps({'metadata': {'uid': self.pod_uid}, 'status': {'phase': 'Running',
               'containerStatuses': [{'name': 'runner', 'ready': True, 'restartCount': 0}]}}).encode()
        if verb == 'exec':
            if args[-2] == 'export-artifact':
                return self.artifact_reply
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

    def test_runner_reads_only_bounded_ordinary_workspace_files(self):
        with TemporaryDirectory() as directory:
            outer = Path(directory)
            root = outer / 'workspace'
            nested = root / 'nested'
            nested.mkdir(parents=True)
            data = b'\x00\xff\r\n'
            (nested / '报告 #?.bin').write_bytes(data)
            (outer / 'outside').write_text('not a workspace file')
            (root / 'dir-link').symlink_to(nested, target_is_directory=True)
            (root / 'file-link').symlink_to(nested / '报告 #?.bin')
            (root / 'outside-link').symlink_to(outer / 'outside')
            os.link(outer / 'outside', root / 'hard-link')
            os.mkfifo(root / 'fifo')
            self.assertEqual(artifacts.read_artifact(root, '/workspace/nested/报告 #?.bin'), data)
            for name in ('dir-link/报告 #?.bin', 'file-link', 'outside-link', 'hard-link', 'fifo', 'nested'):
                with self.subTest(name=name), self.assertRaises(OSError):
                    artifacts.read_artifact(root, name)
            for name in ('../outside', '/etc/passwd', '/workspace/../outside', 'nested//x', 'nested/./x',
                         'nested\\x', 'line\nbreak', '/workspace/', 'x'*256, '字'*86, 'a/'*600 + 'b'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    artifacts.read_artifact(root, name)
            large = root / 'large'
            with large.open('wb') as stream:
                stream.truncate(artifacts.MAX_FILE_BYTES)
            self.assertEqual(len(artifacts.read_artifact(root, 'large')), artifacts.MAX_FILE_BYTES)
            with large.open('ab') as stream:
                stream.write(b'x')
            with self.assertRaises(artifacts.ArtifactTooLarge):
                artifacts.read_artifact(root, 'large')
            # Simulate growth between fstat and the bounded read.
            from types import SimpleNamespace
            with patch.object(artifacts.os, 'fstat', return_value=SimpleNamespace(
                    st_mode=large.stat().st_mode, st_nlink=1, st_size=1)):
                with self.assertRaises(artifacts.ArtifactTooLarge):
                    artifacts.read_artifact(root, 'large')

    def test_export_uses_only_the_pinned_pod_and_checks_again_after_exec(self):
        with TemporaryDirectory() as directory:
            broker = FakeSandbox(directory)
            with self.assertRaises(FileNotFoundError):
                broker.export_artifact('/workspace/a.html')
            self.assertEqual(broker.calls, [])
            self.assertFalse(broker.marker.exists())
            broker.prepare()
            broker.calls.clear()
            with patch.object(broker, 'prepare', side_effect=AssertionError('must not prepare')):
                broker.artifact_reply = b'\x00<html>'
                self.assertEqual(broker.export_artifact('/workspace/a.html'), b'<html>')
                self.assertEqual([verb for verb, *_ in broker.calls], ['get', 'exec', 'get'])
                _, argv, options = broker.calls[1]
                self.assertEqual(argv, (broker.name, '-c', 'runner', '--', *sandbox.RUNNER, 'export-artifact', 'a.html'))
                self.assertEqual(options['output_limit'], artifacts.MAX_FILE_BYTES + 1)
                for reply in (b'', b'\x01', b'\x02unexpected', b'\x00' * (artifacts.MAX_FILE_BYTES + 2)):
                    broker.artifact_reply = reply
                    with self.assertRaises(FileNotFoundError):
                        broker.export_artifact('a.html')
                broker.artifact_reply = b'\x02'
                with self.assertRaises(artifacts.ArtifactTooLarge):
                    broker.export_artifact('a.html')
                original_kubectl = broker._kubectl

                def swap_after_exec(verb, *args, **kwargs):
                    if verb == 'exec':
                        broker.pod_uid = 'replacement-uid'
                        return b'\x00replacement secrets'
                    return original_kubectl(verb, *args, **kwargs)

                with patch.object(broker, '_kubectl', side_effect=swap_after_exec) as kube:
                    with self.assertRaises(FileNotFoundError):
                        broker.export_artifact('a.html')
                    self.assertEqual([call.args[0] for call in kube.call_args_list], ['get', 'exec', 'get'])
                broker.calls.clear()
                with self.assertRaises(FileNotFoundError):
                    broker.export_artifact('a.html')
                self.assertEqual([verb for verb, *_ in broker.calls], ['get'])

    def test_pipes_bound_output_and_honor_cancellation(self):
        import sys
        cmd = [sys.executable, '-c']
        payload = b'x' * 8193
        self.assertEqual(sandbox.exchange([*cmd, 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())'],
                                          payload, 2), payload)
        with self.assertRaisesRegex(sandbox.SandboxUnavailable, 'size limit'):
            sandbox.exchange([*cmd, 'print("x" * 200_000)'], b'', 2)
        self.assertEqual(len(sandbox.exchange([*cmd, 'print("x" * 200_000)'], b'', 2, output_limit=200_001)), 200_001)
        with self.assertRaisesRegex(sandbox.SandboxUnavailable, 'size limit'):
            sandbox.exchange([*cmd, 'print("x" * 200_000)'], b'', 2, output_limit=200_000)
        cancellation = CancellationToken()
        cancellation.cancel()
        with self.assertRaises(RunCancelled):
            sandbox.exchange([*cmd, 'import time; time.sleep(30)'], b'', 2, ExecutionContext(cancellation))
