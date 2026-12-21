"""Session-scoped Bash processes, with bounded incremental I/O."""
import errno
import math
import os
import select
from codecs import getincrementaldecoder
from pathlib import Path
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from ..core.cancellation import ExecutionContext
from .result import ToolResult
from .terminal import DEFAULT_COLS, DEFAULT_ROWS, MAX_DIMENSION, open_process

DEFAULT_YIELD_TIME = 1
MAX_YIELD_TIME = 30
MAX_EMPTY_YIELD_TIME = 300
MAX_INPUT_BYTES = 8192
MAX_OUTPUT_BYTES = 65536
MAX_SESSIONS = 64
PROTECTED_SESSIONS = 8


def _integer(name, value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _bounded_yield_time(value, minimum, maximum):
    if type(value) not in (int, float) or value < minimum or (type(value) is float and not math.isfinite(value)):
        raise ValueError(f"yield_time must be a finite number of at least {minimum} seconds")
    return min(value, maximum)


def _size(rows, cols):
    for name, value in (('rows', rows), ('cols', cols)):
        if value is not None:
            _integer(name, value, 1, MAX_DIMENSION)


class _Process:
    def __init__(self, cwd: Path, command: str, context: ExecutionContext | None, tty, rows, cols):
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
        self.tty = tty
        self.terminal = open_process(cwd, command, tty, rows or DEFAULT_ROWS, cols or DEFAULT_COLS)
        self.p = self.terminal.process
        self.closing = False
        self.emit = context.on_process if context else None
        self.worker = Thread(target=self._run, name=f'bash-{self.p.pid}', daemon=True)
        try:
            self._report('running')
            self.worker.start()
        except BaseException:
            try:
                self.terminal.terminate()
            finally:
                self.terminal.close()
            raise

    def _report(self, status):
        if self.emit:
            self.emit({'pid': self.p.pid, 'pgid': self.p.pid, 'exitCode': self.p.returncode,
                       'reason': status, 'sessionId': self.id, 'tty': self.tty})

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
        stdout, stdin = self.terminal.reader, self.terminal.writer
        exit_seen = None
        try:
            os.set_blocking(stdin, False)
            os.set_blocking(stdout, False)
            while True:
                if self.stop.is_set():
                    status = 'cancelled'
                    break
                if (stdout is None or self.tty) and self.terminal.has_exited():
                    # An inherited PTY fd can outlive the session leader. Give
                    # buffered output a short tail window, then clean up jobs.
                    now = monotonic()
                    if stdout is None or (exit_seen is not None and now - exit_seen >= .05):
                        status = 'exited'
                        break
                    if exit_seen is None:
                        exit_seen = now
                with self.condition:
                    writable = self.input and stdin is not None
                poll = select.poll()
                if stdout is not None:
                    flags = select.POLLIN | (select.POLLOUT if writable and stdin == stdout else 0)
                    poll.register(stdout, flags)
                if writable and stdin != stdout:
                    poll.register(stdin, select.POLLOUT)
                ready = dict(poll.poll(50))
                if ready.get(stdout, 0) & (select.POLLIN | select.POLLHUP | select.POLLERR):
                    try:
                        data = self.terminal.read(16384)
                        if data:
                            self._append(data)
                        else:
                            if stdout == stdin:
                                stdin = None
                            stdout = None
                    except BlockingIOError:
                        pass
                if ready.get(stdin, 0) & (select.POLLOUT | select.POLLHUP | select.POLLERR):
                    with self.condition:
                        try:
                            del self.input[:os.write(stdin, self.input)]
                        except BlockingIOError:
                            pass
                        except BrokenPipeError:
                            stdin = None
                        except OSError as exc:
                            if not self.tty or exc.errno != errno.EIO:
                                raise
                            stdin = None
        except OSError as exc:
            self._append(f"\n[tool error] Bash I/O: {exc}\n".encode())
        finally:
            with self.condition:
                self.closing = True
            try:
                self.terminal.terminate()
                if stdout is not None:
                    for _ in range(MAX_OUTPUT_BYTES // 16384):
                        try:
                            data = self.terminal.read(16384)
                        except BlockingIOError:
                            break
                        if not data:
                            break
                        self._append(data)
            except OSError as exc:
                status = 'error'
                self._append(f"\n[tool error] Bash cleanup: {exc}\n".encode())
            finally:
                self.terminal.close()
                try:
                    self._report(status)
                finally:
                    with self.condition:
                        self.status = status
                        self.finished = True
                        self.condition.notify_all()

    def read(self, chars: bytes, wait_seconds: float | None, context: ExecutionContext | None, *, rows=None, cols=None):
        end = None if wait_seconds is None else monotonic() + wait_seconds
        with self.condition:
            already_ended = self.closing or self.finished
            if rows is not None or cols is not None:
                if not self.tty:
                    raise ValueError('only TTY sessions can be resized')
                if not already_ended:
                    self.terminal.resize(rows, cols)
            if not already_ended:
                if len(self.input) + len(chars) > MAX_INPUT_BYTES:
                    raise ValueError('pending stdin is full; poll before sending more')
                self.input.extend(chars)
            while not self.finished:
                if context:
                    context.cancellation.raise_if_cancelled()
                remaining = .05 if end is None else end - monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(.05, remaining))
            if context:
                context.cancellation.raise_if_cancelled()
            output = self.decoder.decode(self.output, final=self.finished)
            details = {'status': self.status, 'session_id': self.id,
                       'exit_code': self.p.returncode if self.finished else None, 'tty': self.tty}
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

    def start(self, context, command, yield_time=DEFAULT_YIELD_TIME, workdir=None, *,
              wait_for_exit=False, tty=False, rows=None, cols=None):
        if type(wait_for_exit) is not bool:
            raise ValueError('wait_for_exit must be a boolean')
        if type(tty) is not bool:
            raise ValueError('tty must be a boolean')
        _size(rows, cols)
        if not tty and (rows is not None or cols is not None):
            raise ValueError('rows and cols require tty=true')
        yield_time = _bounded_yield_time(yield_time, 0.001, MAX_YIELD_TIME)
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
                process = _Process(cwd, command, context, tty, rows, cols)
                process.exchange.acquire()  # Reserve the first receipt before publishing the process.
                self.sessions[process.id] = process
            try:
                result = process.read(b'', None if wait_for_exit else yield_time, context)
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

    def resume(self, context, session_id, chars, yield_time=DEFAULT_YIELD_TIME, *, rows=None, cols=None):
        _size(rows, cols)
        yield_time = _bounded_yield_time(yield_time, 0.1, MAX_YIELD_TIME if chars else MAX_EMPTY_YIELD_TIME)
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
            result = process.read(data, yield_time, context, rows=rows, cols=cols)
            if result.execution['status'] != 'running':
                process.drained = True
            return result

    def snapshot(self):
        with self.lock:
            return [{"id": p.id, "pid": p.p.pid, "title": p.command, "status": p.status, "tty": p.tty,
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
