"""Batch runtime inputs at safe boundaries; share the lock with submission."""
from copy import deepcopy

from ..agentsessionstate.input import UserInput
from ..agentsessionstate.message_updates import correction_message, mailbox_notice
from ..model.request_messages import build_user_message


class GuidanceConflict(ValueError):
    pass


class InputDelivery:
    def __init__(self, lock, emit, records, inbox=lambda: (), acknowledge=None):
        self.lock, self.emit = lock, emit
        self.inbox = inbox
        self.acknowledge = acknowledge
        corrections = [e for e in records if e['type'] == 'mailbox.correction']
        # The journal can commit before the request/ack. Replay its input, and
        # repair any missing acknowledgement at the next request.
        delivered = {e["messageId"] for e in corrections}
        self.correction_acks = []
        if delivered:
            self.correction_acks = [item["id"] for item in self.inbox()
                                    if item["id"] in delivered and not item.get("read_at")]
        self.latest_correction = corrections[-1]['content'] if corrections else None
        self.notified = {identifier for e in records if e["type"] == "mailbox.notified"
                         for identifier in e["messageIds"]}
        self.notified.update(delivered)
        # Accepted guidance survives cancellation and process recreation until a
        # model boundary consumes it. Explicitly undelivered historical guidance
        # is terminal and must not silently reappear.
        self.queued = {e['messageId']: e for e in records if e['type'] == 'guidance.queued'}
        self.finished = {e['messageId']: e['type'] for e in records
                         if e['type'] in ('guidance.applied', 'guidance.undelivered', 'guidance.withdrawn')}
        self.urgent = {e['messageId'] for e in records if e['type'] == 'guidance.urgent'}
        self._pending = {identifier: self._item(event) for identifier, event in self.queued.items()
                         if identifier not in self.finished}
        self.accepting = False
        self.run_id: str | None = None
        self.received = {identifier: UserInput(item['content'], tuple(i['id'] for i in item.get('images', [])),
                                               videos=item.get('videos', ()))
                         for identifier, item in self.queued.items()}

    @staticmethod
    def _item(event):
        return {'messageId': event['messageId'], 'content': event['content'], 'images': event.get('images', []),
                **{key: event[key] for key in ('draft', 'runId', 'videos') if key in event}}

    @property
    def pending(self) -> list[dict]:
        with self.lock:
            return deepcopy([{**item, **({'urgent': True} if identifier in self.urgent else {})}
                             for identifier, item in self._pending.items()])

    def begin(self):
        with self.lock:
            self.accepting = True

    def add(self, identifier, value, assets, *, run_id=None, fingerprint=None, draft=None):
        with self.lock:
            if identifier in self.received:
                if self.received[identifier] != value:
                    raise ValueError('此引导已发送，不能修改')
                return
            if not self.accepting:
                raise ValueError('当前执行已结束或正在停止')
            item = {'messageId': identifier, 'content': value.text, 'images': assets}
            if value.videos:
                item['videos'] = list(value.videos)
            fields = {'runId': run_id, 'fingerprint': fingerprint, 'draft': draft} if fingerprint is not None else {}
            record = self.emit('guidance.queued', **item, **fields)
            self.queued[identifier] = record if record is not None else {**item, **fields}
            self.received[identifier] = value
            self._pending[identifier] = self._item(self.queued[identifier])
            return self.queued[identifier].get('seq')

    def web_receipt(self, identifier, run_id, fingerprint):
        with self.lock:
            if identifier not in self.received:
                return None
            event = self.queued.get(identifier, {})
            if event.get('fingerprint') != fingerprint or event.get('runId') != run_id:
                raise GuidanceConflict('此引导编号已用于不同内容或不同轮次，不能重复使用')
            return event['seq']

    def _require_known(self, identifier):
        if identifier not in self.queued:
            raise FileNotFoundError('引导不存在')

    def withdraw(self, identifier):
        with self.lock:
            self._require_known(identifier)
            if self.finished.get(identifier) == 'guidance.withdrawn':
                return
            if identifier in self.urgent or identifier not in self._pending:
                raise GuidanceConflict('只能撤回尚未生效且未设为紧急的引导')
            self.emit('guidance.withdrawn', messageId=identifier)
            self.finished[identifier] = 'guidance.withdrawn'
            del self._pending[identifier]

    def mark_urgent(self, identifier, *, active_run_id):
        with self.lock:
            self._require_known(identifier)
            if identifier in self.urgent:
                return 'accepted'
            if self.finished.get(identifier) == 'guidance.applied':
                return 'already_applied'
            if (identifier not in self._pending or active_run_id is None
                    or self.queued[identifier].get('runId') != active_run_id):
                raise GuidanceConflict('这条引导已不在当前轮次的待处理队列中')
            self.emit('guidance.urgent', messageId=identifier)
            self.urgent.add(identifier)
            return 'marked'

    def has_urgent(self):
        with self.lock:
            return any(identifier in self.urgent for identifier in self._pending)

    def has_pending(self):
        with self.lock:
            return bool(self._pending or any(item['id'] not in self.notified for item in self.inbox()))

    def has_correction(self):
        return any(item.get('kind') == 'correction' and item['id'] not in self.notified for item in self.inbox())

    def acknowledge_corrections(self):
        with self.lock:
            identifiers = list(self.correction_acks)
        if self.acknowledge:
            for identifier in identifiers:
                self.acknowledge(identifier)
        with self.lock:
            self.correction_acks.clear()

    def take(self, run_id, *, finish=False):
        with self.lock:
            items = list(self._pending.values())
            for item in items:
                self.emit('guidance.applied', runId=run_id,
                          **{key: item[key] for key in ('messageId', 'content', 'images', 'videos') if key in item})
                identifier = item['messageId']
                self.finished[identifier] = 'guidance.applied'
                del self._pending[identifier]
            messages = [build_user_message(item['content'], [i['id'] for i in item['images']],
                                          videos=item.get('videos', ()))
                        for item in items]
            identifiers = []
            for item in reversed(self.inbox()):
                identifier = item['id']
                if identifier in self.notified:
                    continue
                if item.get('kind') != 'correction':
                    identifiers.append(identifier)
                    continue
                self.emit('mailbox.correction', runId=run_id, messageId=identifier,
                          senderId=item['sender_id'], content=item['content'])
                self.notified.add(identifier)
                self.latest_correction = item['content']
                self.correction_acks.append(identifier)
                messages.append(correction_message(item['sender_id'], item['content']))
            if identifiers:
                self.emit('mailbox.notified', runId=run_id, messageIds=identifiers)
                self.notified.update(identifiers)
                messages.append(mailbox_notice(identifiers))
            if finish and not messages:
                self.accepting = False
            return messages

    def close(self):
        with self.lock:
            self.accepting = False
            # Closing a turn stops execution, not the user's already accepted
            # messages. A later turn delivers them before its first model call.
