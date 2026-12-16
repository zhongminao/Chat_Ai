import asyncio
from contextlib import asynccontextmanager
import threading
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from ..core.session_registry import SessionRegistry
from ..core.session_runtime import MessageIdConflict, SessionRuntime, SessionBusy
from ..core.steering import GuidanceConflict
from ..tools.questions import QuestionConflict, QuestionNotFound
from ..model.discovery import refresh_catalog
from ..agentsessionstate.commands import SwitchModel
from .images import image_router
from .files import file_router
from .workspace_files import workspace_file_router
from .events import MuxStreamingResponse, mux_session_events, session_events
from .history import history_page
from .shutdown import shutdown_signals


MODEL_REFRESH_TIMEOUT = 5


class MessagePayload(BaseModel):
    content: str = ""
    images: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)


class SendMessageRequest(MessagePayload):
    client_message_id: UUID


class SwitchModelRequest(BaseModel):
    provider: str
    model: str
    reasoning_effort: str | None = None


class UpdateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Omission is allowed; explicit null still fails validation of these non-null types.
    title: str = None
    pinned: StrictBool = None
    archived: StrictBool = None

    @model_validator(mode="after")
    def require_changes(self):
        if not self.model_fields_set:
            raise ValueError("需要提供 title、pinned 或 archived")
        return self


class GuidanceRequest(MessagePayload):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=128)
    message_id: str = Field(min_length=1, max_length=128)


class ApprovalDecisionRequest(BaseModel):
    approved: StrictBool


class QuestionAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option_index: StrictInt | None = None
    text: StrictStr | None = Field(None, max_length=4000)


