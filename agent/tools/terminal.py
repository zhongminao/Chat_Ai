"""Bash I/O transports; PTYs use an actual Linux controlling terminal."""
import ctypes
import errno
import fcntl
import os
import pty
import signal
import subprocess
import sys
import termios
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from time import sleep

DEFAULT_ROWS = 24
DEFAULT_COLS = 80
MAX_DIMENSION = 1000


@lru_cache(maxsize=1)
def _pidfd_api():
    if sys.platform != 'linux':
        raise ValueError('TTY mode requires Linux with pidfd support')
    if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
        return os.pidfd_open, signal.pidfd_send_signal
    # Some Conda Python builds omit these APIs even with a recent host glibc.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        open_fd, send_signal = libc.pidfd_open, libc.pidfd_send_signal
    except AttributeError as exc:
        raise ValueError('TTY mode requires Linux with pidfd support') from exc
    open_fd.argtypes = (ctypes.c_int, ctypes.c_uint)
    send_signal.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)

    def checked(result):
        if result < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    return lambda pid: checked(open_fd(pid, 0)), lambda fd, sig: checked(send_signal(fd, sig, None, 0))


@dataclass
class Terminal:
    process: subprocess.Popen
    master: int | None = None

    @property
    def reader(self):
        return self.master if self.master is not None else self.process.stdout.fileno()

    @property
    def writer(self):
        return self.master if self.master is not None else self.process.stdin.fileno()

    def read(self, size):
        try:
            return os.read(self.reader, size)
        except OSError as exc:
            if self.master is not None and exc.errno == errno.EIO:
                return b''  # Linux reports PTY hangup as EIO, not an empty read.
            raise

    def has_exited(self):
        if self.master is None:
            return self.process.poll() is not None
        # Keep the session leader unreaped until we finish signalling its jobs.
        return os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

    def resize(self, rows, cols):
        old_rows, old_cols = termios.tcgetwinsize(self.master)
        termios.tcsetwinsize(self.master, (rows or old_rows, cols or old_cols))

    def close(self):
        if self.master is not None:
            os.close(self.master)
        else:
            self.process.stdin.close()
            self.process.stdout.close()

    def terminate(self):
        if self.master is not None:
            _terminate_terminal_session(self.process.pid)
        else:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.process.pid, sig)
                except ProcessLookupError:
                    break
                if sig == signal.SIGTERM:
                    try:
                        self.process.wait(timeout=.2)
                    except subprocess.TimeoutExpired:
                        pass
        self.process.wait()


def open_process(cwd, command, tty, rows, cols):
    argv = ['/bin/bash', '--noprofile', '--norc', '-c', command]
    if not tty:
        return Terminal(subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, start_new_session=True))
    open_fd, _ = _pidfd_api()
    # Check kernel support before starting a job that relies on pidfd cleanup.
    os.close(open_fd(os.getpid()))
    master, slave = pty.openpty()
    try:
        termios.tcsetwinsize(slave, (rows, cols))
        # Avoid preexec_fn in the threaded Web and CLI runtimes. Popen creates
        # the session; the fresh interpreter claims its tty and execs Bash.
        helper = Path(__file__).with_name('_pty_child.py')
        process = subprocess.Popen([sys.executable, '-I', '-S', str(helper), *argv], cwd=cwd,
                                   stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                   env={**os.environ, 'TERM': 'xterm-256color'})
        return Terminal(process, master)
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)


def _signal_session(sid, sig):
    """A job-control shell can create multiple groups under the same session."""
    open_fd, send_signal = _pidfd_api()
    signalled = False
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            try:
                if os.getsid(pid) != sid:
                    continue
                fd = open_fd(pid)
                try:
                    if os.getsid(pid) == sid:
                        send_signal(fd, sig)
                        signalled = True
                finally:
                    os.close(fd)
            except (ProcessLookupError, PermissionError):
                pass
    return signalled


def _terminate_terminal_session(sid):
    if _signal_session(sid, signal.SIGTERM):
        sleep(.15)
        # Refresh membership; a child can have appeared during the grace period.
        _signal_session(sid, signal.SIGKILL)
