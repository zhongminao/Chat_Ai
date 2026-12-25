import { useEffect, useReducer, useRef } from 'react';
import { api, ApiError } from '../../api/client';
import type { ImageAsset, PendingGuidance, SessionSummary } from '../../api/types';
import { SessionStream, type StreamTarget } from '../../api/events';
import { conversationReducer, emptyConversation, type Conversation, type Action } from '../../state/conversation';
import { MessageOutbox, newMessageId, type OutboxEntry } from './messageOutbox';
import { useSessionReadState } from '../sessions/useSessionReadState';

export const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error);
const historyFailure = (error: unknown) => error instanceof DOMException && error.name === 'TimeoutError'
  ? '读取会话历史超时，请重试' : errorMessage(error);
const terminal = new Set(['turn.completed', 'turn.cancelled', 'turn.failed']);
const activityEvents = new Set([...terminal, 'message.delta', 'report.submitted']);

type Pending = 'stop' | 'model' | 'resume' | null;
export type GuidanceAction = 'withdraw' | 'edit' | 'urgent';
interface SessionView {
  view: Conversation;
  confirmed: number;
  activity: number;
  connected: boolean;
  initialized: boolean;
  controller: AbortController;
  target: StreamTarget;
  failed: boolean;
  loadingMore: boolean;
  historyError: string | null;
  pending: Pending;
  stopRequested: boolean;
  resumeRequested: number | null;
  guidanceActions: Map<string, { action: GuidanceAction; confirmed: boolean }>;
}

