import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from time import monotonic, sleep

from agent.tools.approval import requires_approval
from agent.tools.processes import ProcessSessions
from agent.tools.schema import TOOL_SCHEMAS


@unittest.skipUnless(sys.platform == 'linux', 'Linux PTY and pidfd required')
class PtyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sessions = ProcessSessions(self.root)
        self.addCleanup(self.sessions.close)

    def start(self, command, **kwargs):
        return self.sessions.start(None, command, tty=True, yield_time_ms=300, **kwargs)

    def test_controlling_terminal_with_window_size_input_and_final_output(self):
        command = ('test -t 0 && test -t 1 && test -t 2 && stty -F /dev/tty -echo && '
                   'printf "term=%s\\n" "$TERM" && stty size && read -r value && stty size && '
                   'printf "received:%s" "$value"; exit 23')
        first = self.start(command, rows=32, cols=109)
        self.assertEqual(first.execution['status'], 'running')
        self.assertTrue(first.execution['tty'])
        self.assertIn('term=xterm-256color\r\n32 109\r\n', first.text)
        identifier = first.execution['session_id']
        self.assertTrue(self.sessions.snapshot()[0]['tty'])
        changed = self.sessions.resume(None, identifier, '', rows=50, yield_time_ms=100)
        self.assertEqual(changed.execution['status'], 'running')
        last = self.sessions.resume(None, identifier, '中文\n', cols=120)
        self.assertEqual(last.text, '50 120\r\nreceived:中文')
        self.assertEqual(last.execution['status'], 'exited')
        self.assertEqual(last.execution['exit_code'], 23)

    def test_ctrl_c_signals_the_foreground_job_but_not_the_controlling_shell(self):
        command = ("set -m; "
                   "bash -c 'trap \"echo interrupted; exit 42\" INT; echo ready; while :; do sleep .1; done'; "
                   "echo foreground=$?; read -r value; echo shell=\"$value\"")
        first = self.start(command)
        self.assertIn('ready', first.text)
        identifier = first.execution['session_id']
        interrupted = self.sessions.resume(None, identifier, '\x03', yield_time_ms=500)
        self.assertIn('interrupted', interrupted.text)
        self.assertIn('foreground=42', interrupted.text)
        self.assertEqual(interrupted.execution['status'], 'running')
        result = self.sessions.resume(None, identifier, 'alive\n')
        self.assertIn('shell=alive', result.text)
        self.assertEqual(result.execution['exit_code'], 0)

    def test_resize_notifies_foreground_and_ctrl_d_sends_terminal_eof(self):
        code = ("import signal, sys; "
                "signal.signal(signal.SIGWINCH, lambda *_: print('WINCH', flush=True)); "
                "print('ready', flush=True); "
                "print('eof=' + str(not sys.stdin.readline()), end='')")
        first = self.start(f'exec {shlex.quote(sys.executable)} -c {shlex.quote(code)}')
        self.assertIn('ready', first.text)
        identifier = first.execution['session_id']
        resized = self.sessions.resume(None, identifier, '', cols=115, yield_time_ms=300)
        self.assertIn('WINCH', resized.text)
        result = self.sessions.resume(None, identifier, '\x04')
        self.assertEqual(result.text, 'eof=True')
        self.assertEqual(result.execution['exit_code'], 0)

    def test_stop_reaps_jobs_in_other_process_groups(self):
        first = self.start("set -m; sleep 60 & echo $! > job.pid; printf ready; wait")
        self.assertIn('ready', first.text)
        identifier = first.execution['session_id']
        job = int((self.root / 'job.pid').read_text())
        self.assertNotEqual(os.getpgid(job), os.getsid(job))
        self.assertTrue(self.sessions.terminate(identifier))
        result = self.sessions.resume(None, identifier, '')
        self.assertEqual(result.execution['status'], 'cancelled')
        deadline = monotonic() + 2
        while True:
            try:
                stat = Path(f'/proc/{job}/stat').read_text().rsplit(')', 1)[1].split()
            except FileNotFoundError:
                break
            if stat[0] == 'Z':  # Orphan already dead, awaiting init's reap.
                break
            self.assertLess(monotonic(), deadline, 'job still running after stop')
            sleep(.02)

    def test_default_is_pipe_and_size_changes_require_a_tty_and_approval(self):
        schemas = {item['function']['name']: item['function']['parameters'] for item in TOOL_SCHEMAS}
        self.assertFalse(schemas['bash']['properties']['tty']['default'])
        self.assertIn('cols', schemas['write_stdin']['properties'])
        for args in ({'rows': 10}, {'tty': 'true'}, {'tty': True, 'rows': 0}, {'tty': True, 'cols': True}):
            with self.assertRaises(ValueError):
                self.sessions.start(None, 'touch bad', **args)
        self.assertFalse((self.root / 'bad').exists())
        first = self.sessions.start(None, 'read -r value', yield_time_ms=50)
        self.assertFalse(first.execution['tty'])
        with self.assertRaisesRegex(ValueError, 'only TTY'):
            self.sessions.resume(None, first.execution['session_id'], '', rows=30)
        self.assertFalse(requires_approval('write_stdin', False, {'chars': ''}))
        self.assertTrue(requires_approval('write_stdin', False, {'chars': '', 'rows': 30}))
        self.assertTrue(requires_approval('write_stdin', False, {'chars': '\x03'}))
