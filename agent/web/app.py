import asyncio
from collections import deque
from contextlib import asynccontextmanager
import threading
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from ..core.session_registry import SessionRegistry
from ..enterprise.sandbox import SandboxUnavailable
from ..core.session_runtime import MessageIdConflict, SessionRuntime, SessionBusy
from ..core.steering import GuidanceConflict
from ..tools.questions import QuestionConflict, QuestionNotFound
from ..model.discovery import refresh_catalog
from ..agentsessionstate.commands import SwitchModel
from .images import image_router
from .files import file_router
from .workspace_files import workspace_file_router
from .enterprise import Account, forbid_guest, guard_session, stream_authorizer, router as account_router
from .events import EventStreamingResponse, mux_session_events, session_events
from .history import history_page
from .archive_search import search_archives
from .shutdown import shutdown_signals


MODEL_REFRESH_TIMEOUT = 5
MODEL_REFRESH_INTERVAL = 30
_model_refresh_lock = threading.Lock()
_model_refreshed_at = float("-inf")
GUEST_SESSIONS = 4
GUEST_MESSAGE_MAX = 8000
GUEST_TURNS = 8
ALL_GUEST_TURNS = 24
_guest_turns = deque()
_guest_lock = threading.Lock()


def check_guest_message(account, content):
    if not (account and 'guest' in account):
        return
    if len(content) > GUEST_MESSAGE_MAX:
        raise HTTPException(413, 'Guest messages are limited to 8000 characters')
    if not account['guest'].active():
        raise HTTPException(401, 'Guest access expired')
    with _guest_lock:
        now = monotonic()
        while _guest_turns and _guest_turns[0][0] <= now - 60:
            _guest_turns.popleft()
        if (len(_guest_turns) >= ALL_GUEST_TURNS or
                sum(owner == account['id'] for _, owner in _guest_turns) >= GUEST_TURNS):
            raise HTTPException(429, 'Guest inference limit reached; try again in a minute',
                                headers={'Retry-After': '60'})
        _guest_turns.append((now, account['id']))


class MessagePayload(BaseModel):
    content: str = ""
    images: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)


class SendMessageRequest(MessagePayload):
    client_message_id: UUID


class ResumeTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=128)
    failed_seq: StrictInt = Field(gt=0, le=2**53 - 1)


class SwitchModelRequest(BaseModel):
    provider: str
    model: str
    reasoning_effort: str | None = None


class ArchiveSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)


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
    enterprise = getattr(app.state.accounts, "settings", None)
    # Finish initial discovery before accepting new sessions, so fallback selection
    # never mistakes an uninitialized directory for an offline default provider.
    if catalog and (enterprise is None or enterprise.model_discovery):
        await asyncio.to_thread(refresh_catalog, catalog, timeout=MODEL_REFRESH_TIMEOUT)
    cleanup = None
    if enterprise:
        owners = await asyncio.to_thread(registry.orphaned_guest_owners)

        async def erase_orphans():
            while owners and not app.state.stopping.is_set():
                for owner in tuple(owners):
                    if await asyncio.to_thread(registry.erase_guest_sessions, owner):
                        owners.remove(owner)
                if owners:
                    await asyncio.sleep(2)

        if owners:
            cleanup = asyncio.create_task(erase_orphans())
    with shutdown_signals(app.state.stopping):
        try:
            yield
        finally:
            if cleanup:
                app.state.stopping.set()
                await cleanup
            if close_processes := getattr(registry, "close_processes", None):
                await asyncio.to_thread(close_processes)


registry = SessionRegistry()
session_store = registry.store
enterprise = registry.config.enterprise
app = FastAPI(title="chat_ai", lifespan=lifespan, openapi_url=None if enterprise else "/openapi.json")
app.state.accounts = registry.accounts if enterprise else None
app.state.revoke_account = registry.revoke_account if enterprise else None
app.state.revoke_guest = registry.revoke_guest if enterprise and enterprise.guests else None
app.state.session_store = session_store
app.state.file_uploads = bool(enterprise and enterprise.sandbox and enterprise.file_uploads)
frontend_dist = Path(__file__).parent / "frontend" / "dist"
app.mount("/assets", StaticFiles(directory=frontend_dist / "assets", check_dir=False), name="assets")
api = APIRouter(dependencies=[Depends(guard_session)])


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


for resource in (image_router, workspace_file_router):
    api.include_router(resource(session_store), dependencies=[Depends(forbid_guest)])
api.include_router(file_router(session_store, enterprise_registry=registry if enterprise else None))
api.include_router(account_router)


