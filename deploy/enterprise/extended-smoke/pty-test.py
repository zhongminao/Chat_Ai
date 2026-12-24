#!/usr/bin/python3
"""Verify true stdin/stdout TTY inside the pod using a guest-allocated PTY."""
import errno
import os
import pty
import select
import signal
import time

args = ['/usr/local/bin/k3s', 'kubectl', '-n', 'gvisor-pilot-workspace', 'exec', '-it', 'workspace-pty', '--', '/bin/sh', '-ec', 'test -t 0; test -t 1; printf "PTY_OK uid=%s kernel=%s\\n" "$(id -u)" "$(uname -r)"']
pid, fd = pty.fork()
if pid == 0:
    os.execv(args[0], args)
buffer = bytearray()
deadline = time.monotonic() + 25
try:
    while time.monotonic() < deadline:
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError('kubectl exec PTY timed out')
        try:
            chunk = os.read(fd, 4096)
        except OSError as e:
            if e.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        buffer.extend(chunk)
    else:
        raise TimeoutError('kubectl exec PTY timed out')
except BaseException:
    os.kill(pid, signal.SIGKILL)
    raise
finally:
    os.close(fd)
    _, status = os.waitpid(pid, 0)
print(buffer.decode('utf-8', errors='replace').strip())
assert os.waitstatus_to_exitcode(status) == 0
assert b'PTY_OK uid=65532 kernel=4.19.0-gvisor' in buffer
