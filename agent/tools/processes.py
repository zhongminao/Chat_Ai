"""Session-scoped Bash processes, with bounded incremental I/O."""
import os
import select
import signal
import subprocess
from codecs import getincrementaldecoder
from pathlib import Path
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from ..core.cancellation import ExecutionContext
from .result import ToolResult

DEFAULT_YIELD_MS = 1000
MAX_YIELD_MS = 10000
MAX_INPUT_BYTES = 8192
MAX_OUTPUT_BYTES = 65536
MAX_SESSIONS = 64
PROTECTED_SESSIONS = 8


def _integer(name, value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _terminate(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            try:
                process.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                pass
    process.wait()


class _Process:
    def __init__(self, cwd: Path, command: str, context: ExecutionContext | None):
        self.id = uuid4().hex
        self.condition = Condition()
        self.exchange = Lock()
        self.stop = Event()
        self.output = bytearray()
        self.decoder = getincrementaldecoder('utf-8')(errors='replace')
        self.input = bytearray()
        self.omitted = 0
        self.status = 'running'
        self.finished = False
        self.background = False
        self.drained = False
        self.command = command.strip().splitlines()[0][:240] if command.strip() else ""
        self.last_used = monotonic()
        self.p = subprocess.Popen(['/bin/bash', '--noprofile', '--norc', '-c', command], cwd=cwd,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  start_new_session=True)
        self.emit = context.on_process if context else None
        self.worker = Thread(target=self._run, name=f'bash-{self.p.pid}', daemon=True)
        try:
            self._report('running')
            self.worker.start()
        except BaseException:
            _terminate(self.p)
            self.p.stdin.close()
            self.p.stdout.close()
            raise

    def _report(self, status):
        if self.emit:
            self.emit({'pid': self.p.pid, 'pgid': self.p.pid, 'exitCode': self.p.returncode,
                       'reason': status, 'sessionId': self.id})

    def _append(self, data):
        with self.condition:
            self.output.extend(data)
            excess = len(self.output) - MAX_OUTPUT_BYTES
            if excess > 0:
                self.omitted += excess + len(self.decoder.getstate()[0])
                del self.output[:excess]
                self.decoder.reset()

    def _run(self):
        status = 'error'
        stdout, stdin = self.p.stdout.fileno(), self.p.stdin.fileno()
        try:
            os.set_blocking(stdin, False)
            while True:
                if self.stop.is_set():
                    status = 'cancelled'
                    break
                if stdout is None and self.p.poll() is not None:
                    status = 'exited'
                    break
                with self.condition:
                    writable = self.input and stdin is not None
                poll = select.poll()
                if stdout is not None:
                    poll.register(stdout, select.POLLIN)
                if writable:
                    poll.register(stdin, select.POLLOUT)
                ready = dict(poll.poll(50))
                if stdout in ready:
                    data = os.read(stdout, 16384)
                    if not data:
                        stdout = None
                    else:
                        self._append(data)
                if stdin in ready:
                    with self.condition:
                        try:
                            del self.input[:os.write(stdin, self.input)]
                        except BlockingIOError:
                            pass
                        except BrokenPipeError:
                            stdin = None
        except OSError as exc:
            self._append(f"\n[tool error] Bash I/O: {exc}\n".encode())
        finally:
            try:
                _terminate(self.p)
            finally:
                self.p.stdin.close()
                self.p.stdout.close()
                try:
                    self._report(status)
                finally:
                    with self.condition:
                        self.status = status
                        self.finished = True
                        self.condition.notify_all()

    def read(self, chars: bytes, wait_ms: int, context: ExecutionContext | None):
        end = monotonic() + wait_ms / 1000
        with self.condition:
            already_ended = self.finished
            if not already_ended:
                if len(self.input) + len(chars) > MAX_INPUT_BYTES:
                    raise ValueError('pending stdin is full; poll before sending more')
                self.input.extend(chars)
            while not self.finished:
                if context:
                    context.cancellation.raise_if_cancelled()
                remaining = end - monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(.05, remaining))
            if context:
                context.cancellation.raise_if_cancelled()
            output = self.decoder.decode(self.output, final=self.finished)
            details = {'status': self.status, 'session_id': self.id,
                       'exit_code': self.p.returncode if self.finished else None}
            if self.omitted:
                details['omitted_output_bytes'] = self.omitted
            if chars and self.finished and (already_ended or self.input):
                details['stdin_note'] = 'Process ended; some or all input may not have been delivered.'
            self.output.clear()
            self.omitted = 0
            return ToolResult(output, execution=details)


class ProcessSessions:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()
        self.lock = Lock()
        self.sessions = {}
        self.closed = False

    def call(self, name, arguments, context):
        if context:
            context.cancellation.raise_if_cancelled()
        return (self.start if name == 'bash' else self.resume)(context, **arguments)

    def start(self, context, command, yield_time_ms=DEFAULT_YIELD_MS, workdir=None):
        _integer('yield_time_ms', yield_time_ms, 1, MAX_YIELD_MS)
        cwd = self.workspace if workdir is None else (self.workspace / workdir).resolve()
        if not cwd.is_relative_to(self.workspace) or not cwd.is_dir():
            raise ValueError('workdir must be an existing directory inside the workspace')
        evicted = None
        try:
            with self.lock:
                if self.closed:
                    raise ValueError('Bash process manager is closed')
                if context:
                    context.cancellation.raise_if_cancelled()
                evicted = self._evict()
                process = _Process(cwd, command, context)
                process.exchange.acquire()  # Reserve the first receipt before publishing the process.
                self.sessions[process.id] = process
            try:
                result = process.read(b'', yield_time_ms, context)
                with self.lock:
                    if result.execution['status'] == 'running':
                        process.background = True
                    else:
                        self.sessions.pop(process.id, None)
                return result
            except BaseException:
                with self.lock:
                    self.sessions.pop(process.id, None)
                process.stop.set()
                process.worker.join()
                raise
            finally:
                process.exchange.release()
        finally:
            if evicted:
                evicted.worker.join()

    def _evict(self):
        if len(self.sessions) < MAX_SESSIONS:
            return None
        ordered = sorted(self.sessions.values(), key=lambda process: process.last_used)
        candidates = ordered[:max(1, len(ordered) - PROTECTED_SESSIONS)]
        for process in sorted(candidates, key=lambda process: not process.finished):
            if process.exchange.acquire(blocking=False):
                try:
                    self.sessions.pop(process.id)
                    process.drained = True
                    process.stop.set()
                    return process
                finally:
                    process.exchange.release()
        raise ValueError('too many Bash sessions; retry or stop an existing session')

    def resume(self, context, session_id, chars, yield_time_ms=DEFAULT_YIELD_MS):
        _integer('yield_time_ms', yield_time_ms, 100, MAX_YIELD_MS)
        data = chars.encode()
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError(f'chars exceeds {MAX_INPUT_BYTES} UTF-8 bytes')
        with self.lock:
            process = self.sessions.get(session_id)
            if not process or not process.background:
                raise ValueError('unknown Bash session for this conversation')
            process.last_used = monotonic()
        with process.exchange:
            if process.drained:
                raise ValueError('Bash session output has already been read or removed')
            if context:
                context.cancellation.raise_if_cancelled()
            result = process.read(data, yield_time_ms, context)
            if result.execution['status'] != 'running':
                process.drained = True
            return result

    def snapshot(self):
        with self.lock:
            return [{"id": p.id, "title": p.command, "status": p.status,
                     "exit_code": p.p.returncode if p.finished else None}
                    for p in reversed(tuple(self.sessions.values())) if p.background]

    def terminate(self, session_id):
        with self.lock:
            process = self.sessions.get(session_id)
            if not process or not process.background or process.finished:
                return False
            process.stop.set()
        process.worker.join()
        return True

    def close(self):
        with self.lock:
            self.closed = True
            processes = list(self.sessions.values())
        for process in processes:
            process.stop.set()
        for process in processes:
            process.worker.join()
        with self.lock:
            self.sessions.clear()
