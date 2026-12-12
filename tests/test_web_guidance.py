"""Explicit web guidance receipts, replay snapshots, and graph safety boundaries."""
import copy
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from agent.agentsessionstate.config import load
from agent.agentsessionstate.message_replay import restore_model_messages
from agent.core.session_registry import SessionRegistry
from agent.model.protocol import ModelChunk, ToolCallDelta
from agent.storage.files import FileStore
from agent.web import app as web
from agent.web.events import initialize
from agent.web.history import history_page


def tool_calls(*calls):
    return ModelChunk(tool_deltas=tuple(ToolCallDelta(i, name + str(i), name, json.dumps(args))
                                        for i, (name, args) in enumerate(calls)), finish_reason='tool_calls')


class WebGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = replace(load(), storage_dir=self.root / 'storage', mcp={},
                              context={'enabled': False}, approval_mode='full_access', max_rounds=5)
        self.registry = SessionRegistry(self.config)
        self.runtime = self.registry.create()
        self.client = TestClient(web.app)
        self.path = f'/api/sessions/{self.runtime.session.id}/guidance'
        self.enterContext(patch.object(web, 'registry', self.registry))
        self.enterContext(patch('agent.model.catalog.ModelCatalog.get_binding', return_value=(object(), object())))
        self.entered, self.release = threading.Event(), threading.Event()
        self.requests = []
        self.addCleanup(self.cleanup_runtime, self.runtime, self.registry)
        self.addCleanup(self.client.close)

    def cleanup_runtime(self, runtime, registry):
        self.release.set()
        runtime.stop()
        runtime.queue.put(None)
        runtime.worker.join(5)
        registry.store.database.close()

    def install_model(self, first, later=None):
        def model(_client, _model, messages, *_args, context, **_kwargs):
            self.requests.append(copy.deepcopy(messages))
            if len(self.requests) == 1:
                yield from first(context)
            elif later:
                yield from later(context)
            else:
                yield ModelChunk(content='completed with guidance', finish_reason='stop')
        self.enterContext(patch('agent.workflows.turn.nodes.stream', side_effect=model))

    def blocking_model(self, context):
        self.entered.set()
        while not self.release.wait(.01):
            context.cancellation.raise_if_cancelled()
        yield ModelChunk(content='first response', finish_reason='stop')

    def start(self):
        self.runtime.start('initial prompt')
        self.assertTrue(self.entered.wait(3))
        init, replay = initialize(self.runtime, 0)
        self.assertTrue(init['busy'])
        self.assertEqual(init['runId'], next(event['runId'] for event in replay if event['type'] == 'turn.started'))
        self.run_id = init['runId']

    def push(self, identifier, **data):
        return self.client.post(self.path, json={'run_id': self.run_id, 'message_id': identifier,
                                                'content': identifier, **data})

    def urge(self, identifier):
        return self.client.post(f'{self.path}/{identifier}/urgent')

    def remove(self, identifier):
        return self.client.delete(f'{self.path}/{identifier}')

    def journal(self):
        return self.runtime.session.events.read()

    def assert_replays(self):
        messages = self.runtime.state['messages']
        self.assertEqual(restore_model_messages(self.journal(), messages[0]), messages)

    def test_explicit_contract_idempotency_attachments_snapshot_and_withdraw(self):
        self.install_model(self.blocking_model)
        self.run_id = 'not-active'
        self.assertEqual(self.client.post(self.path, json={'message_id': 'guide', 'content': 'hello'}).status_code, 422)
        self.assertEqual(self.push('guide').status_code, 409)
        self.assertEqual(self.remove('unknown').status_code, 404)
        self.assertEqual(self.urge('unknown').status_code, 404)
        self.assertFalse(self.runtime.busy)
        self.assertEqual(self.journal(), [])
        self.start()
        image_data = BytesIO()
        Image.new('RGB', (2, 2)).save(image_data, format='PNG')
        image = self.runtime.session.images.add(image_data.getvalue(), 'example.png')
        files = FileStore(self.runtime.session.directory)
        attachment = files.add(BytesIO(b'guide'), 'reference.txt')
        args = {'content': ' use this ', 'images': [image['id']], 'files': [attachment['id']]}
        self.assertEqual(self.push('guide', run_id='stale').status_code, 409)
        self.assertEqual(self.push('guide', urgent=True).status_code, 422)
        ack = self.push('guide', **args)
        self.assertEqual(ack.status_code, 200)
        latest = self.journal()[-1]
        self.assertEqual(ack.json(), {'accepted': True, 'queued_seq': latest['seq']})
        self.assertEqual(self.push('guide', **args).json(), ack.json())
        for changed in ({'run_id': 'old'}, {'content': 'changed'}, {'files': []}, {'images': []}):
            self.assertEqual(self.push('guide', **{**args, **changed}).status_code, 409)
        init, replay = initialize(self.runtime, latest['seq'])
        self.assertEqual(replay, [])
        self.assertEqual(init['seq'], latest['seq'])
        self.assertEqual(init['pendingGuidance'], [{'messageId': 'guide', 'images': [image],
                        'runId': self.run_id, 'draft': {'content': args['content'], 'files': [files.get(attachment['id'])]},
                        'content': f"附件：reference.txt，路径：{attachment['path']}\n\n use this "}])
        self.assertNotIn('fingerprint', history_page(self.runtime.session.events)['events'][-1])
        self.assertEqual(self.remove('guide').json(), {'withdrawn': True})
        self.assertEqual(self.remove('guide').json(), {'withdrawn': True})
        self.assertEqual(self.urge('guide').status_code, 409)
        self.assertEqual(self.push('guide', **args).json(), ack.json())
        self.assertEqual(initialize(self.runtime, 0)[0]['pendingGuidance'], [])
        self.release.set()
        self.registry.wait()
        self.assertEqual(self.push('guide', **args).json(), ack.json())
        self.assertEqual([event['type'] for event in self.journal() if event['type'].startswith('guidance.')],
                         ['guidance.queued', 'guidance.withdrawn'])
        self.assertEqual(len(self.requests), 1)
        self.assert_replays()

    def test_urgent_interrupts_model_preserves_text_and_applies_queue_fifo(self):
        def first(context):
            yield ModelChunk(content='partial visible answer', tool_deltas=(ToolCallDelta(0, 'bad', 'read_file', '{'),))
            yield from self.blocking_model(context)
        self.install_model(first)
        self.start()
        first_ack = self.push('first').json()
        self.assertEqual(self.push('second').status_code, 200)
        self.assertEqual(self.push('third').status_code, 200)
        self.assertEqual(self.urge('second').json(), {'accepted': True})
        self.registry.wait()
        self.assertEqual(self.urge('second').json(), {'accepted': True})
        self.assertEqual(self.urge('first').json(), {'accepted': True, 'already_applied': True})
        self.assertEqual(self.remove('second').status_code, 409)
        self.assertEqual(self.remove('third').status_code, 409)
        self.assertEqual(self.push('first').json(), first_ack)
        records = self.journal()
        self.assertEqual([e['type'] for e in records if e['type'].startswith('turn.')], ['turn.started', 'turn.completed'])
        self.assertEqual([e['messageId'] for e in records if e['type'] == 'guidance.urgent'], ['second'])
        self.assertEqual([e['messageId'] for e in records if e['type'] == 'guidance.applied'], ['first', 'second', 'third'])
        self.assertEqual([e['answer'] for e in records if e['type'] == 'model.interrupted'], ['partial visible answer'])
        self.assertFalse(any(e['type'] == 'tool.requested' for e in records))
        self.assertEqual(self.requests[1][-4:], [{'role': 'assistant', 'content': 'partial visible answer'},
                        *[{'role': 'user', 'content': value} for value in ('first', 'second', 'third')]])
        init, replay = initialize(self.runtime, first_ack['queued_seq'])
        self.assertEqual((init['runId'], init['pendingGuidance']), (None, []))
        self.assertLess(replay[0]['seq'], init['seq'])
        self.assertEqual(replay[-1]['seq'], init['seq'])
        self.assert_replays()

    def start_tool(self, *, cooperative):
        def first(_context):
            yield tool_calls(('read_file', {'path': 'a'}), ('read_file', {'path': 'b'}))
        def tool(_root, _name, arguments, context, **_kwargs):
            self.entered.set()
            while not self.release.wait(.01):
                if cooperative:
                    context.cancellation.raise_if_cancelled()
            if cooperative:
                context.cancellation.raise_if_cancelled()
            return f"completed {arguments['path']} (effect retained)"
        self.install_model(first)
        execute = self.enterContext(patch('agent.tools.router.execute', side_effect=tool))
        self.start()
        return execute

    def test_urgent_cancels_cooperative_step_but_not_turn(self):
        execute = self.start_tool(cooperative=True)
        self.assertEqual(self.push('urgent').status_code, 200)
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.registry.wait()
        self.assertEqual(execute.call_count, 1)
        records = self.journal()
        self.assertEqual([e.get('status') for e in records if e['type'] == 'tool.completed'], ['interrupted', 'skipped'])
        self.assertEqual([e['arguments']['path'] for e in records if e['type'] == 'tool.requested'], ['a'])
        self.assertEqual([m['role'] for m in self.requests[1][-4:]], ['assistant', 'tool', 'tool', 'user'])
        self.assertEqual(records[-1]['type'], 'turn.completed')
        self.assert_replays()

    def test_urgent_waits_for_noncooperative_tool_then_skips_only_unstarted_work(self):
        execute = self.start_tool(cooperative=False)
        for identifier in ('keep-one', 'urgent', 'discard', 'keep-two'):
            self.assertEqual(self.push(identifier).status_code, 200)
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.assertEqual(self.remove('urgent').status_code, 409)
        self.assertEqual(self.remove('discard').json(), {'withdrawn': True})
        init, _ = initialize(self.runtime, 0)
        self.assertEqual([(i['messageId'], i.get('urgent')) for i in init['pendingGuidance']],
                         [('keep-one', None), ('urgent', True), ('keep-two', None)])
        self.assertEqual(len(self.requests), 1)
        self.release.set()
        self.registry.wait()
        self.assertEqual(execute.call_count, 1)
        results = [e for e in self.journal() if e['type'] == 'tool.completed']
        self.assertEqual([(e.get('status'), e['result']) for e in results],
                         [(None, 'completed a (effect retained)'), ('skipped', '[tool skipped] User marked guidance urgent.')])
        self.assertEqual([m['content'] for m in self.requests[1][-3:]], ['keep-one', 'urgent', 'keep-two'])
        self.assert_replays()

    def test_halt_race_keeps_queue_and_does_not_restart_or_execute_stale_tools(self):
        execute = self.start_tool(cooperative=False)
        for identifier in ('urgent', 'withdraw-later', 'wait-for-next-run'):
            self.assertEqual(self.push(identifier).status_code, 200)
        self.assertEqual(self.urge('urgent').status_code, 200)
        self.assertTrue(self.runtime.stop())
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.assertEqual(self.urge('wait-for-next-run').status_code, 409)
        self.assertEqual(self.push('late').status_code, 409)
        self.release.set()
        self.registry.wait()
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(len(self.requests), 1)
        records = self.journal()
        self.assertEqual(records[-1]['type'], 'turn.cancelled')
        self.assertFalse(any(e['type'] == 'guidance.applied' for e in records))
        self.assertEqual(len([e for e in records if e['type'] == 'tool.requested']), 1)
        self.assertEqual([e['result'] for e in records if e['type'] == 'tool.completed'][0], 'completed a (effect retained)')
        with patch.object(web, 'registry', restarted := SessionRegistry(self.config)):
            runtime = restarted.get(self.runtime.session.id)
            self.addCleanup(self.cleanup_runtime, runtime, restarted)
            init, replay = initialize(runtime, records[-1]['seq'])
            self.assertEqual(replay, [])
            self.assertEqual((init['busy'], init['runId']), (False, None))
            self.assertEqual([(i['messageId'], i.get('urgent')) for i in init['pendingGuidance']],
                             [('urgent', True), ('withdraw-later', None), ('wait-for-next-run', None)])
            self.assertEqual(self.urge('urgent').json(), {'accepted': True})
            self.assertEqual(self.urge('wait-for-next-run').status_code, 409)
            self.assertEqual(self.remove('urgent').status_code, 409)
            self.assertEqual(self.remove('withdraw-later').json(), {'withdrawn': True})
            receipt = next(e['seq'] for e in records if e.get('messageId') == 'withdraw-later')
            self.assertEqual(self.push('withdraw-later').json(), {'accepted': True, 'queued_seq': receipt})
            runtime.start('new prompt')
            restarted.wait()
            self.assertEqual([m['content'] for m in self.requests[1] if m['role'] == 'user'][-3:],
                             ['urgent', 'wait-for-next-run', 'new prompt'])
            self.assertEqual(self.urge('urgent').json(), {'accepted': True})
            self.assertEqual(initialize(runtime, 0)[0]['pendingGuidance'], [])

    def test_urgent_duplicate_on_later_run_does_not_signal_step(self):
        later_entered, later_release = threading.Event(), threading.Event()
        self.addCleanup(later_release.set)
        def later(context):
            if len(self.requests) >= 3:
                later_entered.set()
                self.assertTrue(later_release.wait(3))
                context.cancellation.raise_if_cancelled()
            yield ModelChunk(content='done')
        self.install_model(self.blocking_model, later)
        self.start()
        self.assertEqual(self.push('urgent').status_code, 200)
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.registry.wait()
        self.assertEqual(self.runtime.state['execution']['status'], 'completed')
        self.runtime.start('later turn')
        self.assertTrue(later_entered.wait(3))
        self.assertNotEqual(self.runtime.steering.run_id, self.run_id)
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.assertEqual(self.push('late stale').status_code, 409)
        later_release.set()
        self.registry.wait()
        records = self.journal()
        self.assertEqual(sum(e['type'] == 'model.interrupted' for e in records), 1)
        self.assertEqual(sum(e['type'] == 'guidance.urgent' for e in records), 1)
        self.assertEqual(sum(e['type'] == 'turn.completed' for e in records), 2)
        self.assert_replays()

    def test_watch_keeps_normal_result_and_urgent_skips_followup_tool(self):
        guide_queued, waiting = threading.Event(), threading.Event()
        self.addCleanup(guide_queued.set)
        monitor = self.registry.monitor(self.runtime.session.id)
        condition_wait = monitor.condition.wait
        def wait(*args):
            waiting.set()
            return condition_wait(*args)

        def first(_context):
            self.entered.set()
            self.assertTrue(guide_queued.wait(3))
            yield tool_calls(('watch', {'cursor': monitor.version, 'timeout': 10}), ('read_file', {'path': 'never'}))

        # Suppress the ordinary enqueue wake and predicate until the test reaches
        # an actual watch wait. The urgent endpoint must itself wake that watch.
        has_pending = self.runtime.steering.has_pending
        allow_wake = threading.Event()
        self.enterContext(patch.object(monitor.condition, 'wait', side_effect=wait))
        self.enterContext(patch.object(self.runtime.steering, 'has_pending', side_effect=lambda: allow_wake.is_set() and has_pending()))
        self.install_model(first)
        self.start()
        self.assertEqual(self.push('wake').status_code, 200)
        guide_queued.set()
        self.assertTrue(waiting.wait(3))
        allow_wake.set()
        self.assertEqual(self.urge('wake').json(), {'accepted': True})
        self.registry.wait()
        results = [e for e in self.journal() if e['type'] == 'tool.completed']
        self.assertEqual([e.get('status') for e in results], [None, 'skipped'])
        self.assertTrue(json.loads(results[0]['result'])['interrupted_by_guidance'])
        self.assert_replays()

    def test_urgent_between_steps_skips_old_calls_with_no_active_token(self):
        def first(_context):
            yield tool_calls(('read_file', {'path': 'a'}), ('read_file', {'path': 'b'}))
        end_step = self.runtime.control.end_step
        def pause_after_tool(step):
            end_step(step)
            if step.tool and step.tool['arguments'].get('path') == 'a':
                self.entered.set()
                self.assertTrue(self.release.wait(3))
        self.install_model(first)
        execute = self.enterContext(patch('agent.tools.router.execute', return_value='first tool fully completed'))
        self.enterContext(patch.object(self.runtime.control, 'end_step', side_effect=pause_after_tool))
        self.start()
        self.assertEqual(self.runtime.control.inspect()['phase'], 'between_steps')
        self.assertEqual(self.push('urgent').status_code, 200)
        self.assertEqual(self.urge('urgent').json(), {'accepted': True})
        self.release.set()
        self.registry.wait()
        self.assertEqual(execute.call_count, 1)
        self.assertEqual([e.get('status') for e in self.journal() if e['type'] == 'tool.completed'], [None, 'skipped'])
        self.assertEqual(self.requests[1][-1]['content'], 'urgent')
        self.assert_replays()

    def test_sealed_report_rejects_new_guidance_while_still_busy(self):
        def first(_context):
            yield tool_calls(('submit', {'content': 'final report'}))

        save = self.runtime.submitted
        def during_save(*args):
            self.entered.set()
            self.assertTrue(self.release.wait(3))
            return save(*args)
        self.enterContext(patch.object(self.runtime, 'submitted', side_effect=during_save))
        self.install_model(first)
        self.start()
        self.assertTrue(self.runtime.submitting)
        self.assertEqual(self.push('too late').status_code, 409)
        self.assertEqual(self.urge('not queued').status_code, 404)
        self.release.set()
        self.registry.wait()
        self.assertEqual(self.journal()[-1]['type'], 'turn.completed')
        self.assertFalse(any(e['type'] == 'guidance.queued' for e in self.journal()))

    def test_halt_between_finalizing_and_retry_keeps_guidance_withdrawable(self):
        pending_seen, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        self.install_model(self.blocking_model)
        check = self.runtime.begin_submit
        def wait_after_check(context):
            result = check(context)
            if result:
                pending_seen.set()
                self.assertTrue(resume.wait(3))
            return result
        self.enterContext(patch.object(self.runtime, 'begin_submit', side_effect=wait_after_check))
        self.start()
        self.assertEqual(self.push('pending').status_code, 200)
        self.release.set()
        self.assertTrue(pending_seen.wait(3))
        self.assertTrue(self.runtime.stop())
        resume.set()
        self.registry.wait()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.journal()[-1]['type'], 'turn.cancelled')
        self.assertFalse(any(e['type'] == 'guidance.applied' for e in self.journal()))
        self.assertEqual(self.remove('pending').json(), {'withdrawn': True})
        self.assert_replays()
