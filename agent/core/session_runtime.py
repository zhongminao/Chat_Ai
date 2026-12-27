"""A session owns one execution queue and one independent cancellation scope."""
import queue
import threading
import uuid
from sqlite3 import Row

from .bus import EventBus
from .cancellation import RunCancelled
from .control import ExecutionControl
from .steering import InputDelivery
from .agent_factory import build_agent, build_state
from ..agentsessionstate.input import UserInput, normalize_input
from ..storage import reports
from ..storage.files import FileStore
from ..storage.web_messages import WebMessageReceipts, message_fingerprint
from ..agentsessionstate.commands import SwitchModel
from ..agentsessionstate.state import AgentState, StateUpdate
from ..agentsessionstate import transitions
from ..workflows.turn.nodes import TurnContinuation, TurnStreamInterrupted
from ..enterprise.attachments import prepare_message as prepare_sandbox_message
from ..enterprise.sandbox import Sandbox, WORKSPACE
from ..tools.approval import ApprovalGate
from ..tools.processes import ProcessSessions
from ..tools.questions import QuestionGate


class SessionBusy(ValueError):
    pass


class MessageIdConflict(ValueError):
    pass


class SessionRuntime:
    def __init__(self, registry, session_id: str):
        self.registry = registry
        self.bus = EventBus()
        self.session = registry.store.open(session_id, self.bus.publish)
        self.session.workspace.mkdir(exist_ok=True)
        self.meta = registry.store.metadata(session_id)
        enterprise = registry.config.enterprise
        settings = enterprise.sandbox if enterprise else None
        self.sandbox = Sandbox(settings, session_id, self.session.directory) if settings else None
        self.processes = self.sandbox or ProcessSessions(self.session.workspace)
        self.tool_workspace = WORKSPACE if enterprise else self.session.workspace
        records = self.session.events.read()
        self.parent_session_id = self.meta.get("parent_session_id")
        self.task_input = next((e["prompt"] for e in reversed(records) if e["type"] == "turn.started"), None)
        if self.parent_session_id:
            self.approvals = registry.get(self.parent_session_id).approvals
        else:
            mode = next((e["mode"] for e in reversed(records)
                         if e["type"] == "approval.mode.changed"), registry.config.approval_mode)
            self.approvals = ApprovalGate(mode, self.session.events.append)
        self.questions = QuestionGate(self.session.events.append, records)
        self.control = ExecutionControl()
        self.lock = threading.RLock()
        self.steering = InputDelivery(
            self.lock, self.session.events.append, records,
            inbox=lambda: registry.mailbox.list(session_id, unread_only=True, include_read_corrections=True),
            acknowledge=lambda identifier: registry.mailbox_read(session_id, identifier))
        self._agent_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state: AgentState | None = None
        self._agent = None
        self.queue = queue.Queue()
        self.busy = False
        self._web_receipts = WebMessageReceipts(registry.store.database, session_id)
        self._active_web_message_id: str | None = None
        self._active_account = None
        self.submitting = False
        self.closed = False
        self.worker = threading.Thread(target=self._worker, daemon=True, name=f"session-{session_id[:8]}")
        self.worker.start()

    @property
    def state(self) -> AgentState:
        with self._state_lock:
            if self._state is None:
                self._state = build_state(self.registry.config, self.meta, self.session.events.read(),
                                          self.tool_workspace, self.registry.catalog)
            return self._state

    def apply(self, update: StateUpdate) -> None:
        self.state.update(update)

    def dispatch(self, command: SwitchModel) -> dict:
        with self.lock:
            if self.busy or self.parent_session_id:
                raise SessionBusy('This session is running or is a read-only child session')
            catalog = self._agent.catalog if self._agent else self.registry.catalog
            target = catalog.resolve(command.provider, command.model, reasoning_effort=command.reasoning_effort)
            old = self.state['model']
            self.apply(transitions.switch_model(self.state, target.as_dict()))
            routes = catalog.providers.get(command.provider, {}).get("restore_model_routes", {})
            route = {"modelRouteExplicit": True} if command.model in routes else {}
            self.session.events.append('model.changed', old=old, new=self.state['model'], **route)
            return self.state['model']

    @property
    def agent(self):
        with self._agent_lock:
            if self._agent is None:
                self._agent = build_agent(self)
            return self._agent

    def enqueue(self, content):
        if self.parent_session_id:
            raise ValueError("Child sessions are read-only; delegate another task instead")
        self.start(self.agent.prepare_input(content))

    def _prepare_web_message(self, content, files):
        store = FileStore(self.session.directory)
        if self.registry.accounts and files:
            content, attachments = prepare_sandbox_message(store, self.sandbox, content, files)
            return content, [{k: v for k, v in record.items() if k != 'path'} for record in attachments], ()
        content, attachments = store.prepare_message(content, files)
        return content, attachments, FileStore.video_ids(attachments)

    def enqueue_web(self, identifier: str, content: str, images: list[str], files: list[str], *, account=None) -> dict:
        fingerprint = message_fingerprint(content, images, files)
        with self.lock:
            accounts = self.registry.accounts
            if accounts and (not account or account['id'] != self.meta.get('owner_id') or
                             not accounts.authorized(account)):
                raise PermissionError('Account access denied')
            if receipt := self._web_receipts.find(identifier):
                return self._web_ack(identifier, fingerprint, receipt)
            if self.parent_session_id:
                raise ValueError("Child sessions are read-only; delegate another task instead")
            if self.closed or self.busy:
                raise SessionBusy("This session is closed or already running")
            content, _, videos = self._prepare_web_message(content, files)
            # Resolve without taking the agent/registry lock under the session lock.
            identifiers = tuple(self.session.images.get(image)["id"] for image in images)
            value = UserInput(content, identifiers, client_message_id=identifier,
                              videos=videos)
            if receipt := self._web_receipts.reserve(identifier, fingerprint):
                return self._web_ack(identifier, fingerprint, receipt)
            self._active_account = account
            self.start(value)
            self._active_web_message_id = identifier
            return {"accepted": True, "client_message_id": identifier}

    def resume_web(self, run_id: str, failed_seq: int, *, account=None, admit=None) -> dict:
        with self.lock:
            accounts = self.registry.accounts
            if accounts and (not account or account['id'] != self.meta.get('owner_id') or
                             not accounts.authorized(account)):
                raise PermissionError('Account access denied')
            if self.parent_session_id:
                raise SessionBusy('子会话只供查看')
            log = self.session.events
            sequence, latest = log.view_snapshot()
            resumed = latest.get('turn.resumed', {})
            if resumed.get('runId') == run_id and resumed.get('failedSeq') == failed_seq:
                return {'accepted': True}
            failed = latest.get('turn.failed', {})
            boundary = max(latest.get(kind, {}).get('seq', 0) for kind in
                           ('turn.started', 'turn.resumed', 'turn.completed', 'turn.cancelled'))
            if (failed.get('seq') != failed_seq or failed.get('runId') != run_id
                    or not failed.get('recoverable') or failed_seq <= boundary):
                # An ACK can be lost across a restart or after a later manual resume.
                if resumed.get('seq', 0) > failed_seq and any(
                        event['type'] == 'turn.resumed' and event.get('runId') == run_id
                        and event.get('failedSeq') == failed_seq
                        for event in log.read(failed_seq, through=sequence)):
                    return {'accepted': True}
                raise SessionBusy('该轮次已经变更，无法继续这次中断')
            if self.closed or self.busy:
                raise SessionBusy('会话已关闭或正在运行')
            if admit:
                admit()
            continuation = TurnContinuation(run_id, failed['round'], failed['dispatchedTools'])
            log.append('turn.resumed', runId=run_id, failedSeq=failed_seq)
            self._active_account = account
            self._queue_turn(continuation, run_id=run_id)
            return {'accepted': True}

    def _web_ack(self, identifier: str, fingerprint: str, receipt: Row) -> dict:
        if receipt["fingerprint"] != fingerprint:
            raise MessageIdConflict("This client_message_id was already used for a different message")
        ack = {"accepted": True, "client_message_id": identifier}
        started = receipt["started_seq"]
        if started is None and identifier != self._active_web_message_id:
            # See an unprojected start (e.g. interrupted between journal and
            # SQLite writes) without projecting another active turn's deltas.
            started = next((event["seq"] for event in self.session.events.read(receipt["event_seq"])
                            if event["type"] == "turn.started" and event.get("clientMessageId") == identifier), None)
            if started is None:
                ack["interrupted"] = True
        if started is not None:
            ack["started_seq"] = started
        return ack

    def _accepting_run(self) -> str | None:
        if (self.busy and not self.closed and not self.submitting and not self.control.stopped
                and self.steering.accepting):
            return self.steering.run_id
        return None

    def guide_web(self, identifier: str, run_id: str, content: str, images: list[str], files: list[str], *,
                  account=None) -> dict:
        fingerprint = message_fingerprint(content, images, files)
        with self.lock:
            accounts = self.registry.accounts
            if accounts and (not account or account['id'] != self.meta.get('owner_id') or
                             not accounts.authorized(account)):
                raise PermissionError('Account access denied')
            if (sequence := self.steering.web_receipt(identifier, run_id, fingerprint)) is not None:
                return {'accepted': True, 'queued_seq': sequence}
            if self.parent_session_id or run_id != self._accepting_run():
                raise SessionBusy('当前轮次不再接受引导，请刷新后重试或发送新消息')
            formatted, attachments, videos = self._prepare_web_message(content, files)
            draft = {'content': content, 'files': attachments}
            assets = [self.session.images.get(image) for image in images]
            value = UserInput(formatted, tuple(asset['id'] for asset in assets),
                              videos=videos)
            sequence = self.steering.add(identifier, value, assets, run_id=run_id, fingerprint=fingerprint, draft=draft)
        self._wake_watch()
        return {'accepted': True, 'queued_seq': sequence}

    def withdraw_guidance(self, identifier: str) -> dict:
        self.steering.withdraw(identifier)
        return {'withdrawn': True}

    def urge_guidance(self, identifier: str) -> dict:
        with self.lock:
            run_id = None if self.parent_session_id else self._accepting_run()
            result = self.steering.mark_urgent(identifier, active_run_id=run_id)
            if result == 'already_applied':
                return {'accepted': True, 'already_applied': True}
            if result == 'accepted':
                return {'accepted': True}
            # Admission and setting the step's cancellation flag are atomic with
            # tool admission, model completion, input delivery and halt. Callbacks
            # run outside this lock: some acquire the watch condition.
            action, token = self.control.interrupt_target(None)
            notify = token.request_cancel("urgent_guidance") if token else None
        if notify:
            notify()
        if action == 'wake_watch':
            self._wake_watch()
        return {'accepted': True}

    def _wake_watch(self):
        # watch() evaluates its pending predicate with its condition held.
        if monitor := self.registry.monitors.get(self.session.id):
            monitor._wake()

    def send(self, content, message_id=None):
        """CLI sends immediately when idle, or queues guidance while running."""
        if self.parent_session_id:
            raise ValueError('子会话只供查看')
        value = self.agent.prepare_input(content)
        with self.lock:
            if self.closed:
                raise SessionBusy('会话已关闭')
            if message_id in self.steering.received:
                self.steering.add(message_id, value, [])
                return
            if self.busy:
                if not self.steering.accepting:
                    raise SessionBusy('正在停止或结束，请稍后重试')
                assets = [self.agent.images.get(image) for image in value.images]
                self.steering.add(message_id or uuid.uuid4().hex, value, assets)
                wake = True
            else:
                self.start(value)
                if message_id:
                    self.steering.received[message_id] = value
                wake = False
        if wake:
            self._wake_watch()

    def start(self, content):
        task_input = normalize_input(content).text if self.parent_session_id else None
        with self.lock:
            if self.closed or self.busy:
                raise SessionBusy("This session is closed or already running")
            if self.registry.accounts and not self._active_account:
                raise RuntimeError("Enterprise sessions must start through an authenticated Web account")
            self.task_input = task_input
            self._queue_turn(content)

    def _queue_turn(self, content, *, run_id=None):
        # Called with the session lock, including while publishing a resume.
        self.control.clear_stop()
        self.submitting = False
        self.steering.run_id = run_id
        self.steering.begin()
        self.busy = True
        self.queue.put(content)

    def stop(self) -> bool:
        with self.lock:
            if not self.busy:
                return False
            token = self.control.mark_stopped()
            self.steering.close()
            notify = token.request_cancel() if token else None
        # Cancellation callbacks may wake a monitor whose predicate uses this lock.
        if notify:
            notify()
        return True

    def submitted(self, content: str, run_id: str) -> str:
        path, rendered = reports.save(self.session, run_id, content)
        self.apply(transitions.report_saved(self.state, rendered, str(path)))
        self.session.events.append("report.submitted", runId=run_id, content=rendered, result_path=str(path))
        return rendered

    def begin_submit(self, context):
        """Atomically close guidance, then seal the final result against new mail."""
        with self.lock:
            if self.control.stopped:
                raise RunCancelled()
            if context:
                context.cancellation.raise_if_cancelled()
            received = self.steering.has_pending()
            if not received:
                self.steering.accepting = False
                self.submitting = True
            return received

    def release_submit(self):
        with self.lock:
            if not self.control.stopped:
                self.steering.begin()
            self.submitting = False

    def _worker(self):
        while True:
            content = self.queue.get()
            if content is None:
                try:
                    if self._agent is not None:
                        self._agent.close()
                    else:
                        self.processes.close()
                finally:
                    self.queue.task_done()
                return
            failure = None
            try:
                if self.registry.accounts:
                    with self.lock:
                        account = self._active_account
                    if not account or not self.registry.accounts.authorized(account):
                        raise PermissionError('Account or turn is no longer active')
                self.agent.run(content)
            except Exception as exc:
                failure = exc
            finally:
                try:
                    with self.lock:
                        run_id = self.steering.run_id
                        self.steering.close()
                        self.steering.run_id = None
                        self.busy = False
                        self._active_web_message_id = None
                        self._active_account = None
                        self.submitting = False
                        if failure is not None:
                            fields = {'runId': run_id} if run_id else {}
                            if isinstance(failure, TurnStreamInterrupted) and not self.parent_session_id:
                                continuation = failure.continuation
                                fields.update(recoverable=True, round=continuation.round,
                                              dispatchedTools=continuation.dispatched_tools)
                            reason = str(failure)
                            if fields.get("recoverable"):
                                reason += "可以继续本轮，无需重发消息。"
                            self.session.events.append("turn.failed", reason=reason, **fields)
                    if self.parent_session_id:
                        self.registry.finished(self)
                finally:
                    self.queue.task_done()
