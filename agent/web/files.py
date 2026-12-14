"""Upload and MP4 playback transport for session-owned opaque attachments."""
import asyncio
from contextlib import ExitStack

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from ..storage.files import FileStore, FileTooLarge

_VIDEO_HEADERS = {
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
                for name, value in _VIDEO_HEADERS.items():
                    headers[name] = value
            await send(message)

        # Acquire the descriptor inside the ASGI call so cancellation before
        # the response runs, failed sends, and HEAD all leave no descriptor open.
        with ExitStack() as stack:
            try:
                file, info = stack.enter_context(self.store.open_video(self.file_id))
            except FileNotFoundError as exc:
                raise HTTPException(404, "Video attachment not found", headers=_VIDEO_HEADERS) from exc
            response = FileResponse(
                f"/proc/self/fd/{file.fileno()}", stat_result=info,
                media_type=self.media_type, headers={"Content-Disposition": "inline"},
            )
            # Keep the process-local fd path inside FileResponse, not in a
            # server pathsend handler that may open it outside this lifetime.
            extensions = {key: value for key, value in scope.get("extensions", {}).items()
                          if key != "http.response.pathsend"}
            await response({**scope, "extensions": extensions}, receive, send_with_headers)


def file_router(sessions) -> APIRouter:
    router = APIRouter(prefix="/api/sessions/{session_id}/files")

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
            raise HTTPException(404, "Session not found", headers=_VIDEO_HEADERS) from exc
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
