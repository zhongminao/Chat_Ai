"""Focused tests for file uploads, same-message delivery, and MP4 playback."""
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient
from agent.web.files import file_router
from agent.agentsessionstate.input import UserInput
from agent.storage.files import FileStore
from agent.storage.session import SessionStore
from agent.web import app as web


class FakeRuntime:
    def __init__(self, directory):
        self.directory = directory
        self.messages = []
        self.guidance = []

    def enqueue_web(self, identifier, content, images, files):
        self.messages.append(UserInput(FileStore(self.directory).format_message(content, files), tuple(images)))
        return {"accepted": True, "client_message_id": identifier}

    def guide_web(self, message_id, run_id, content, images, files):
        value = UserInput(FileStore(self.directory).format_message(content, files), tuple(images))
        self.guidance.append((value, message_id, run_id))
        return {"accepted": True, "queued_seq": 42}


class UploadApiBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.temp.name))
        self.session = self.store.create()
        self.other = self.store.create()
        self.runtime = FakeRuntime(self.session.directory)
        self.store_patch = patch.object(web, 'directory_for', self.store.path)
        self.runtime_patch = patch.object(web, 'runtime', side_effect=lambda identifier: self.runtime if identifier == self.session.id else FakeRuntime(self.store.path(identifier)))
        self.store_patch.start()
        self.runtime_patch.start()
        app = FastAPI()
        app.state.accounts = None  # Explicit single-user test harness.
        app.include_router(file_router(self.store))
        app.post('/api/sessions/{session_id}/messages')(web.send)
        app.post('/api/sessions/{session_id}/guidance')(web.guide)
        app.add_exception_handler(FileNotFoundError, web.business_error)
        app.add_exception_handler(ValueError, web.business_error)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.runtime_patch.stop()
        self.store_patch.stop()
        self.store.database.close()
        self.temp.cleanup()

    def send_message(self, url, json):
        return self.client.post(url, json={'client_message_id': str(uuid4()), **json})

    def upload(self, name='报告.pdf', data=b'%PDF-1.4'):
        return self.client.post(f'/api/sessions/{self.session.id}/files',
                                files={'file': (name, data, 'application/octet-stream')})

