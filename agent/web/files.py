"""Session-owned uploads, local video playback and enterprise Pod downloads."""
import asyncio
from contextlib import ExitStack
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import MutableHeaders, UploadFile as FormUpload
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from ..storage.files import FileStore, FileTooLarge, safe_filename
from ..enterprise import attachments
from ..enterprise.artifacts import ArtifactTooLarge, artifact_parts
from .enterprise import Account

_FILE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
}


class _VideoPlaybackResponse(Response):
    def __init__(self, store: FileStore, file_id: str):
        super().__init__(media_type="video/mp4")
        self.store = store
        self.file_id = file_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            # FileResponse builds its own plain-text response for Range errors.
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _FILE_HEADERS.items():
                    headers[name] = value
            await send(message)

        # Acquire the descriptor inside the ASGI call so cancellation before
        # the response runs, failed sends, and HEAD all leave no descriptor open.
        with ExitStack() as stack:
            try:
                file, info = stack.enter_context(self.store.open_video(self.file_id))
            except FileNotFoundError as exc:
                raise HTTPException(404, "Video attachment not found", headers=_FILE_HEADERS) from exc
            response = FileResponse(
                f"/proc/self/fd/{file.fileno()}", stat_result=info,
                media_type=self.media_type, headers={"Content-Disposition": "inline"},
            )
            # Keep the process-local fd path inside FileResponse, not in a
            # server pathsend handler that may open it outside this lifetime.
            extensions = {key: value for key, value in scope.get("extensions", {}).items()
                          if key != "http.response.pathsend"}
            await response({**scope, "extensions": extensions}, receive, send_with_headers)


def check_files(request: Request):
    if not request.app.state.file_uploads:
        raise HTTPException(403, 'Enterprise file transfers are not available')


class _BodyLengthError(MultiPartException):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


async def _bounded_body(request, length):
    try:
        async for chunk in request.stream():
            length -= len(chunk)
            if length < 0:
                raise _BodyLengthError(413, 'Request exceeds Content-Length')
            yield chunk
    except ClientDisconnect as exc:
        raise _BodyLengthError(400, 'Incomplete request body') from exc
    if length:
        raise _BodyLengthError(400, 'Incomplete request body')


class _UploadParser(MultiPartParser):
    complete = False

    def on_end(self):
        self.complete = True

    async def parse(self):
        try:
            form = await super().parse()
            if not self.complete:
                raise MultiPartException('Incomplete multipart upload')
            return form
        except BaseException:
            # Starlette cleans up its parser/OS errors, but not cancelled or truncated forms.
            for spool in self._files_to_close_on_error:
                spool.close()
            raise


def _authorized_runtime(registry, session_id, account, request):
    # Caller holds the registry lock; do not instantiate a runtime on either transfer route.
    ingress_active = request.scope.get('state', {}).get('enterprise_file_session_active')
    if not account or not registry.accounts.authorized(account) or (ingress_active and not ingress_active()):
        raise HTTPException(403, 'Account access denied')
    if not registry.store.owns(session_id, account['id']):
        raise HTTPException(404, 'Session not found')
    runtime = registry.items.get(session_id)
    if 'guest' in account and (runtime is None or runtime.closed):
        raise HTTPException(404, 'Session not found')
    return runtime


# No body fields on the enterprise route: authorize and bound the request before parsing multipart.
def file_router(sessions, *, enterprise_registry=None) -> APIRouter:
    router = APIRouter(prefix="/api/sessions/{session_id}/files")

    if enterprise_registry is not None:
        registry = enterprise_registry

        @router.post('', dependencies=[Depends(check_files)])
        async def upload_enterprise(session_id: str, request: Request, account: Account):
            try:
                length = attachments.upload_content_length(request.headers)
            except FileTooLarge as exc:
                raise HTTPException(413, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(411, str(exc)) from exc
            if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'multipart/form-data':
                raise HTTPException(400, 'Expected a multipart file upload')
            parser = _UploadParser(request.headers, _bounded_body(request, length), max_files=1, max_fields=0)
            try:
                form = await parser.parse()
            except _BodyLengthError as exc:
                raise HTTPException(exc.status, exc.message) from exc
            except (MultiPartException, MultipartParseError) as exc:
                raise HTTPException(400, 'Invalid multipart file upload') from exc

            def save(file):
                # Serialize the check/write with session deletion and guest retirement.
                with registry.lock:
                    _authorized_runtime(registry, session_id, account, request)
                    return attachments.upload(FileStore(sessions.path(session_id)), file.file, file.filename or 'file')

            try:
                file = form.get('file')
                if not isinstance(file, FormUpload):
                    raise HTTPException(400, 'Expected one file')
                # Wait for the worker before closing its spool even on a cancelled request.
                record = await anyio.to_thread.run_sync(save, file)
            except FileTooLarge as exc:
                raise HTTPException(413, str(exc)) from exc
            finally:
                await form.close()
            record.pop('path', None)
            return {'file': record}

        @router.get('/artifact', dependencies=[Depends(check_files)])
        def download_artifact(session_id: str, path: str, request: Request, account: Account):
            with registry.lock:
                runtime = _authorized_runtime(registry, session_id, account, request)
            if runtime is None or runtime.closed or runtime.sandbox is None:
                raise HTTPException(404, 'Artifact not found')
            try:
                name = quote(safe_filename(artifact_parts(path)[-1]), safe='')
                data = runtime.sandbox.export_artifact(path)
            except ArtifactTooLarge:
                data = None
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(404, 'Artifact not found') from exc
            with registry.lock:
                if _authorized_runtime(registry, session_id, account, request) is not runtime or runtime.closed:
                    raise HTTPException(404, 'Artifact not found')
            if data is None:
                raise HTTPException(413, 'Artifact exceeds 4 MiB')
            return Response(data, media_type='application/octet-stream', headers={
                **_FILE_HEADERS, 'Content-Disposition': f"attachment; filename*=UTF-8''{name}",
            })

        # No enterprise video playback or folder upload endpoints.
        return router

    @router.head("/{file_id}/video", include_in_schema=False)
    @router.get("/{file_id}/video", response_class=FileResponse,
                responses={200: {"content": {"video/mp4": {}}}})
    def playback(session_id: str, file_id: str) -> Response:
        try:
            directory = sessions.path(session_id)
            # SessionStore.path resolves symlinks, including sibling sessions.
            if directory.name != session_id:
                raise FileNotFoundError(session_id)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(404, "Session not found", headers=_FILE_HEADERS) from exc
        return _VideoPlaybackResponse(FileStore(directory), file_id)

    @router.post("")
    async def upload(session_id: str, file: UploadFile):
        try:
            store = FileStore(sessions.path(session_id))
            try:
                record = await asyncio.to_thread(store.add, file.file, file.filename or "file")
                return {"file": record}
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, "Session not found") from exc
        finally:
            await file.close()

    @router.post("/folder")
    async def upload_folder(session_id: str, name: str = Form(...),
                            files: list[UploadFile] = File(...),
                            paths: list[str] = Form(...)):
        try:
            store = FileStore(sessions.path(session_id))
            try:
                record = await asyncio.to_thread(store.add_folder, [file.file for file in files], paths, name)
                return {"file": record}
            except FileTooLarge as exc:
                raise HTTPException(413, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, "Session not found") from exc
        finally:
            for file in files:
                await file.close()

    return router
