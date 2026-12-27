"""Session lookup, child creation and the agent producer for the generic monitor."""
import json
import logging
from subprocess import TimeoutExpired
import threading
from contextlib import ExitStack
from pathlib import Path

from .monitor import Monitor
from .session_runtime import SessionBusy, SessionRuntime
from ..enterprise.accounts import Accounts
from ..enterprise.sandbox import Sandbox
from ..enterprise.settings import is_guest_owner
from ..storage.session import SessionStore
from ..storage.agent_to_agent_mailbox import AgentToAgentMailbox
from ..storage import reports
from ..agentsessionstate.config import load
from ..agentsessionstate.input import UserInput
from ..model.catalog import ModelCatalog


logger = logging.getLogger(__name__)


class SessionRegistry:
    def __init__(self, config=None):
        self.config = config or load()
        self.catalog = ModelCatalog(self.config.providers_file)
        enterprise = self.config.enterprise
        self.store = SessionStore(self.config.storage_dir, issuer=enterprise.issuer if enterprise else None)
        self.accounts = Accounts(self.store.database, enterprise) if enterprise else None
        self.mailbox = AgentToAgentMailbox(self.store.database)
        self.items: dict[str, SessionRuntime] = {}
        self.monitors: dict[str, Monitor] = {}
        self.lock = threading.RLock()

    @property
    def tools_enabled(self):
        return not self.config.enterprise or self.config.enterprise.sandbox is not None

    def get(self, session_id: str) -> SessionRuntime:
        with self.lock:
            if session_id not in self.items:
                # A guest session is live only in the process that created it.
                if self.accounts and is_guest_owner(self.store.metadata(session_id).get('owner_id')):
                    raise FileNotFoundError(session_id)
                self.items[session_id] = SessionRuntime(self, session_id)
            return self.items[session_id]

    def create(self, **metadata) -> SessionRuntime:
        with self.lock:
            if not metadata.get("parent_session_id") and not metadata.get("model"):
                metadata["model"] = self.catalog.new_session_default().as_dict()
            if model := metadata.get("model"):
                provider = self.catalog.providers.get(model["provider"], {})
                if model["name"] in provider.get("restore_model_routes", {}):
                    metadata["modelRouteExplicit"] = True
            identifier = self.store.create(**metadata).id
            self.items[identifier] = SessionRuntime(self, identifier)
            return self.items[identifier]

    def monitor(self, session_id: str) -> Monitor:
        with self.lock:
            if session_id not in self.monitors:
                self.store.path(session_id)
                monitor = Monitor(self.store, session_id)
                for child_id in self.store.children(session_id):
                    child = self.items.get(child_id)
                    state = {"kind": "agent", "session_id": child_id,
                             "title": self.store.metadata(child_id).get("title", "子 agent")}
                    if child and child.busy:
                        state["status"] = "running"
                    else:
                        state.update(self._result(child_id))
                    monitor.update(f"agent:{child_id}", **state)
                self.monitors[session_id] = monitor
            return self.monitors[session_id]

    def _result(self, session_id: str) -> dict:
        session = self.store.open(session_id)
        records = session.events.read()
        submitted = next((e for e in reversed(records) if e["type"] == "report.submitted"), None)
        if submitted:
            path = Path(submitted.get("result_path", ""))
            if not path.is_file():
                path, _ = reports.save(session, submitted.get("runId") or str(submitted["seq"]),
                                       submitted["content"])
            return {"status": "completed", "result_path": str(path.resolve())}
        last = next((e for e in reversed(records) if e["type"] in {"turn.failed", "turn.cancelled"}), {})
        return {"status": "cancelled" if last.get("type") == "turn.cancelled" else "failed",
                "error": last.get("reason", "Execution was interrupted before submitting a report."),
                "events_path": str(session.events.path.resolve())}

    def delegate(self, parent_id: str, user_prompt: str) -> str:
        if self.store.issuer:
            raise RuntimeError('Isolated execution is not available in this pilot')
        if not isinstance(user_prompt, str) or not user_prompt.strip():
            raise ValueError("user_prompt must be non-empty text")
        parent = self.get(parent_id)
        monitor = self.monitor(parent_id)
        child = self.create(parent_session_id=parent_id,
                            model=dict(parent.state["model"]), title=" ".join(user_prompt.split())[:40])
        monitor.update(f"agent:{child.session.id}", kind="agent", session_id=child.session.id,
                       title=child.meta["title"], status="running")
        execution = parent.state["execution"]
        parent.session.events.append("agent.created", session_id=child.session.id,
                                     runId=execution["id"] if execution else None)
        child.start(UserInput(user_prompt))
        return json.dumps({"id": f"agent:{child.session.id}", "session_id": child.session.id,
                           "status": "running", "hint": "子任务已在后台独立运行。需要查看状态时调用 watch() 获取全部资源快照。"
                           "返回的 cursor 是当前主会话全部监控资源的版本号，不是 agent 编号；"
                           "等待变化时原样传入最近一次 watch 的 cursor，timeout 按需要选择，最多 86400 秒（1 天）；有变化会提前返回。"
                           "每次使用最新返回的 cursor；超时没有变化时保持不变。"
                           "completed 时读取 result_path；failed/cancelled 时检查 error，按需分段读取 events_path 核对已执行工作。"
                           "停止当前回复不会停止子任务；结果不会自动写入主对话。"}, ensure_ascii=False)

    def finished(self, child: SessionRuntime):
        self.monitor(child.parent_session_id).update(
            f"agent:{child.session.id}", kind="agent", session_id=child.session.id,
            title=child.meta.get("title", "子 agent"), **self._result(child.session.id))

    def _mailbox_resource(self, session_id: str) -> None:
        self.monitor(session_id).update(
            f"mailbox:{session_id}", kind="mailbox", session_id=session_id,
            unread_count=self.mailbox.unread_count(session_id),
            latest_id=self.mailbox.latest_id(session_id))

    def inspect_agent(self, sender_id: str, child_id: str) -> dict:
        if self.store.metadata(child_id).get("parent_session_id") != sender_id:
            raise PermissionError('can only inspect your own child')
        child = self.get(child_id)
        with child.lock:
            return {"session_id": child_id, "running": child.busy and not child.control.stopped,
                    "task_input": child.task_input, "latest_correction": child.steering.latest_correction,
                    **child.control.inspect()}

    def notify_agent(self, sender_id: str, recipient_id: str, content: str,
                     cc=(), kind='notification', interrupt=False, step_id=None) -> dict:
        """Call with the authenticated runtime's sender ID, never a model-supplied ID."""
        if not isinstance(recipient_id, str) or not recipient_id:
            raise ValueError("recipient must be a session ID")
        if not isinstance(cc, (list, tuple)) or not all(isinstance(item, str) for item in cc):
            raise ValueError("cc must be a sequence of session IDs")
        cc = tuple(cc)
        if type(interrupt) is not bool or (step_id is not None and
                                            (not interrupt or not isinstance(step_id, str) or not step_id)):
            raise ValueError('step_id requires interrupt=true')
        if kind not in {'notification', 'feedback'}:
            raise ValueError('invalid mail kind')
        if interrupt and (cc or kind != 'notification' or
                          self.store.metadata(recipient_id).get('parent_session_id') != sender_id):
            raise PermissionError('can only interrupt one direct child')
        token = None
        # Lock all target runtimes in stable order against concurrent submit/stop.
        with self.lock:
            with ExitStack() as locks:
                targets = sorted(set((recipient_id, *cc)))
                for target in targets:
                    runtime = self.get(target)
                    locks.enter_context(runtime.lock)
                    if runtime.parent_session_id and (runtime.closed or runtime.submitting or
                                                      not runtime.busy or not runtime.steering.accepting or
                                                      runtime.control.stopped):
                        raise SessionBusy('子 agent 正在提交或停止，无法投递留言')
                if interrupt:
                    action, token = self.items[recipient_id].control.interrupt_target(step_id)
                result = self.mailbox.send(sender_id, recipient_id, content, cc=cc,
                                           kind='correction' if interrupt else kind)
                if interrupt:
                    result['action'] = action
            # watch() holds the monitor condition while checking runtime input.
            # Release every runtime lock before acquiring that condition.
            # Keep registry serialization so mailbox snapshots stay ordered.
            for target in targets:
                self._mailbox_resource(target)
        if token:
            token.cancel("parent_correction")
        return result

    def mailbox_list(self, session_id: str, unread_only: bool = False) -> list[dict]:
        return self.mailbox.list(session_id, unread_only)

    def mailbox_read(self, session_id: str, message_id: str) -> dict:
        with self.lock:
            sender = self.monitor(self.mailbox.sender_for_delivery(session_id, message_id))
            # Serialize the acknowledgement with admission to this sender's watch.
            with sender.condition:
                result, newly_read = self.mailbox.read_with_ack(session_id, message_id)
                if newly_read:
                    sender.record_read_receipt(result['id'], session_id)
            if newly_read:
                self._mailbox_resource(session_id)
        return result

    def mailbox_unread_count(self, session_id: str) -> int:
        return self.mailbox.unread_count(session_id)

    def background_processes(self, session_id: str) -> list[dict]:
        with self.lock:
            self.store.path(session_id)
            runtimes = [rt for rt in self.items.values()
                        if rt.session.id == session_id or rt.parent_session_id == session_id]
        return [dict(process, session_id=rt.session.id, owner_title=rt.meta.get('title'))
                for rt in runtimes for process in rt.processes.snapshot()]

    def stop_process(self, session_id: str, process_id: str) -> bool:
        with self.lock:
            self.store.path(session_id)
            rt = self.items.get(session_id)
        return bool(rt and rt.processes.terminate(process_id))

    def revoke_account(self, owner_id):
        with self.lock:
            runtimes = [rt for rt in self.items.values() if rt.meta.get('owner_id') == owner_id]
        for rt in runtimes:
            rt.stop()
            if rt.sandbox:
                rt.sandbox.close()

    def revoke_guest(self, owner_id):
        if not is_guest_owner(owner_id):
            raise ValueError('Only guest identities can be retired')
        with self.lock:
            runtimes = [(key, rt) for key, rt in self.items.items() if rt.meta.get('owner_id') == owner_id]
            for _, rt in runtimes:
                with rt.lock:
                    if not rt.closed:
                        rt.closed = True
                        rt.queue.put(None)
        for _, rt in runtimes:
            rt.stop()
        cleaned = True
        for _, rt in runtimes:
            # Wait for the worker's terminal events and resource close rather
            # than erasing storage while it can still write. Retry next sweep.
            if rt.worker.is_alive():
                cleaned = False
            elif rt.sandbox and rt.sandbox.uid is not None:
                rt.sandbox.close()
                if rt.sandbox.uid is not None:
                    cleaned = False
        return cleaned and self.erase_guest_sessions(owner_id)

    def erase_guest_sessions(self, owner_id):
        cleaned = True
        with self.lock:
            sessions = [(key, self.items.get(key)) for key in self.store.guest_sessions(owner_id)]
        for key, runtime in sessions:
            if runtime is not None and (not runtime.closed or runtime.worker.is_alive()):
                cleaned = False
                continue
            try:
                if settings := self.config.enterprise.sandbox:
                    sandbox = runtime.sandbox if runtime else Sandbox(settings, key, self.store.path(key))
                    if sandbox:
                        sandbox.retire_orphan()
                # Serialize against file writes and guest session creation.
                with self.lock:
                    if not self.store.owns(key, owner_id):
                        continue
                    self.store.erase_guest(key, owner_id)
                    self.items.pop(key, None)
                    self.monitors.pop(key, None)
            except (OSError, ValueError, RuntimeError, TimeoutExpired) as exc:
                logger.warning('Guest session cleanup failed for %s (%s); will retry', key, type(exc).__name__)
                cleaned = False
        return cleaned

    def orphaned_guest_owners(self):
        with self.lock:
            return {owner for key, owner in self.store.guest_sessions().items() if key not in self.items}

    def close_processes(self):
        with self.lock:
            runtimes = list(self.items.values())
        for rt in runtimes:
            rt.stop()
        for rt in runtimes:
            rt.processes.close()

    def delete(self, session_id: str):
        with self.lock, ExitStack() as locks:
            meta = self.store.metadata(session_id)
            children = self.store.children(session_id)
            identifiers = [*children, session_id]
            runtimes = [self.items[key] for key in identifiers if key in self.items]
            for runtime in runtimes:
                locks.enter_context(runtime.lock)
            if any(runtime.busy for runtime in runtimes):
                raise SessionBusy("主会话或子任务正在运行，请先停止后再删除。")
            for runtime in runtimes:
                runtime.processes.close()
            owner = meta.get('owner_id')
            if self.accounts and is_guest_owner(owner):
                if any(rt.sandbox and rt.sandbox.uid is not None for rt in runtimes):
                    raise SessionBusy('会话沙箱回收未完成，请稍后重试。')
                for runtime in runtimes:
                    if runtime.sandbox:
                        runtime.sandbox.retire_orphan()
                for identifier in identifiers:
                    self.store.erase_guest(identifier, owner)
            else:
                self.store.delete(session_id, children=children)
            for runtime in runtimes:
                runtime.closed = True
                runtime.queue.put(None)
            for identifier in identifiers:
                self.items.pop(identifier, None)
                self.monitors.pop(identifier, None)
            if parent_id := meta.get("parent_session_id"):
                self.monitor(parent_id).remove(f"agent:{session_id}")

    def wait(self):
        """A one-shot CLI process must stay alive for its background children."""
        while True:
            with self.lock:
                current = list(self.items.values())
            for runtime in current:
                runtime.queue.join()
            with self.lock:
                if len(current) == len(self.items) and not any(rt.busy for rt in self.items.values()):
                    return