class AccessModeRequest(BaseModel):
    mode: Literal["audit", "full_access"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A fresh token per lifespan also supports repeated embedded/TestClient runs.
    app.state.stopping = threading.Event()
    catalog = getattr(registry, "catalog", None)
    # Finish initial discovery before accepting new sessions, so fallback selection
    # never mistakes an uninitialized directory for an offline default provider.
    if catalog:
        await asyncio.to_thread(refresh_catalog, catalog, timeout=MODEL_REFRESH_TIMEOUT)
    with shutdown_signals(app.state.stopping):
        try:
            yield
        finally:
            if close_processes := getattr(registry, "close_processes", None):
                await asyncio.to_thread(close_processes)


app = FastAPI(title="chat_ai", lifespan=lifespan)
frontend_dist = Path(__file__).parent / "frontend" / "dist"
app.mount("/assets", StaticFiles(directory=frontend_dist / "assets", check_dir=False), name="assets")
registry = SessionRegistry()
session_store = registry.store


@app.exception_handler(GuidanceConflict)
@app.exception_handler(MessageIdConflict)
@app.exception_handler(SessionBusy)
@app.exception_handler(ValueError)
@app.exception_handler(FileNotFoundError)
async def business_error(request: Request, exc: Exception):
    missing = isinstance(exc, FileNotFoundError)
    detail = "Session not found" if missing and str(exc) == request.path_params.get("session_id") else str(exc)
    conflict = isinstance(exc, (SessionBusy, MessageIdConflict, GuidanceConflict))
    return JSONResponse(status_code=404 if missing else 409 if conflict else 400, content={"detail": detail})


def directory_for(session_id: str) -> Path:
    return session_store.path(session_id)

def runtime(session_id: str) -> SessionRuntime:
    return registry.get(session_id)


app.include_router(image_router(session_store))
app.include_router(file_router(session_store))
app.include_router(workspace_file_router(session_store))


@app.get("/")
def index():
    index_path = frontend_dist / "index.html"
    if not index_path.is_file():
        raise HTTPException(503, "Frontend not built. Run npm ci && npm run build in agent/web/frontend.")
    return FileResponse(index_path, headers={"Cache-Control": "no-cache"})


@app.post("/api/sessions")
def create():
    return {"id": registry.create().session.id}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    registry.delete(session_id)
    return {"deleted": True}


@app.patch("/api/sessions/{session_id}")
def update_session(session_id: str, request: UpdateSessionRequest):
    changes = session_store.update(session_id, **request.model_dump(exclude_unset=True))
    return {"id": session_id, **changes}


@app.get("/api/sessions")
def sessions():
    result = session_store.list_summaries()
    for item in result:
        rt = registry.items.get(item["id"])
        item["busy"] = bool(rt and rt.busy)
        if item["busy"]:
            item["status"] = "running"
    return {"sessions": result}


@app.get("/api/sessions/{session_id}/watch")
async def watch(session_id: str, cursor: int | None = None, timeout: float = Query(0, ge=0, le=30)):
    def poll():
        # Lookup can wait for database/registry locks too; keep all of it off
        # the event loop so one busy session cannot freeze HTTP and shutdown.
        directory_for(session_id)
        return registry.monitor(session_id).watch(cursor, timeout)

    return await asyncio.to_thread(poll)


@app.get("/api/sessions/{session_id}/processes")
def background_processes(session_id: str):
    return {"processes": registry.background_processes(session_id)}


@app.post("/api/sessions/{session_id}/processes/{process_id}/stop")
def stop_process(session_id: str, process_id: str):
    return {"stopped": registry.stop_process(session_id, process_id)}


@app.get("/api/sessions/{session_id}/questions")
def pending_questions(session_id: str):
    return runtime(session_id).questions.snapshot()


@app.post("/api/sessions/{session_id}/questions/{question_id}/answer")
def answer_question(session_id: str, question_id: str, request: QuestionAnswerRequest):
    # Child sessions are read-only for general input, not for explicit answers.
    try:
        return runtime(session_id).questions.answer(question_id, **request.model_dump())
    except QuestionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except QuestionConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/sessions/{session_id}/approvals")
def approvals(session_id: str):
    return runtime(session_id).approvals.snapshot()


@app.post("/api/sessions/{session_id}/approvals/{approval_id}")
def decide_approval(session_id: str, approval_id: str, request: ApprovalDecisionRequest):
    gate = runtime(session_id).approvals
    try:
        gate.resolve(approval_id, request.approved)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return gate.snapshot()


@app.post("/api/sessions/{session_id}/access")
def access_mode(session_id: str, request: AccessModeRequest):
    gate = runtime(session_id).approvals
    try:
        gate.set_mode(request.mode)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return gate.snapshot()


@app.get("/api/models")
def models():
    catalog = registry.catalog
    refresh_catalog(catalog, timeout=MODEL_REFRESH_TIMEOUT)
    return {"defaultModel": catalog.new_session_default().as_dict(), "models": [
        {"provider": provider, "displayName": data.get("display_name", provider),
         "models": [{"id": item["id"], "name": item.get("name", item["id"]),
                    "enabled": item.get("enabled", True),
                    "vision": catalog.supports_vision({"provider": provider, "name": item["id"]}),
                    **({"video": True} if catalog.supports_video({"provider": provider, "name": item["id"]}) else {}),
                    **({"dedicated_route": True} if item.get("dedicated_route") is True else {}),
                    **{key: item[key] for key in ("default_reasoning_effort", "chat_completions",
                                                    "context_window", "input_modalities") if key in item},
                    **({"reasoning_efforts": levels} if (levels := catalog.reasoning_efforts(provider, item["id"])) else {})}
                    for item in catalog.models_for(provider)]}
        for provider, data in catalog.providers.items() if catalog.models_for(provider)
    ]}


@app.post("/api/sessions/{session_id}/model")
def switch_model(session_id: str, request: SwitchModelRequest):
    rt = runtime(session_id)
    with rt.lock:
        try:
            model = rt.dispatch(
                SwitchModel(provider=request.provider, model=request.model, reasoning_effort=request.reasoning_effort)
            )
        except RuntimeError as exc:
            raise HTTPException(400, str(exc))
    return {"model": model}


@app.post("/api/sessions/{session_id}/messages")
def send(session_id: str, message: SendMessageRequest):
    """Accept one normal send per UUID. An ACK may include its real started_seq.

    An ACK with interrupted=true denotes an earlier accepted attempt lost before
    turn.started; retrying that UUID never executes it again. A busy rejection
    for a new UUID does not consume that UUID or steer the running turn.
    """
    return runtime(session_id).enqueue_web(str(message.client_message_id), message.content, message.images, message.files)


@app.post('/api/sessions/{session_id}/guidance')
def guide(session_id: str, message: GuidanceRequest):
    return runtime(session_id).guide_web(message.message_id, message.run_id,
                                         message.content, message.images, message.files)


@app.delete('/api/sessions/{session_id}/guidance/{message_id:path}')
def withdraw_guidance(session_id: str, message_id: str):
    return runtime(session_id).withdraw_guidance(message_id)


@app.post('/api/sessions/{session_id}/guidance/{message_id:path}/urgent')
def urge_guidance(session_id: str, message_id: str):
    return runtime(session_id).urge_guidance(message_id)


@app.post("/api/sessions/{session_id}/control/stop")
def stop(session_id: str):
    return {"stopped": runtime(session_id).stop()}


@app.get("/api/sessions/{session_id}/history")
def history(session_id: str, before: int | None = Query(None, ge=1),
            through: int | None = Query(None, ge=0)):
    directory_for(session_id)
    if (before is None) != (through is None):
        raise HTTPException(400, "before and through must be supplied together")
    return history_page(session_store.open(session_id).events, before=before, through=through)


@app.get("/api/sessions/{session_id}/events")
async def events(session_id: str, request: Request, after: int = Query(0, ge=0)):
    rt = await asyncio.to_thread(runtime, session_id)
    try:
        cursor = int(request.headers.get('last-event-id', after))
        if cursor < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(400, 'Last-Event-ID must be a non-negative integer') from None
    return StreamingResponse(
        session_events(rt, request, cursor, stopping=getattr(app.state, "stopping", None)), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/session-stream")
async def session_stream(cursor: list[str] = Query(...)):
    cursors: dict[str, int] = {}
    try:
        for value in cursor:
            session_id, _, sequence = value.partition(':')
            if (not session_id or session_id in cursors
                    or not sequence.isascii() or not sequence.isdecimal()):
                raise ValueError
            cursors[session_id] = int(sequence)
    except ValueError:
        raise HTTPException(400, 'Expected one cursor=<session-id>:<nonnegative integer> per session') from None
    return MuxStreamingResponse(
        mux_session_events(runtime, cursors, stopping=getattr(app.state, 'stopping', None)),
        media_type='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
