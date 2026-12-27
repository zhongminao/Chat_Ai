"""Trusted Web-side broker; no sandbox files are mounted in this process."""
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
from threading import RLock
from time import monotonic

from ..core.cancellation import RunCancelled
from ..tools.result import ToolResult
from .artifacts import ArtifactTooLarge, MAX_FILE_BYTES, artifact_parts

NAMESPACE = 'chat-ai-exec'
RUNTIME = 'chat-ai-runsc'
CODE_MAP = 'chat-ai-runner'
WORKSPACE = '/workspace'
LIMIT = 128 * 1024
ID = re.compile(r'[a-f0-9]{32}\Z')
RUNNER = ['python3', '-B', '-P', '-m', 'agent.enterprise.runner']
CODE_FILES = ('agent/__init__.py', 'agent/core/__init__.py', 'agent/core/cancellation.py',
              'agent/tools/__init__.py', 'agent/tools/_pty_child.py', 'agent/tools/executor.py',
              'agent/tools/processes.py', 'agent/tools/result.py', 'agent/tools/spill.py', 'agent/tools/terminal.py',
              'agent/enterprise/__init__.py', 'agent/enterprise/artifacts.py', 'agent/enterprise/runner.py')


class SandboxUnavailable(RuntimeError):
    pass


def pod(name, image):
    return {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': name, 'namespace': NAMESPACE,
            'labels': {'app': 'chat-ai-runner'}}, 'spec': {
        'runtimeClassName': RUNTIME, 'restartPolicy': 'Never', 'automountServiceAccountToken': False,
        'enableServiceLinks': False, 'terminationGracePeriodSeconds': 1, 'activeDeadlineSeconds': 28800,
        'securityContext': {'runAsUser': 65532, 'runAsGroup': 65532, 'fsGroup': 65532,
                            'runAsNonRoot': True, 'seccompProfile': {'type': 'RuntimeDefault'}},
        'volumes': [
            {'name': 'workspace', 'emptyDir': {'sizeLimit': '128Mi'}},
            {'name': 'tmp', 'emptyDir': {'sizeLimit': '32Mi'}},
            {'name': 'code', 'configMap': {'name': CODE_MAP, 'items': [
                {'key': f.replace('/', '--'), 'path': f} for f in CODE_FILES]}},
        ], 'containers': [{'name': 'runner', 'image': image, 'imagePullPolicy': 'Never', 'workingDir': WORKSPACE,
            'command': [*RUNNER, 'serve'],
            'env': [{'name': 'HOME', 'value': WORKSPACE}, {'name': 'PYTHONPATH', 'value': '/opt/chat-ai'}],
            'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                                'capabilities': {'drop': ['ALL']}},
            'resources': {'requests': {'cpu': '50m', 'memory': '64Mi', 'ephemeral-storage': '20Mi'},
                          'limits': {'cpu': '1', 'memory': '256Mi', 'ephemeral-storage': '180Mi'}},
            'volumeMounts': [{'name': 'workspace', 'mountPath': WORKSPACE}, {'name': 'tmp', 'mountPath': '/tmp'},
                             {'name': 'code', 'mountPath': '/opt/chat-ai', 'readOnly': True}],
            'readinessProbe': {'exec': {'command': [*RUNNER, 'ready']}, 'periodSeconds': 2, 'timeoutSeconds': 2},
        }]}}