@app.get("/")
def index():
    index_path = frontend_dist / "index.html"
    if not index_path.is_file():
        raise HTTPException(503, "Frontend not built. Run npm ci && npm run build in agent/web/frontend.")
    return FileResponse(index_path, headers={"Cache-Control": "no-cache"})


@api.post("/api/sessions")
def create(account: Account = None):
    metadata = {"owner_id": account["id"]} if account else {}
    if account and 'guest' in account:
        with _guest_lock, registry.lock:
            if not account['guest'].active():
                raise HTTPException(401, 'Guest access expired')
            if len(session_store.list_summaries(account['id'])) >= GUEST_SESSIONS:
                raise HTTPException(429, 'Delete an existing guest session before creating another')
            session = registry.create(**metadata)
    else:
        session = registry.create(**metadata)
    return {"id": session.session.id, "model": session.meta["model"]}


@api.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    registry.delete(session_id)
    return {"deleted": True}


@api.patch("/api/sessions/{session_id}")
def update_session(session_id: str, request: UpdateSessionRequest):
    changes = session_store.update(session_id, **request.model_dump(exclude_unset=True))
    return {"id": session_id, **changes}


@api.get("/api/sessions")
def sessions(account: Account = None):
    result = session_store.list_summaries(account["id"]) if account else session_store.list_summaries()
    for item in result:
        rt = registry.items.get(item["id"])
        item["busy"] = bool(rt and rt.busy)
        if item["busy"]:
            item["status"] = "running"
    return {"sessions": result}


_archive_search_slots = threading.BoundedSemaphore(2)


@api.post("/api/archives/search")
def archive_search(request: ArchiveSearchRequest, account: Account = None):
    query = request.query.strip().casefold()
    if not query:
        raise HTTPException(400, 'Enter a search term')
    if not _archive_search_slots.acquire(blocking=False):
        raise HTTPException(429, 'Archive search is busy; retry shortly')
    try:
        result = search_archives(session_store, account['id'] if account else None, query)
        return JSONResponse({'ids': result}, headers={'Cache-Control': 'no-store'})
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(500, 'Archive search failed') from exc
    finally:
        _archive_search_slots.release()


@api.get("/api/sessions/{session_id}/watch")
async def watch(session_id: str, cursor: int | None = None, timeout: float = Query(0, ge=0, le=30)):
    def poll():
        # Lookup can wait for database/registry locks too; keep all of it off
        # the event loop so one busy session cannot freeze HTTP and shutdown.
        directory_for(session_id)
        return registry.monitor(session_id).watch(cursor, timeout)

    return await asyncio.to_thread(poll)


@api.get("/api/sessions/{session_id}/processes")
def background_processes(session_id: str):
    return {"processes": registry.background_processes(session_id)}


@api.post("/api/sessions/{session_id}/processes/{process_id}/stop")
def stop_process(session_id: str, process_id: str):
    return {"stopped": registry.stop_process(session_id, process_id)}


@api.get("/api/sessions/{session_id}/questions")
def pending_questions(session_id: str):
    return runtime(session_id).questions.snapshot()


@api.post("/api/sessions/{session_id}/questions/{question_id}/answer")
def answer_question(session_id: str, question_id: str, request: QuestionAnswerRequest):
    # Child sessions are read-only for general input, not for explicit answers.
    try:
        return runtime(session_id).questions.answer(question_id, **request.model_dump())
    except QuestionNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except QuestionConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@api.get("/api/sessions/{session_id}/approvals")
def approvals(session_id: str):
    return runtime(session_id).approvals.snapshot()


@api.post("/api/sessions/{session_id}/approvals/{approval_id}")
def decide_approval(session_id: str, approval_id: str, request: ApprovalDecisionRequest):
    gate = runtime(session_id).approvals
    try:
        gate.resolve(approval_id, request.approved)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return gate.snapshot()


@api.post("/api/sessions/{session_id}/access")
def access_mode(session_id: str, request: AccessModeRequest, account: Account = None):
    if account and not registry.tools_enabled:
        forbid_guest(account)
        raise HTTPException(503, 'Isolated execution is not available in this pilot')
    gate = runtime(session_id).approvals
    try:
        gate.set_mode(request.mode)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return gate.snapshot()


