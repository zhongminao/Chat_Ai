"""Graph integration: attachment admission, stateless streaming, and replay."""
import base64
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agent.agentsessionstate.commands import SwitchModel
from agent.agentsessionstate.config import load
from agent.agentsessionstate.context_compaction import plan
from agent.agentsessionstate.message_replay import restore_model_messages
from agent.core.session_registry import SessionRegistry
from agent.model.protocol import ModelChunk
from agent.storage.files import FileStore, FileTooLarge


class VideoWorkflowTests(unittest.TestCase):
    raw = b'\x00\x00\x00\x14ftypisomvideo-fixture'

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = replace(load(), storage_dir=root, mcp={}, context={'enabled': False},
                              approval_mode='full_access', max_rounds=5)
        self.registry = SessionRegistry(self.config)
        self.runtime = self.registry.create()
        self.runtime.dispatch(SwitchModel('gpt-res', 'gpt-6.3-astra'))
        self.files = FileStore(self.runtime.session.directory)
        self.attachment = self.files.add(BytesIO(self.raw), 'clip.MP4')
        self.enterContext(patch('agent.model.http_client.ModelHttpClient.stream_responses', self.stream_responses))
        self.requests = []
        self.calls = 0

    def tearDown(self):
        for runtime in self.registry.items.values():
            runtime.stop()
            runtime.queue.put(None)
            runtime.worker.join(5)
        self.registry.store.database.close()

    def stream_responses(self, options, context, *, parse):
        self.requests.append(options)
        yield from parse(self.response_frames())

    def response_frames(self):
        if self.calls:
            self.calls -= 1
            call = {'type':'function_call', 'status':'completed', 'call_id':'call_read', 'id':'fc_read',
                    'name':'read_file','arguments':'{"path":"note.txt"}'}
            yield {'type':'response.completed', 'response':{'status':'completed', 'output':[call]}}
        else:
            yield {'type':'response.output_text.delta', 'delta':'OK'}
            yield {'type':'response.completed','response':{'status':'completed','output':[]}}

    def send(self, text, *files):
        self.runtime.enqueue_web(str(uuid4()), text, [], list(files))
        self.runtime.queue.join()
        self.assertEqual(self.runtime.state['execution']['status'], 'completed',
                         self.runtime.session.events.read()[-5:])

    @staticmethod
    def videos(options):
        return [part['video_url'] for row in options['input'] for part in row.get('content', [])
                if isinstance(part, dict) and part.get('type') == 'input_video']

    def test_mp4_is_native_for_entire_turn_and_followup_with_tool_roundtrip(self):
        (self.runtime.session.workspace / 'note.txt').write_text('tool result marker')
        self.calls = 1
        self.send('看视频', self.attachment['id'])
        self.send('继续描述视频')
        self.assertEqual(len(self.requests), 3)
        expected = 'data:video/mp4;base64,' + base64.b64encode(self.raw).decode()
        for request in self.requests:
            self.assertIs(request['store'], False)
            self.assertIs(request['stream'], True)
            self.assertNotIn('previous_response_id', request)
            self.assertEqual(self.videos(request), [expected])
        next_input = self.requests[1]['input']
        call = next(row for row in next_input if row.get('type') == 'function_call')
        output = next(row for row in next_input if row.get('type') == 'function_call_output')
        self.assertEqual(call['call_id'], 'call_read')
        self.assertEqual(output['call_id'], call['call_id'])
        self.assertIn('tool result marker', output['output'])
        events = self.runtime.session.events.read()
        messages = self.runtime.state['messages']
        self.assertEqual(restore_model_messages(events, messages[0]), messages)
        self.assertEqual(next(e for e in events if e['type'] == 'turn.started')['videos'], [self.attachment['id']])
        self.assertNotIn(expected, json.dumps(events))
        self.assertIn([self.attachment['id']], [m.get('videos') for m in plan(
            self.runtime.state, 800, {'enabled': True, 'trigger_tokens': 1})['retained']])

    def test_non_video_model_gets_original_text_attachment_path(self):
        self.runtime.dispatch(SwitchModel('gpt', 'gpt-6.2-sol'))
        self.assertFalse(self.runtime.agent.catalog.supports_video(self.runtime.state['model']))
        from agent.model.request_messages import request_messages
        outgoing = []

        def chat(_client, _model, messages, _tools, **kwargs):
            outgoing.extend(request_messages(messages, None))
            yield ModelChunk(content='OK')

        with patch('agent.workflows.turn.nodes.stream', side_effect=chat):
            self.send('附件', self.attachment['id'])
        self.assertEqual(self.requests, [])
        self.assertIn(self.attachment['path'], outgoing[-1]['content'])
        self.assertNotIn('videos', outgoing[-1])
        self.runtime.dispatch(SwitchModel('gpt-res', 'gpt-6.3-astra'))
        self.send('现在再看')
        self.assertEqual(len(self.videos(self.requests[0])), 1)

    def test_guidance_carries_mp4_and_replays_without_storing_bytes(self):
        entered, release = threading.Event(), threading.Event()
        original = self.stream_responses

        def blocking(options, context, *, parse):
            if not entered.is_set():
                entered.set()
                while not release.wait(.01):
                    context.cancellation.raise_if_cancelled()
            yield from original(options, context, parse=parse)

        with patch('agent.model.http_client.ModelHttpClient.stream_responses', side_effect=blocking):
            try:
                self.runtime.enqueue_web(str(uuid4()), 'first', [], [])
                self.assertTrue(entered.wait(4))
                run = self.runtime.steering.run_id
                self.assertTrue(self.runtime.guide_web('guide-video', run, 'watch', [], [self.attachment['id']])['accepted'])
            finally:
                release.set()
            self.runtime.queue.join()
        self.assertEqual([len(self.videos(request)) for request in self.requests], [0, 1])
        journal = self.runtime.session.events.read()
        for key in ('guidance.queued', 'guidance.applied'):
            self.assertEqual(next(e for e in journal if e['type'] == key)['videos'], [self.attachment['id']])
        self.assertEqual(restore_model_messages(journal, self.runtime.state['messages'][0]), self.runtime.state['messages'])

    def test_video_store_checks_aggregate_owner_and_link(self):
        second = self.files.add(BytesIO(b'x' * 6), 'second.mp4')
        plain = self.files.add(BytesIO(b'x'), 'note.txt')
        with patch('agent.storage.files.MAX_INLINE_VIDEO_BYTES', self.attachment['size'] + 1):
            with self.assertRaises(FileTooLarge):
                self.files.video_data_urls([self.attachment['id'], second['id']])
        with self.assertRaises(ValueError):
            self.files.video_data_urls([plain['id']])
        with self.assertRaises(FileNotFoundError):
            FileStore(self.runtime.session.directory / 'other-session').video_data_urls([self.attachment['id']])
        path = Path(self.attachment['path'])
        external = path.with_suffix('.other')
        path.rename(external)
        path.symlink_to(external)
        with self.assertRaises(FileNotFoundError):
            self.files.video_data_urls([self.attachment['id']])