class FileUploadApiTests(UploadApiBase):
    def test_upload_send_and_guidance_with_images_and_plain_text(self):
        response = self.upload()
        self.assertEqual(response.status_code, 200)
        file = response.json()['file']
        self.assertEqual(file['name'], '报告.pdf')
        self.assertEqual(file['filename'], '报告.pdf')
        self.assertEqual(file['size'], 8)
        self.assertRegex(file['id'], r'^[0-9a-f]{32}$')
        self.assertEqual(file['path'], str((self.session.directory / 'attachments' / f"{file['id']}.pdf").resolve()))
        self.assertEqual(Path(file['path']).read_bytes(), b'%PDF-1.4')
        url = f'/api/sessions/{self.session.id}/messages'
        self.assertEqual(self.send_message(url, json={'content': '请总结这个文件', 'files': [file['id']],
                                                'images': ['img1']}).status_code, 200)
        self.assertEqual(self.runtime.messages[-1].text, f"附件：报告.pdf，路径：{file['path']}\n\n请总结这个文件")
        self.assertEqual(self.runtime.messages[-1].images, ('img1',))
        self.assertEqual(self.send_message(url, json={'content': '  原文  ', 'images': ['img1']}).status_code, 200)
        self.assertEqual(self.runtime.messages[-1].text, '  原文  ')
        self.assertEqual(self.runtime.messages[-1].images, ('img1',))
        self.assertEqual(self.send_message(url, json={'images': ['img1']}).status_code, 200)
        self.assertEqual(self.runtime.messages[-1].text, '')
        self.assertEqual(self.runtime.messages[-1].images, ('img1',))
        self.assertEqual(self.client.post(f'/api/sessions/{self.session.id}/guidance',
                                          json={'content': '细读', 'files': [file['id']], 'images': ['img1'],
                                                'message_id': 'guidance1', 'run_id': 'example-run'}).status_code, 200)
        self.assertEqual(self.runtime.guidance[-1][0].text, f"附件：报告.pdf，路径：{file['path']}\n\n细读")
        self.assertEqual(self.runtime.guidance[-1][0].images, ('img1',))
        self.assertEqual(self.runtime.guidance[-1][1:], ('guidance1', 'example-run'))

    def test_multiple_files_cross_session_and_bad_references(self):
        a, b = self.upload().json()['file'], self.upload('note.txt', b'notes').json()['file']
        url = f'/api/sessions/{self.session.id}/messages'
        self.assertEqual(self.send_message(url, json={'files': [a['id'], b['id']], 'content': '比较'}).status_code, 200)
        self.assertEqual(self.runtime.messages[-1].text,
                         f"附件：报告.pdf，路径：{a['path']}\n附件：note.txt，路径：{b['path']}\n\n比较")
        for files in ([a['id'], a['id']], ['/etc/passwd'], ['x' * 32]):
            self.assertIn(self.send_message(url, json={'files': files, 'content': 'test'}).status_code, (400, 404))
        self.assertEqual(self.send_message(f'/api/sessions/{self.other.id}/messages',
                                          json={'files': [a['id']], 'content': 'test'}).status_code, 404)
        self.assertEqual(self.client.post(f'/api/sessions/{self.other.id}/guidance',
                                          json={'files': [a['id']], 'message_id': 'g', 'run_id': 'example-run'}).status_code, 404)
        self.assertEqual(len(self.runtime.messages), 1)
        self.assertFalse(self.runtime.guidance)

    def test_bad_session_filename_and_empty_upload_cleanup(self):
        self.assertEqual(self.client.post('/api/sessions/invalid/files',
                                          files={'file': ('x', b'x')}).status_code, 404)
        renamed = self.upload('../../../../evil\n.pdf').json()['file']
        self.assertEqual(renamed['filename'], 'evil%0A.pdf')
        self.assertEqual(Path(renamed['path']).parent, self.session.directory / 'attachments')
        self.assertEqual(self.upload(data=b'').status_code, 400)
        folder = self.session.directory / 'attachments'
        self.assertEqual(len(list(folder.glob('*.file.json'))), 1)
        self.assertEqual(len(list(folder.iterdir())), 2)

    def test_upload_file_larger_than_25_mib(self):
        size = 26 * 1024 * 1024
        response = self.upload('large.bin', b'x' * size)
        self.assertEqual(response.status_code, 200, response.text)
        file = response.json()['file']
        self.assertEqual(file['size'], size)
        self.assertEqual(Path(file['path']).stat().st_size, size)
        url = f'/api/sessions/{self.session.id}/messages'
        self.assertEqual(self.send_message(url, json={'files': [file['id']]}).status_code, 200)
        self.assertIn(file['path'], self.runtime.messages[-1].text)

    def test_missing_or_modified_attachment_is_not_sent(self):
        file = self.upload().json()['file']
        url = f'/api/sessions/{self.session.id}/messages'
        path = Path(file['path'])
        path.write_bytes(b'bad')
        self.assertEqual(self.send_message(url, json={'files': [file['id']]}).status_code, 404)
        path.unlink()
        path.symlink_to('/etc/hosts')
        self.assertEqual(self.send_message(url, json={'files': [file['id']]}).status_code, 404)
        self.assertFalse(self.runtime.messages)


