"""Real broker→K3s→gVisor smoke. Execute only in the isolated pilot VM."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import sys

from agent.enterprise.sandbox import Sandbox, SandboxUnavailable
from agent.enterprise.settings import load_sandbox


def call(broker, tool, **kwargs):
    return broker.call(tool, kwargs, None)


def smoke(image, kubeconfig):
    settings = load_sandbox({'image': image, 'kubeconfig': kubeconfig})
    with TemporaryDirectory(prefix='chat-ai-runner-smoke-') as tmp:
        root = Path(tmp)
        (root / 'a').mkdir()
        (root / 'b').mkdir()
        a, b = (Sandbox(settings, uuid4().hex, root / name) for name in ('a', 'b'))
        try:
            a.prepare()
            b.prepare()
            assert a.uid != b.uid
            assert 'wrote' in call(a, 'write_file', path='marker.txt', content='A only\n').text
            assert 'A only' in call(a, 'read_file', path='marker.txt').text
            assert 'edited' in call(a, 'edit_file', path='marker.txt', old='A only', new='A updated').text
            assert 'A updated' in call(a, 'bash', command='cat marker.txt', wait_for_exit=True).text
            missing = call(b, 'read_file', path='marker.txt').text
            assert 'A ' not in missing and '[tool error]' in missing
            assert 'inside /workspace' in call(a, 'write_file', path='/elsewhere', content='x').text
            check = call(a, 'bash', command='test "$(id -u)" = 65532 && uname -r && test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token', wait_for_exit=True)
            assert check.execution['exit_code'] == 0 and '-gvisor' in check.text, check
            p = call(a, 'bash', command='test -t 0 && test -t 1 || exit 18; printf "PTY_READY\\n"; read -r x; stty size; printf "got:%s\\n" "$x"; exit 7', tty=True, rows=23, cols=81, yield_time=.3)
            assert p.execution['status'] == 'running', p
            process = p.execution['session_id']
            assert any(item['id'] == process for item in a.snapshot())
            other = call(b, 'write_stdin', session_id=process, chars='', yield_time=.25)
            assert 'unknown Bash session' in other.text, other
            result = call(a, 'write_stdin', session_id=process, chars='hi\n', rows=31, cols=90, yield_time=2)
            assert '31 90' in result.text and 'got:hi' in result.text and result.execution['exit_code'] == 7, result
            p = call(a, 'bash', command='printf "WAITING\\n"; sleep 60', tty=True, yield_time=.3)
            result = call(a, 'write_stdin', session_id=p.execution['session_id'], chars='\x03', yield_time=2)
            assert result.execution['status'] == 'exited' and result.execution['exit_code'] != 0, result
            p = call(a, 'bash', command='sleep 60', yield_time=.3)
            a._kubectl('delete', 'pod', a.name, '--timeout=15s', timeout=20)
            result = call(a, 'write_stdin', session_id=p.execution['session_id'], chars='', yield_time=.25)
            assert result.execution['status'] == 'error' and 'interrupted' in result.text
            try:
                call(a, 'bash', command='should not run')
            except SandboxUnavailable:
                pass
            else:
                raise AssertionError('lost Pod was recreated')
            print('PASS: gVisor UID, isolated workspaces, file tools, PTY resize, Ctrl+C, exit code, cross-session rejection and Pod loss')
        finally:
            a.close()
            b.close()


if __name__ == '__main__':
    smoke(*sys.argv[1:])
