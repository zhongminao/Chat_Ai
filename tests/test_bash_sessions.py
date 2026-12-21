from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from agent.core.cancellation import CancellationToken, ExecutionContext, RunCancelled
from agent.tools.executor import execute
from agent.tools.processes import DEFAULT_YIELD_TIME, MAX_OUTPUT_BYTES, ProcessSessions, _Process
from agent.tools.schema import TOOL_SCHEMAS


class BashSessionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.processes = ProcessSessions(self.root)
        self.addCleanup(self.processes.close)
        self.events = []
        self.context = ExecutionContext(CancellationToken(), self.events.append)

    def call(self, name, **arguments):
        return execute(self.root, name, arguments, self.context, processes=self.processes)

    def test_schema_and_short_command(self):
        tools = {s['function']['name']: s['function']['parameters'] for s in TOOL_SCHEMAS}
        self.assertEqual(tools['write_stdin']['required'], ['session_id', 'chars'])
        self.assertNotIn('timeout', tools['bash']['properties'])
        wait = tools['bash']['properties']['wait_for_exit']
        self.assertEqual(wait['type'], 'boolean')
        self.assertIs(wait['default'], False)
        for name, maximum in (('bash', 30), ('write_stdin', 300)):
            schema = tools[name]['properties']['yield_time']
            self.assertEqual(schema['type'], 'number')
            self.assertEqual(schema['default'], DEFAULT_YIELD_TIME)
            self.assertEqual(schema['maximum'], maximum)
        result = self.call('bash', command="items=(one two); echo \"${items[1]}\"; exit 7")
        self.assertEqual(result.text, 'two\n')
        self.assertEqual(result.execution['status'], 'exited')
        self.assertEqual(result.execution['exit_code'], 7)
        self.assertEqual([e['reason'] for e in self.events], ['running', 'exited'])
        self.assertEqual(self.events[1]['sessionId'], result.execution['session_id'])

    def test_resume_returns_only_new_output_and_isolates_conversations(self):
        first = self.call('bash', command='echo "$BASHPID"; read -r name; echo "hello $name"', yield_time=0.2)
        self.assertEqual(first.execution['status'], 'running')
        session = first.execution['session_id']
        self.assertEqual(self.processes.snapshot()[0]['pid'], int(first.text.strip()))
        another = ProcessSessions(self.root)
        with self.assertRaisesRegex(ValueError, 'unknown Bash session'):
            another.resume(None, session, '')
        empty = self.call('write_stdin', session_id=session, chars='', yield_time=0.1)
        self.assertEqual(empty.text, '')
        self.assertEqual(empty.execution['status'], 'running')
        last = self.call('write_stdin', session_id=session, chars='Alice\n')
        self.assertEqual(last.execution['status'], 'exited')
        self.assertEqual(last.text, 'hello Alice\n')
        self.assertIn('already been read', self.call('write_stdin', session_id=session, chars=''))

    def test_completed_unpolled_session_keeps_output_without_splitting_utf8(self):
        ended = threading.Event()
        self.context = ExecutionContext(CancellationToken(), lambda e: ended.set() if e['reason'] == 'exited' else None)
        first = self.call('bash', command=r"printf 'ready\n\344'; while [[ ! -f go ]]; do sleep .02; done; printf '\275\240'; exit 4", yield_time=0.2)
        self.assertEqual(first.text, 'ready\n')
        session = first.execution['session_id']
        (self.root / 'go').touch()
        self.assertTrue(ended.wait(3))
        result = self.call('write_stdin', session_id=session, chars='')
        self.assertEqual(result.text, '你')
        self.assertEqual(result.execution['exit_code'], 4)

    def test_stop_waiting_keeps_detached_process_and_explicit_stop_reaps_it(self):
        token = CancellationToken()
        self.context = ExecutionContext(token, self.events.append, token)
        result = self.call('bash', command='sleep 60 & wait', yield_time=0.1)
        session = result.execution['session_id']
        token.cancel()
        with self.assertRaises(RunCancelled):
            self.call('write_stdin', session_id=session, chars='')
        self.assertEqual(self.processes.snapshot()[0]['status'], 'running')
        self.assertTrue(self.processes.terminate(session))
        self.assertFalse(self.processes.terminate(session))
        self.context = ExecutionContext(CancellationToken(), self.events.append)
        result = self.call('write_stdin', session_id=session, chars='')
        self.assertEqual(result.execution['status'], 'cancelled')
        self.assertIsNotNone(result.execution['exit_code'])
        self.assertEqual(self.processes.snapshot()[0]['status'], 'cancelled')

    def test_pruning_prefers_an_exited_session_over_older_live_process(self):
        with patch('agent.tools.processes.MAX_SESSIONS', 3), patch('agent.tools.processes.PROTECTED_SESSIONS', 1):
            oldest = self.call('bash', command='read -r value', yield_time=0.05).execution['session_id']
            middle = self.call('bash', command='read -r value', yield_time=0.05).execution['session_id']
            self.call('write_stdin', session_id=middle, chars='exit\n')
            self.call('bash', command='read -r value', yield_time=0.05)
            self.call('bash', command='read -r value', yield_time=0.05)
        ids = {process['id'] for process in self.processes.snapshot()}
        self.assertIn(oldest, ids)
        self.assertNotIn(middle, ids)
        self.assertEqual(len(ids), 3)

    def test_wait_for_exit_returns_output_and_exit_code_without_resuming(self):
        result = self.call('bash', command='echo start; sleep .15; echo end; exit 7',
                           yield_time=0.01, wait_for_exit=True)
        self.assertEqual(result.text, 'start\nend\n')
        self.assertEqual(result.execution['status'], 'exited')
        self.assertEqual(result.execution['exit_code'], 7)
        self.assertEqual([event['reason'] for event in self.events], ['running', 'exited'])
        self.assertFalse(self.processes.sessions)

    def test_wait_for_exit_can_be_cancelled_and_reaps_process(self):
        started = threading.Event()

        def report(event):
            self.events.append(event)
            if event['reason'] == 'running':
                started.set()

        self.context = ExecutionContext(CancellationToken(), report)
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(self.call, 'bash', command='sleep 10', wait_for_exit=True, yield_time=0.01)
            try:
                self.assertTrue(started.wait(3))
            finally:
                self.context.cancellation.cancel()
            with self.assertRaises(RunCancelled):
                task.result(3)
        self.assertEqual([event['reason'] for event in self.events], ['running', 'cancelled'])
        self.assertFalse(self.processes.sessions)

    def test_wait_budget_does_not_stop_command(self):
        first = self.call('bash', command='read -r input; printf "%s" "$input"', yield_time=0.05)
        self.assertEqual(first.execution['status'], 'running')
        session = first.execution['session_id']
        for _ in range(2):
            result = self.call('write_stdin', session_id=session, chars='', yield_time=0.1)
            self.assertEqual(result.execution['status'], 'running')
            self.assertIsNone(result.execution['exit_code'])
        result = self.call('write_stdin', session_id=session, chars='continued\n')
        self.assertEqual(result.text, 'continued')
        self.assertEqual(result.execution['exit_code'], 0)

    def test_wait_is_capped_at_30_seconds_with_input_and_300_without(self):
        read = _Process.read

        def read_without_long_wait(process, chars, seconds, context, **size):
            return read(process, chars, min(seconds, 1), context, **size)

        with patch.object(_Process, 'read', autospec=True, side_effect=read_without_long_wait) as read_result:
            first = self.call('bash', command='read -r value; echo "$value"', yield_time=500)
            session = first.execution['session_id']
            empty = self.call('write_stdin', session_id=session, chars='', yield_time=500)
            self.assertEqual(empty.execution['status'], 'running')
            last = self.call('write_stdin', session_id=session, chars='done\n', yield_time=300)
            self.assertEqual([call.args[2] for call in read_result.call_args_list], [30, 300, 30])
        self.assertEqual(last.text, 'done\n')
        self.assertEqual(last.execution['exit_code'], 0)

    def test_large_incremental_output_reports_omitted_prefix(self):
        result = self.call('bash', command=f"printf 'head%0*dTAIL' {MAX_OUTPUT_BYTES * 3} 0")
        self.assertEqual(result.execution['status'], 'exited')
        self.assertEqual(len(result.text), MAX_OUTPUT_BYTES)
        self.assertTrue(result.text.endswith('TAIL'))
        self.assertEqual(result.execution['omitted_output_bytes'], MAX_OUTPUT_BYTES * 2 + 8)

    def test_workdir_and_wait_budget_are_validated_before_launch(self):
        invalid = ({'workdir': '..'}, {'timeout': 1}, {'wait_for_exit': 'true'}, *(
            {'yield_time': value} for value in (True, 0, '1', float('inf'), float('nan'))
        ))
        for args in invalid:
            self.assertTrue(self.call('bash', command='touch marker', **args).startswith('[tool error]'))
        self.assertEqual(self.events, [])
        self.assertFalse((self.root / 'marker').exists())

    def test_close_cancels_unfinished_process_group(self):
        result = self.call('bash', command='sleep 60 & wait', yield_time=0.1)
        self.assertEqual(result.execution['status'], 'running')
        self.processes.close()
        self.assertEqual(self.events[-1]['reason'], 'cancelled')
        self.assertIsNotNone(self.events[-1]['exitCode'])

    def test_required_pipeline_and_optional_probe(self):
        failure = self.call('bash', command="set -o pipefail; (echo 'query failed' >&2; exit 7) | tee out || exit $?; touch later")
        self.assertEqual(failure.execution['exit_code'], 7)
        self.assertFalse((self.root / 'later').exists())
        result = self.call('bash', command='for cmd in printf missing_chat_ai_test_command; do '
                           'if command -v "$cmd" >/dev/null; then echo "$cmd: found"; '
                           'else echo "$cmd: missing"; fi; done')
        self.assertEqual(result.execution['exit_code'], 0)
        self.assertEqual(result.text, 'printf: found\nmissing_chat_ai_test_command: missing\n')