class VideoPlaybackApiTests(UploadApiBase):
    # The endpoint serves raw uploaded bytes; no media decoder is involved.
    video = b'\x00\x00\x00\x14ftypisomvideo-fixture'

    def upload_video(self):
        response = self.upload('clip.MP4', self.video)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['file']

    def video_url(self, file_id, session_id=None):
        return f'/api/sessions/{session_id or self.session.id}/files/{file_id}/video'

    def assert_video_headers(self, response):
        self.assertEqual(response.headers['content-type'], 'video/mp4')
        self.assertEqual(response.headers['content-disposition'], 'inline')
        self.assertEqual(response.headers['accept-ranges'], 'bytes')
        self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
        self.assertEqual(response.headers['content-security-policy'], 'sandbox')
        self.assertEqual(response.headers['cache-control'], 'private, no-store')

    def test_uploaded_mp4_full_get_and_head(self):
        url = self.video_url(self.upload_video()['id'])
        for method, body in (('GET', self.video), ('HEAD', b'')):
            with self.subTest(method=method):
                response = self.client.request(method, url)
                self.assertEqual(response.status_code, 200)
                self.assert_video_headers(response)
                self.assertEqual(response.headers['content-length'], str(len(self.video)))
                self.assertEqual(response.content, body)

    def test_seek_with_range_and_unsatisfiable_range(self):
        url = self.video_url(self.upload_video()['id'])
        size = len(self.video)
        for method, range_, start, end in (('GET', '2-6', 2, 7), ('GET', '6-', 6, size),
                                           ('GET', '-4', size - 4, size), ('HEAD', '2-6', 2, 7)):
            with self.subTest(method=method, range=range_):
                response = self.client.request(method, url, headers={'Range': f'bytes={range_}'})
                self.assertEqual(response.status_code, 206)
                self.assert_video_headers(response)
                self.assertEqual(response.headers['content-range'], f'bytes {start}-{end - 1}/{size}')
                self.assertEqual(response.headers['content-length'], str(end - start))
                self.assertEqual(response.content, b'' if method == 'HEAD' else self.video[start:end])
        for method in ('GET', 'HEAD'):
            response = self.client.request(method, url, headers={'Range': f'bytes={size}-'})
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response.headers['content-range'], f'bytes */{size}')
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual(response.headers['content-security-policy'], 'sandbox')
            self.assertEqual(response.content, b'')

    def test_missing_cross_session_non_mp4_folder_and_workspace_are_not_playable(self):
        video = self.upload_video()
        plain = self.upload('not-video.txt', self.video).json()['file']
        folder = self.client.post(f'/api/sessions/{self.session.id}/files/folder',
                                  data={'name': 'example', 'paths': 'clip.mp4'},
                                  files={'files': ('clip.mp4', self.video)}).json()['file']
        workspace_file = self.session.directory / 'workspace' / f'{uuid4().hex}.mp4'
        workspace_file.parent.mkdir(exist_ok=True)
        workspace_file.write_bytes(self.video)
        for url in (self.video_url(uuid4().hex), self.video_url('invalid-id'),
                    self.video_url(video['id'], uuid4().hex), self.video_url(video['id'], self.other.id),
                    self.video_url(plain['id']), self.video_url(folder['id']), self.video_url(workspace_file.stem)):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertEqual(self.client.head(url).status_code, 404)

    def test_missing_metadata_and_missing_or_resized_payload_are_not_playable(self):
        video = self.upload_video()
        path = Path(video['path'])
        url = self.video_url(video['id'])
        path.unlink()
        self.assertEqual(self.client.get(url).status_code, 404)
        path.write_bytes(b'short')
        self.assertEqual(self.client.get(url).status_code, 404)
        path.write_bytes(self.video)
        path.with_suffix('.file.json').unlink()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_replaced_file_and_metadata_links_are_not_playable(self):
        for metadata in (False, True):
            for link in ('symlink', 'hardlink'):
                with self.subTest(metadata=metadata, link=link):
                    video = self.upload_video()
                    path = Path(video['path'])
                    if metadata:
                        path = path.with_suffix('.file.json')
                    external = self.other.directory / path.name
                    path.rename(external)
                    if link == 'symlink':
                        path.symlink_to(external)
                    else:
                        path.hardlink_to(external)
                    self.assertEqual(self.client.get(self.video_url(video['id'])).status_code, 404)

    def test_symlinked_attachment_and_session_directories_are_not_playable(self):
        video = self.upload_video()
        attachments = self.session.directory / 'attachments'
        external = self.other.directory / 'attachments'
        attachments.rename(external)
        attachments.symlink_to(external, target_is_directory=True)
        self.assertEqual(self.client.get(self.video_url(video['id'])).status_code, 404)
        # A session directory symlink left inside the sessions root must not
        # allow a request under that session to read a sibling's attachments.
        self.session.directory.rename(self.session.directory.with_suffix('.original'))
        self.session.directory.symlink_to(self.other.directory, target_is_directory=True)
        self.assertEqual(self.client.get(self.video_url(video['id'])).status_code, 404)
        self.assertEqual(self.client.get(self.video_url(video['id'], self.other.id)).status_code, 200)

    def test_stream_stays_bound_to_the_open_inode_after_path_replacement(self):
        video = self.upload_video()
        path = Path(video['path'])
        external = self.other.directory / 'substitution.mp4'
        external.write_bytes(b'x' * len(self.video))
        serve = FileResponse.__call__

        async def replace_then_serve(response, scope, receive, send):
            path.unlink()
            path.symlink_to(external)
            await serve(response, scope, receive, send)

        with patch.object(FileResponse, '__call__', replace_then_serve):
            result = self.client.get(self.video_url(video['id']), headers={'Range': 'bytes=0-7'})
        self.assertEqual(result.status_code, 206)
        self.assertEqual(result.content, self.video[:8])
        self.assertEqual(self.client.get(self.video_url(video['id'])).status_code, 404)

    def test_pinned_file_is_closed_for_head_and_failed_send(self):
        url = self.video_url(self.upload_video()['id'])
        open_video = FileStore.open_video
        serve = FileResponse.__call__
        files = []

        @contextmanager
        def observe_open(store, file_id):
            with open_video(store, file_id) as opened:
                files.append(opened[0])
                yield opened

        async def serve_with_failed_send(response, scope, receive, send):
            async def fail(message):
                if message['type'] == 'http.response.body':
                    raise RuntimeError('simulated disconnect')
                await send(message)

            await serve(response, scope, receive, fail)

        with patch.object(FileStore, 'open_video', observe_open):
            self.assertEqual(self.client.head(url).status_code, 200)
            self.assertTrue(files[0].closed)
            with patch.object(FileResponse, '__call__', serve_with_failed_send):
                with self.assertRaisesRegex(RuntimeError, 'simulated disconnect'):
                    self.client.get(url)
            self.assertTrue(files[1].closed)