export function useConversation(id: string | null, sessions: SessionSummary[], onSessionsChanged: () => void) {
  const [, render] = useReducer((version: number) => version + 1, 0);
  const views = useRef(new Map<string, SessionView>());
  const outbox = useRef(new MessageOutbox()).current;
  const stream = useRef(new SessionStream());
  const changed = useRef(onSessionsChanged);
  changed.current = onSessionsChanged;
  const selected = useRef(id);
  selected.current = id;

  const entry = id ? views.current.get(id) : undefined;
  const displayed = entry?.view ?? emptyConversation();
  const ready = displayed.ready && Boolean(entry?.connected) && !entry?.failed;
  const readThrough = useSessionReadState(sessions, id, ready, displayed.seq);
  const confirmed = Object.fromEntries([...views.current].map(([key, item]) => [key, item.confirmed]));
  const apply = (item: SessionView, action: Action) => {
    item.view = conversationReducer(item.view, action);
    if (item.resumeRequested !== item.view.recoverable?.seq) item.resumeRequested = null;
    if (item.view.ready) {
      item.confirmed = item.view.seq;
      for (const [id, operation] of item.guidanceActions) {
        if (!operation.confirmed) continue;
        const queued = item.view.items.find(entry => entry.id === `guidance:${id}` && entry.kind === 'text' && entry.guidance === 'queued');
        if (!queued || (queued.kind === 'text' && queued.urgent)) item.guidanceActions.delete(id);
      }
    }
    render();
  };

  function open(key: string): SessionView {
    const item: SessionView = {
      view: emptyConversation(), confirmed: 0, activity: 0, connected: false, initialized: false,
      controller: new AbortController(), failed: false, loadingMore: false, historyError: null,
      pending: null, stopRequested: false, resumeRequested: null, guidanceActions: new Map(),
      target: {
        cursor: () => item.view.seq,
        initialize: session => {
          if (item.controller.signal.aborted) return;
          if (session.reset) { retry(key); return; }
          if (!session.busy) item.stopRequested = false;
          apply(item, { type: 'initialize', session });
        },
        ready: seq => {
          if (item.controller.signal.aborted) return;
          apply(item, { type: 'ready', seq });
          outbox.reconcile(key, [], item.view.seq, item.view.session?.pendingGuidance);
          render();
        },
        connection: connected => {
          if (item.controller.signal.aborted) return;
          item.connected = connected;
          if (!connected) apply(item, { type: 'disconnected' });
          else render();
        },
        error: error => {
          if (item.controller.signal.aborted) return;
          item.failed = true; item.connected = false;
          apply(item, { type: 'disconnected' });
          apply(item, { type: 'error', error });
        },
        events: events => {
          if (item.controller.signal.aborted) return;
          let refresh = false;
          for (const event of events) {
            if (activityEvents.has(event.type)) item.activity = event.seq;
            if (terminal.has(event.type)) item.stopRequested = false;
            if (terminal.has(event.type) || event.type === 'turn.started' || event.type === 'turn.resumed' || event.type === 'agent.created') refresh = true;
          }
          apply(item, { type: 'events', events });
          outbox.reconcile(key, events, item.view.seq);
          if (refresh) changed.current();
        },
      },
    };
    views.current.set(key, item);
    const { signal } = item.controller;
    void api.history(key, signal).then(page => {
      if (signal.aborted) return;
      item.view = conversationReducer(item.view, { type: 'history', page });
      if (item.view.seq !== page.snapshot_seq) throw new Error('会话历史不连续，请重新打开会话');
      outbox.reconcile(key, page.events, item.view.seq);
      item.initialized = true; render();
    }).catch(error => {
      if (signal.aborted) return;
      item.historyError = historyFailure(error);
      item.target.error(item.historyError);
    });
    return item;
  }

  function retry(key: string) {
    views.current.get(key)?.controller.abort();
    views.current.delete(key);
    open(key);
    render();
  }

  useEffect(() => () => {
    stream.current.stop();
    for (const item of views.current.values()) item.controller.abort();
    views.current.clear();
  }, []);

  useEffect(() => {
    const item = id ? views.current.get(id) : undefined;
    if (id && item) { views.current.delete(id); views.current.set(id, item); }
  }, [id]);

  useEffect(() => {
    const wanted = new Set<string>();
    const reported = new Set(sessions.map(session => session.id));
    const keep = new Set<string>();
    if (id) { wanted.add(id); keep.add(id); }
    for (const session of sessions) {
      const item = views.current.get(session.id);
      const activity = session.activitySeq ?? 0;
      const unread = activity > (readThrough[session.id] ?? activity);
      if (unread || (item?.activity ?? 0) > (readThrough[session.id] ?? activity)) keep.add(session.id);
      // A background session stays subscribed through its terminal event,
      // even if the last polled summary still shows the preceding turn.
      if (session.busy || item?.view.busy || item?.pending === 'resume' || item?.resumeRequested != null ||
          outbox.entries(session.id).some(message => !message.retry && !message.rejected) || (unread && activity > (item?.confirmed ?? 0))) {
        wanted.add(session.id); keep.add(session.id);
      }
    }
    const targets = new Map<string, StreamTarget>();
    for (const key of wanted) {
      const item = views.current.get(key) ?? open(key);
      if (item.initialized && !item.failed) targets.set(key, item.target);
    }
    let idle = 0;
    for (const [key, item] of [...views.current].reverse()) {
      if (targets.has(key)) continue;
      if (item.connected) {
        item.connected = false; item.view = conversationReducer(item.view, { type: 'disconnected' });
      }
      if (!keep.has(key) && (item.initialized || item.failed) && (!reported.has(key) || ++idle > 5)) {
        item.controller.abort(); views.current.delete(key);
      }
    }
    stream.current.setTargets(targets);
  });

  async function loadMore() {
    if (!id || !entry || !entry.view.hasMore || entry.loadingMore) return;
    const { minSeq, snapshotSeq } = entry.view;
    entry.loadingMore = true; entry.historyError = null; render();
    const { signal } = entry.controller;
    try {
      const page = await api.history(id, signal, minSeq, snapshotSeq);
      if (signal.aborted) return;
      if (page.snapshot_seq !== snapshotSeq || page.events.at(-1)?.seq !== minSeq - 1 || page.min_seq >= minSeq) {
        throw new Error('历史分页边界不连续，请重试');
      }
      apply(entry, { type: 'history', page, older: true });
      outbox.reconcile(id, page.events, entry.view.seq);
    } catch (error) {
      if (!signal.aborted) entry.historyError = historyFailure(error);
    } finally {
      if (!signal.aborted) { entry.loadingMore = false; render(); }
    }
  }

  async function command(kind: NonNullable<Pending>, operation: (session: string) => Promise<unknown>): Promise<boolean> {
    if (!id || !entry || entry.pending) return false;
    const current = () => views.current.get(id) === entry;
    const failureSeq = entry.view.recoverable?.seq;
    entry.pending = kind;
    if (kind === 'stop') entry.stopRequested = true;
    if (kind === 'resume') render();
    else apply(entry, { type: 'error', error: null });
    try {
      await operation(id);
      return current() && selected.current === id;
    } catch (error) {
      if (current() && (kind !== 'resume' || entry.view.recoverable?.seq === failureSeq)) {
        if (kind === 'stop') entry.stopRequested = false;
        apply(entry, { type: 'error', error: errorMessage(error) });
      }
      return false;
    } finally {
      if (current()) { entry.pending = null; render(); }
    }
  }

  async function resume() {
    const failure = entry?.view.recoverable;
    if (!entry || !failure || !ready || entry.view.busy || entry.resumeRequested !== null) return false;
    return command('resume', async session => {
      const { accepted } = await api.resume(session, failure.runId, failure.seq);
      if (!accepted) throw new Error('未能继续本轮，请重试');
      // The journal takes precedence if replay already reached turn.resumed or a later failure.
      if (entry.view.recoverable?.seq === failure.seq) entry.resumeRequested = failure.seq;
    });
  }

  async function postMessage(session: string, message: OutboxEntry) {
    outbox.set(session, { ...message, retry: false }); render();
    try {
      const { id, runId, content, images, files } = message;
      let acceptedSeq: number | undefined, interrupted: boolean | undefined;
      if (runId) {
        acceptedSeq = (await api.guide(session, id, runId, content, images, files)).queued_seq;
      } else {
        ({ started_seq: acceptedSeq, interrupted } = await api.send(session, content, images, files, id));
      }
      const current = outbox.entries(session).find(entry => entry.id === message.id);
      if (current) {
        const ack = { ...current, acceptedSeq, interrupted, retry: Boolean(interrupted) };
        outbox.set(session, ack);
        const view = views.current.get(session);
        outbox.reconcile(session, [], view?.view.seq ?? 0);
        if (view?.failed && !ack.retry) retry(session);
        if (!ack.retry) setTimeout(() => {
          // Do not mark a subsequent attempt failed with an earlier timer.
          if (outbox.entries(session).includes(ack)) { outbox.set(session, { ...ack, retry: true }); render(); }
        }, 15_000);
      }
      changed.current();
    } catch (error) {
      const current = outbox.entries(session).find(entry => entry.id === message.id);
      if (current) {
        const rejected = Boolean(message.runId && error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429);
        outbox.set(session, { ...current, retry: !rejected, rejected });
        const view = views.current.get(session);
        if (view && rejected) apply(view, { type: 'error', error: `引导未入队：${errorMessage(error)}` });
      }
    } finally { render(); }
  }

  function sendTo(session: string, content: string, images: string[], files: string[]) {
    void postMessage(session, { id: newMessageId(), content, images, files, retry: false });
    return true;
  }

  async function changeGuidance(messageId: string, action: GuidanceAction) {
    if (!id || !entry || !ready || entry.guidanceActions.has(messageId) ||
        (action === 'urgent' && (!displayed.busy || entry.pending || entry.stopRequested))) return;
    const operation = { action, confirmed: false };
    entry.guidanceActions.set(messageId, operation);
    apply(entry, { type: 'error', error: null });
    try {
      if (action === 'urgent') await api.expediteGuidance(id, messageId);
      else await api.withdrawGuidance(id, messageId);
      operation.confirmed = true;
      return true;
    } catch (error) {
      const name = action === 'urgent' ? '立即引导' : action === 'edit' ? '修改引导' : '撤回';
      const detail = error instanceof ApiError ? errorMessage(error) : '未收到确认，请重试';
      apply(entry, { type: 'error', error: `${name}：${detail}` });
      return false;
    } finally {
      if (!operation.confirmed) entry.guidanceActions.delete(messageId);
      apply(entry, { type: 'error', error: entry.view.error });
    }
  }

  const guidance: PendingGuidance[] = displayed.items.flatMap(item => item.kind === 'text' && item.guidance === 'queued'
    ? [{ messageId: item.id.slice('guidance:'.length), content: item.content, urgent: item.urgent,
      images: item.images?.flatMap(id => displayed.images.filter(image => image.id === id)), draft: item.guidanceDraft, runId: item.guidanceRunId }]
    : []);

  return {
    ...displayed, ready, connected: Boolean(entry?.connected), connectionFailed: Boolean(entry?.failed), confirmed, readThrough,
    historyLoaded: Boolean(entry?.initialized), loadMore, loadingMore: entry?.loadingMore ?? false, historyError: entry?.historyError ?? null,
    retryHistory: () => { if (id) retry(id); },
    pending: entry?.pending ?? (entry?.resumeRequested != null ? 'resume' : displayed.busy && entry?.stopRequested ? 'stop' : null),
    resume,
    outbox: id ? outbox.entries(id).filter(message => !message.runId) : [],
    guidanceOutbox: id ? outbox.entries(id).filter(message => message.runId) : [],
    hasOutbox: (sessionId: string) => outbox.entries(sessionId).length > 0,
    sendTo,
    send: (content: string, images: string[], files: string[]) => Boolean(id && sendTo(id, content, images, files)),
    retryMessage: (messageId: string) => {
      const message = id && outbox.entries(id).find(entry => entry.id === messageId && entry.retry);
      if (!id || !message || message.rejected) return;
      if (!message.interrupted) { void postMessage(id, message); return; }
      // A durable receipt with no live turn cannot start again. A deliberate
      // retry after that server verdict is a new attempt, not a network retry.
      const next = { ...message, id: newMessageId(), interrupted: false };
      outbox.replace(id, messageId, next);
      void postMessage(id, next);
    },
    clearOutbox: (session: string) => outbox.clear(session),
    guide: (content: string, images: string[], files: string[]) => {
      if (!id || !entry || !ready || !displayed.busy || !displayed.runId || entry.stopRequested) return false;
      void postMessage(id, { id: newMessageId(), content, images, files, runId: displayed.runId, retry: false });
      return true;
    },
    guidance, guidanceActions: entry?.guidanceActions,
    withdrawGuidance: (messageId: string, edit = false) => changeGuidance(messageId, edit ? 'edit' : 'withdraw'),
    expediteGuidance: (messageId: string) => changeGuidance(messageId, 'urgent'),
    discardRejected: (messageId: string) => {
      if (!id || !outbox.entries(id).some(message => message.id === messageId && message.rejected)) return;
      outbox.remove(id, messageId); render();
    },
    sendRejected: (messageId: string) => {
      if (!id || !ready || displayed.busy) return;
      const message = outbox.entries(id).find(item => item.id === messageId && item.rejected);
      if (!message) return;
      outbox.remove(id, messageId);
      sendTo(id, message.content, message.images, message.files);
    },
    registerImage: (image: ImageAsset) => { if (entry) apply(entry, { type: 'image', image }); },
    stop: () => command('stop', session => api.stop(session)),
    switchModel: (provider: string, model: string, effort?: string) => command('model', async session => {
      const result = await api.switchModel(session, provider, model, effort);
      if (entry && views.current.get(session) === entry) apply(entry, { type: 'model', model: result.model });
    }),
  };
}