def exchange(argv, data, timeout, context=None, *, output_limit=LIMIT):
    """Bound pipe bytes/time even if the untrusted Pod produces garbage."""
    deadline = monotonic() + timeout
    output = bytearray()
    # Do not inherit production or proxy environment into kubectl subprocesses.
    with subprocess.Popen(argv, env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as mux:
                if data:
                    os.set_blocking(proc.stdin.fileno(), False)
                    mux.register(proc.stdin, selectors.EVENT_WRITE)
                else:
                    proc.stdin.close()
                mux.register(proc.stdout, selectors.EVENT_READ)
                while mux.get_map():
                    if context:
                        context.cancellation.raise_if_cancelled()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise SandboxUnavailable('sandbox request timed out')
                    for key, event in mux.select(min(remaining, .1)):
                        if event == selectors.EVENT_WRITE:
                            try:
                                data = data[os.write(key.fd, data[:8192]):]
                            except BrokenPipeError:
                                data = b''
                            if not data:
                                mux.unregister(key.fileobj)
                                proc.stdin.close()
                        else:
                            part = os.read(key.fd, 8192)
                            if not part:
                                mux.unregister(key.fileobj)
                            if len(output) + len(part) > output_limit:
                                raise SandboxUnavailable('sandbox reply exceeded its size limit')
                            output.extend(part)
            if proc.wait(timeout=max(.1, deadline - monotonic())) != 0:
                raise SandboxUnavailable('K3s sandbox command failed')
        finally:
            if proc.poll() is None:
                proc.kill()
    return bytes(output)


class Sandbox:
    def __init__(self, settings, session_id, directory):
        if not ID.fullmatch(session_id):
            raise ValueError('invalid sandbox session identifier')
        self.settings = settings
        self.name = f'agent-{session_id}'
        self.marker = Path(directory) / '.enterprise-sandbox'
        self.lock = RLock()
        self.closed = False
        # Never attach a restarted app to jobs from its previous lifetime.
        self.interrupted = self.marker.exists()
        self.uid = None
        self.background_handles = {}

    def _kubectl(self, *args, data=b'', timeout=8, context=None, output_limit=LIMIT):
        return exchange([self.settings.k3s, 'kubectl', '--kubeconfig', self.settings.kubeconfig,
                         '-n', NAMESPACE, '--cache-dir=/tmp/chat-ai-kube-cache', *args], data, timeout, context,
                        output_limit=output_limit)

    def _get(self):
        reply = self._kubectl('get', 'pod', self.name, '--ignore-not-found', '-o', 'json')
        return json.loads(reply) if reply else None

    def _delete(self, uid):
        # Use trusted control-plane identity, never a name supplied by the runner.
        current = self._get()
        if current and current['metadata']['uid'] == uid:
            self._kubectl('delete', 'pod', self.name, '--ignore-not-found', '--wait=false')

    def _current(self):
        data = self._get()
        return (data and data['metadata']['uid'] == self.uid and not data['metadata'].get('deletionTimestamp')
                and data.get('status', {}).get('phase') == 'Running'
                and any(state.get('name') == 'runner' and state.get('ready') and state.get('restartCount') == 0
                        for state in data['status'].get('containerStatuses', [])))

    def retire_orphan(self):
        """At Web startup, remove only the Pod belonging to this retired guest session."""
        if not self.marker.is_file():
            return
        if current := self._get():
            meta = current['metadata']
            if (meta.get('name') != self.name or meta.get('namespace') != NAMESPACE
                    or meta.get('labels', {}).get('app') != 'chat-ai-runner'
                    or current.get('spec', {}).get('runtimeClassName') != RUNTIME):
                raise SandboxUnavailable('Unexpected Pod identity during guest cleanup')
            if not meta.get('deletionTimestamp'):
                self._delete(meta['uid'])
            if self._get():
                raise SandboxUnavailable('Guest Pod is still terminating')

    def prepare(self):
        """Pin the first Pod UID for the entire lifetime; do not recreate on loss."""
        with self.lock:
            if self.closed or self.interrupted:
                raise SandboxUnavailable('session sandbox was interrupted; start a new conversation')
            if self.uid is not None:
                if not self._current():
                    self.interrupted = True
                    raise SandboxUnavailable('session sandbox was interrupted; start a new conversation')
                return
            # Fence crashes during create as well. The Web-owned marker is not mounted in the Pod.
            try:
                with self.marker.open('x') as stream:
                    stream.write('allocated\n')
            except FileExistsError as exc:
                self.interrupted = True
                raise SandboxUnavailable('session sandbox already allocated; start a new conversation') from exc
            try:
                uid = self._kubectl('create', '-f', '-', '-o', 'jsonpath={.metadata.uid}',
                                    data=json.dumps(pod(self.name, self.settings.image)).encode()).decode()
                if not uid:
                    raise SandboxUnavailable('K3s returned no Pod identity')
                self.uid = uid
                self._kubectl('wait', '--for=condition=Ready', 'pod/' + self.name, '--timeout=40s', timeout=45)
            except Exception:
                self.interrupted = True
                if self.uid:
                    try:
                        self._delete(self.uid)
                    except Exception:
                        pass
                raise

    def _rpc(self, tool, args, *, context=None, timeout=10):
        payload = json.dumps({'tool': tool, 'args': args}, ensure_ascii=False).encode() + b'\n'
        if len(payload) > LIMIT:
            raise ValueError('sandbox request exceeds 128 KiB')
        if context:
            context.cancellation.raise_if_cancelled()
        self.prepare()
        try:
            reply = self._kubectl('exec', '-i', self.name, '-c', 'runner', '--', *RUNNER, 'rpc',
                                  data=payload, timeout=timeout, context=context)
            value = json.loads(reply)
            if not isinstance(value, dict):
                raise ValueError('invalid sandbox reply')
            return value
        except (RunCancelled, SandboxUnavailable, OSError, ValueError, subprocess.TimeoutExpired):
            # A disconnected RPC may have already executed a command. Retire the Pod,
            # do not resend it or allow an untracked process to continue by design.
            self.close()
            raise

    def import_attachment(self, name, data):
        if not re.fullmatch(r'[a-f0-9]{32}\.[a-z0-9]{1,12}', name) or not 0 < len(data) <= MAX_FILE_BYTES:
            raise ValueError('invalid sandbox attachment')
        # Fixed code and opaque filename; stdin bytes are never interpreted as a command.
        script = """
import os, sys, uuid
root = '/workspace/.uploads'
try:
    os.mkdir(root, 0o700)
except FileExistsError:
    pass
fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
tmp = uuid.uuid4().hex
try:
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                           0o600, dir_fd=fd), 'wb') as out:
        data = sys.stdin.buffer.read(int(sys.argv[2]) + 1)
        if len(data) != int(sys.argv[2]):
            raise ValueError('incomplete attachment')
        out.write(data)
    os.replace(tmp, sys.argv[1], src_dir_fd=fd, dst_dir_fd=fd)
finally:
    try:
        os.unlink(tmp, dir_fd=fd)
    except FileNotFoundError:
        pass
    os.close(fd)
"""
        with self.lock:
            try:
                self.prepare()
                self._kubectl('exec', '-i', self.name, '-c', 'runner', '--', 'python3', '-I', '-B', '-c',
                              script, name, str(len(data)), data=data, timeout=15)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SandboxUnavailable('attachment transfer failed') from exc
        return f'{WORKSPACE}/.uploads/{name}'

    def export_artifact(self, path):
        path = '/'.join(artifact_parts(path))
        if not self.lock.acquire(blocking=False):
            raise FileNotFoundError
        try:
            if not self.uid or self.closed or self.interrupted or not self._current():
                raise FileNotFoundError
            reply = self._kubectl('exec', self.name, '-c', 'runner', '--', *RUNNER, 'export-artifact', path,
                                  timeout=15, output_limit=MAX_FILE_BYTES + 1)
            # exec addresses Pods by name. Discard bytes if that name's UID changed during the read.
            if not self._current():
                raise FileNotFoundError
        except (OSError, ValueError, KeyError, TypeError, SandboxUnavailable, subprocess.TimeoutExpired) as exc:
            raise FileNotFoundError from exc
        finally:
            self.lock.release()
        if reply == b'\x02':
            raise ArtifactTooLarge
        if not reply.startswith(b'\x00') or len(reply) > MAX_FILE_BYTES + 1:
            raise FileNotFoundError
        return reply[1:]

    def call(self, name, arguments, context):
        try:
            reply = self._rpc(name, arguments, context=context, timeout=310 if name in {'bash', 'write_stdin'} else 20)
        except SandboxUnavailable:
            identifier = arguments.get('session_id')
            if name == 'write_stdin' and isinstance(identifier, str) and identifier in self.background_handles:
                return ToolResult('Sandbox was interrupted; process will not be replayed.', execution={
                    'status': 'error', 'session_id': identifier, 'exit_code': None, 'tty': self.background_handles[identifier],
                })
            raise
        text, details = reply.get('text'), reply.get('execution')
        if not isinstance(text, str) or details is not None and not isinstance(details, dict):
            self.close()
            raise SandboxUnavailable('invalid sandbox result')
        # Treat runner data as untrusted, even though it comes over the API server.
        if details is not None:
            identifier, status, code = details.get('session_id'), details.get('status'), details.get('exit_code')
            if (not isinstance(identifier, str) or not ID.fullmatch(identifier) or
                    status not in ('running', 'exited', 'cancelled', 'error') or
                    (code is not None and type(code) is not int) or type(details.get('tty')) is not bool):
                self.close()
                raise SandboxUnavailable('invalid sandbox process status')
            if status == 'running':
                self.background_handles[identifier] = details['tty']
                if len(self.background_handles) > 64:
                    self.background_handles.pop(next(iter(self.background_handles)))
            else:
                self.background_handles.pop(identifier, None)
            details = {key: details[key] for key in ('session_id', 'status', 'exit_code', 'tty',
                       'omitted_output_bytes', 'stdin_note') if key in details}
        if context and context.on_process and details and isinstance(reply.get('events'), list):
            for event in reply['events'][:2]:
                if isinstance(event, dict) and event.get('sessionId') == details['session_id']:
                    context.on_process({key: event[key] for key in ('pid', 'pgid', 'exitCode', 'reason', 'sessionId', 'tty')
                                        if key in event and type(event[key]) in (str, int, bool, type(None))})
        return ToolResult(text, execution=details)

    def snapshot(self):
        try:
            if not self.uid or self.closed or self.interrupted:
                return []
            rows = self._rpc('snapshot', {}).get('processes', [])
            return [row for row in rows if isinstance(row, dict) and isinstance(row.get('id'), str)
                    and ID.fullmatch(row['id'])][:64] if isinstance(rows, list) else []
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            return []

    def terminate(self, session_id):
        if not self.uid or self.closed or self.interrupted or not ID.fullmatch(session_id):
            return False
        try:
            return self._rpc('terminate', {'session_id': session_id}).get('stopped') is True
        except SandboxUnavailable:
            return False

    def close(self):
        with self.lock:
            self.closed = True
            if self.uid:
                try:
                    self._delete(self.uid)
                    self.uid = None
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                    # Keep UID for a later cleanup retry; never try a local execution.
                    pass
