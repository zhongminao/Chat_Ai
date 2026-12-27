"""Private in-Pod RPC for the existing Unix process and file tools (stdlib only)."""
import json
import os
from pathlib import Path
import socket
from threading import BoundedSemaphore
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
import stat
import sys

from ..core.cancellation import CancellationToken, ExecutionContext
from ..tools.executor import execute
from ..tools.processes import ProcessSessions
from ..tools.result import normalize_result
from .artifacts import ArtifactTooLarge, read_artifact

WORKSPACE = Path('/workspace')
ADDRESS = '/tmp/chat-ai-runner.sock'
LIMIT = 128 * 1024
FILE_TOOLS = frozenset({'read_file', 'write_file', 'edit_file'})
TOOL_NAMES = FILE_TOOLS | {'bash', 'write_stdin'}


def file_arguments(name, args):
    path = (WORKSPACE / args['path']).resolve()
    if path == WORKSPACE or not path.is_relative_to(WORKSPACE):
        raise ValueError('path must be inside /workspace')
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4 * 1024 * 1024:
            raise ValueError('only regular UTF-8 files up to 4 MiB are supported')
    if name == 'read_file' and not 1 <= args.get('limit', 50) <= 200:
        raise ValueError('limit must be between 1 and 200')
    return {**args, 'path': str(path)}


class Runner(ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self):
        self.cancellation = CancellationToken()
        self.slots = BoundedSemaphore(8)
        self.processes = ProcessSessions(WORKSPACE)
        super().__init__(ADDRESS, Handler)
        os.chmod(ADDRESS, 0o600)

    def dispatch(self, request):
        name, args = request['tool'], request['args']
        if name == 'snapshot':
            return {'processes': self.processes.snapshot()}
        if name == 'terminate':
            return {'stopped': self.processes.terminate(args['session_id'])}
        if name not in TOOL_NAMES or not isinstance(args, dict):
            raise ValueError('unsupported tool')
        events = []
        def on_process(event):
            # Only events already observed in this RPC belong to this reply.
            if len(events) < 2:
                events.append(event)
        context = ExecutionContext(self.cancellation, on_process if name == 'bash' else None)
        if name in FILE_TOOLS:
            args = file_arguments(name, args)
        if name == 'read_file':
            args = {**args, 'max_line_chars': 3000}
        if not self.slots.acquire(blocking=False):
            raise ValueError('sandbox tool concurrency limit reached')
        try:
            result = normalize_result(execute(WORKSPACE, name, args, context, processes=self.processes))
        finally:
            self.slots.release()
        text = result.text.encode('utf-8', errors='replace')
        if len(text) > 65536:
            text = text[:65536] + b'\n[output truncated in sandbox]'
        return {'text': text.decode('utf-8', errors='replace'), 'execution': result.execution, 'events': list(events)}


class Handler(StreamRequestHandler):
    def handle(self):
        try:
            raw = self.rfile.readline(LIMIT + 1)
            if not raw:
                return
            if len(raw) > LIMIT:
                raise ValueError('request too large')
            reply = self.server.dispatch(json.loads(raw))
            payload = encode(reply)
        except Exception as exc:
            payload = encode({'text': f'[tool error] {str(exc)[:500]}'})
        try:
            self.wfile.write(payload)
        except BrokenPipeError:
            pass


def encode(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) + 1 > LIMIT:
        raise ValueError('response too large')
    return raw + b'\n'


def client(ready):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(ADDRESS)
        if ready:
            return
        data = sys.stdin.buffer.readline(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError('request too large')
        connection.sendall(data)
        with connection.makefile('rb') as stream:
            response = stream.readline(LIMIT + 1)
        if not response or len(response) > LIMIT:
            raise ValueError('runner response missing or oversized')
        sys.stdout.buffer.write(response)


def export_artifact(path):
    try:
        data = read_artifact(WORKSPACE, path)
    except ArtifactTooLarge:
        sys.stdout.buffer.write(b'\x02')
    except (OSError, ValueError):
        sys.stdout.buffer.write(b'\x01')
    else:
        sys.stdout.buffer.write(b'\x00')
        sys.stdout.buffer.write(data)


if __name__ == '__main__':
    mode = sys.argv[1]
    if mode == 'serve':
        if os.geteuid() != 65532 or not os.uname().release.endswith('-gvisor'):
            raise SystemExit('runner requires non-root gVisor')
        # This emptyDir is private to one Pod; a container restart is not reused by the broker.
        Path(ADDRESS).unlink(missing_ok=True)
        with Runner() as runner:
            runner.serve_forever()
    elif mode in {'ready', 'rpc'}:
        client(mode == 'ready')
    elif mode == 'export-artifact':
        export_artifact(sys.argv[2])
    else:
        raise SystemExit('unknown runner mode')