class FolderUploadApiTests(UploadApiBase):
    def folder(self, paths=('src/main.py', 'docs/readme.md'), contents=(b'print(1)', b'hello'),
               name='project', session_id=None):
        return self.client.post(f'/api/sessions/{session_id or self.session.id}/files/folder',
                                data={'name': name, 'paths': list(paths)},
                                files=[('files', (path.rsplit('/', 1)[-1], body))
                                       for path, body in zip(paths, contents)])

    def test_folder_upload_single_reference_and_session_isolation(self):
        response = self.folder()
        self.assertEqual(response.status_code, 200, response.text)
        folder = response.json()['file']
        self.assertEqual(folder['kind'], 'folder')
        self.assertEqual(folder['count'], 2)
        self.assertEqual(folder['size'], 13)
        self.assertEqual(Path(folder['path']) / 'src/main.py',
                         self.session.directory / 'attachments' / f"{folder['id']}.folder" / 'src/main.py')
        self.assertEqual((Path(folder['path']) / 'src/main.py').read_bytes(), b'print(1)')
        self.assertEqual((Path(folder['path']) / 'docs/readme.md').read_bytes(), b'hello')
        url = f'/api/sessions/{self.session.id}/messages'
        self.assertEqual(self.send_message(url, json={'files': [folder['id']], 'content': 'inspect'}).status_code, 200)
        self.assertEqual(self.runtime.messages[-1].text,
                         f"文件夹附件：project，目录路径：{folder['path']}\n\ninspect")
        self.assertEqual(self.send_message(f'/api/sessions/{self.other.id}/messages',
                                          json={'files': [folder['id']]}).status_code, 404)
        self.assertEqual(self.folder(session_id='invalid').status_code, 404)

    def test_folder_bad_paths_and_collisions_no_leftovers(self):
        for paths in (('../escape',), ('/absolute',), ('a\\b',), ('a//b',),
                      ('a/./b',), ('a/../b',), ('a', 'a/b'), ('a/B', 'a/b'), ('a', 'a')):
            with self.subTest(paths=paths):
                result = self.folder(paths, tuple(b'x' for _ in paths))
                self.assertEqual(result.status_code, 400, result.text)
        self.assertEqual(self.folder(('a',), (b'',)).status_code, 400)
        self.assertEqual(self.folder(('a',), (b'x',), '../bad').status_code, 400)
        attachments = self.session.directory / 'attachments'
        self.assertFalse(attachments.exists() and list(attachments.iterdir()))

    def test_folder_accepts_file_larger_than_25_mib_and_keeps_total_limit(self):
        size = 26 * 1024 * 1024
        response = self.folder(('large.bin',), (b'x' * size,))
        self.assertEqual(response.status_code, 200, response.text)
        folder = response.json()['file']
        self.assertEqual(folder['size'], size)
        self.assertEqual((Path(folder['path']) / 'large.bin').stat().st_size, size)
        with patch('agent.storage.files.MAX_FOLDER_BYTES', 3):
            self.assertEqual(self.folder(('a', 'b'), (b'12', b'34')).status_code, 413)

    def test_folder_tamper_and_total_and_count_limits(self):
        from agent.storage.files import FileStore, MAX_FOLDER_FILES
        from io import BytesIO
        store = FileStore(self.session.directory)
        with patch('agent.storage.files.MAX_FOLDER_BYTES', 3):
            with self.assertRaises(ValueError):
                store.add_folder([BytesIO(b'12'), BytesIO(b'34')], ['a', 'b'], 'project')
        self.assertFalse(list(store.root.iterdir()))
        with self.assertRaises(ValueError):
            store.add_folder([BytesIO(b'x')] * (MAX_FOLDER_FILES + 1),
                             [f'{x}' for x in range(MAX_FOLDER_FILES + 1)], 'project')
        folder = self.folder().json()['file']
        url = f'/api/sessions/{self.session.id}/messages'
        child = Path(folder['path']) / 'docs/readme.md'
        child.unlink()
        child.symlink_to('/etc/hosts')
        self.assertEqual(self.send_message(url, json={'files': [folder['id']]}).status_code, 404)
        self.assertFalse(self.runtime.messages)


if __name__ == '__main__':
    unittest.main()