@api.get("/api/models")
def models(account: Account = None, refresh: bool = False):
    global _model_refreshed_at
    catalog = registry.catalog
    if not account:
        refresh_catalog(catalog, timeout=MODEL_REFRESH_TIMEOUT)
    elif refresh and app.state.accounts.settings.model_discovery and _model_refresh_lock.acquire(blocking=False):
        try:
            if monotonic() - _model_refreshed_at >= MODEL_REFRESH_INTERVAL:
                refresh_catalog(catalog, timeout=MODEL_REFRESH_TIMEOUT)
                _model_refreshed_at = monotonic()
        finally:
            _model_refresh_lock.release()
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


@api.post("/api/sessions/{session_id}/model")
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


def check_message_attachments(account, message):
    if account and (message.images or (message.files and not app.state.file_uploads)):
        raise HTTPException(400, 'These attachments are not available in this enterprise session')


@app.exception_handler(SandboxUnavailable)
async def sandbox_unavailable(request: Request, exc: SandboxUnavailable):
    return JSONResponse(status_code=503, content={'detail': '会话沙箱暂不可用，未发送附件'})


@api.post("/api/sessions/{session_id}/messages")
def send(session_id: str, message: SendMessageRequest, account: Account = None):
    """Accept one normal send per UUID. An ACK may include its real started_seq.

    An ACK with interrupted=true denotes an earlier accepted attempt lost before
    turn.started; retrying that UUID never executes it again. A busy rejection
    for a new UUID does not consume that UUID or steer the running turn.
    """
    check_message_attachments(account, message)
    check_guest_message(account, message.content)
    try:
        return runtime(session_id).enqueue_web(str(message.client_message_id), message.content, message.images, message.files,
                                               **({'account': account} if account else {}))
    except PermissionError as exc:
        raise HTTPException(403, 'Account access denied') from exc


@api.post('/api/sessions/{session_id}/resume')
def resume(session_id: str, request: ResumeTurnRequest, account: Account = None):
    try:
        return runtime(session_id).resume_web(request.run_id, request.failed_seq, account=account,
                                              admit=lambda: check_guest_message(account, ''))
    except PermissionError as exc:
        raise HTTPException(403, 'Account access denied') from exc


@api.post('/api/sessions/{session_id}/guidance')
def guide(session_id: str, message: GuidanceRequest, account: Account = None):
    check_message_attachments(account, message)
    check_guest_message(account, message.content)
    try:
        return runtime(session_id).guide_web(message.message_id, message.run_id, message.content,
                                             message.images, message.files, **({'account': account} if account else {}))
    except PermissionError as exc:
        raise HTTPException(403, 'Account access denied') from exc


@api.delete('/api/sessions/{session_id}/guidance/{message_id:path}')
def withdraw_guidance(session_id: str, message_id: str):
    return runtime(session_id).withdraw_guidance(message_id)


@api.post('/api/sessions/{session_id}/guidance/{message_id:path}/urgent')
def urge_guidance(session_id: str, message_id: str):
    return runtime(session_id).urge_guidance(message_id)


@api.post("/api/sessions/{session_id}/control/stop")
def stop(session_id: str):
    return {"stopped": runtime(session_id).stop()}


@api.get("/api/sessions/{session_id}/history")
def history(session_id: str, before: int | None = Query(None, ge=1),
            through: int | None = Query(None, ge=0)):
    directory_for(session_id)
    if (before is None) != (through is None):
        raise HTTPException(400, "before and through must be supplied together")
    return history_page(session_store.open(session_id).events, before=before, through=through)


@api.get("/api/sessions/{session_id}/events")
async def events(session_id: str, request: Request, after: int = Query(0, ge=0), account: Account = None):
    rt = await asyncio.to_thread(runtime, session_id)
    try:
        cursor = int(request.headers.get('last-event-id', after))
        if cursor < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(400, 'Last-Event-ID must be a non-negative integer') from None
    return EventStreamingResponse(
        session_events(rt, request, cursor, stopping=getattr(app.state, 'stopping', None),
                       allowed=stream_authorizer(request, account)),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-store' if account else 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@api.get("/api/session-stream")
async def session_stream(request: Request, cursor: list[str] = Query(...), account: Account = None):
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
    def lookup(session_id: str):
        # Authorize each multiplex target before creating a runtime or subscription.
        if account and not session_store.owns(session_id, account['id']):
            raise FileNotFoundError(session_id)
        return runtime(session_id)

    return EventStreamingResponse(
        mux_session_events(lookup, cursors, stopping=getattr(app.state, 'stopping', None),
                           allowed=stream_authorizer(request, account)),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-store' if account else 'no-cache', 'X-Accel-Buffering': 'no'},
    )


app.include_router(api)
