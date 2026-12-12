import { useEffect, useReducer, useRef } from 'react';
import { api } from '../../api/client';
import type { ImageAsset, SessionSummary } from '../../api/types';
import { SessionStream, type StreamTarget } from '../../api/events';
import { conversationReducer, emptyConversation, type Conversation, type Action } from '../../state/conversation';
import { MessageOutbox, newMessageId, type OutboxEntry } from './messageOutbox';
import { useSessionReadState } from '../sessions/useSessionReadState';

export const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error);
const terminal = new Set(['turn.completed', 'turn.cancelled', 'turn.failed']);
const activityEvents = new Set([...terminal, 'message.delta', 'report.submitted']);

type Pending = 'guide' | 'stop' | 'model' | null;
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
    if (item.view.ready) item.confirmed = item.view.seq;
    render();
  };

  function open(key: string): SessionView {
    const item: SessionView = {
      view: emptyConversation(), confirmed: 0, activity: 0, connected: false, initialized: false,
      controller: new AbortController(), failed: false, loadingMore: false, historyError: null,
      pending: null, stopRequested: false,
      target: {
        cursor: () => item.view.seq,
        initialize: session => {
          if (item.controller.signal.aborted) return;
          if (session.reset) { retry(key); return; }
          if (!session.busy) item.stopRequested = false;
          apply(item, { type: 'initialize', session });
        },
        ready: seq => { if (!item.controller.signal.aborted) apply(item, { type: 'ready', seq }); },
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
            if (terminal.has(event.type) || event.type === 'turn.started' || event.type === 'agent.created') refresh = true;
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
      item.historyError = errorMessage(error);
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
      if (session.busy || item?.view.busy || outbox.entries(session.id).some(message => !message.retry) || (unread && activity > (item?.confirmed ?? 0))) {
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
      if (!signal.aborted) entry.historyError = errorMessage(error);
    } finally {
      if (!signal.aborted) { entry.loadingMore = false; render(); }
    }
  }

  async function command(kind: NonNullable<Pending>, operation: (session: string) => Promise<unknown>): Promise<boolean> {
    if (!id || !entry || entry.pending) return false;
    const current = () => views.current.get(id) === entry;
    entry.pending = kind;
    if (kind === 'stop') entry.stopRequested = true;
    apply(entry, { type: 'error', error: null });
    try {
      await operation(id);
      return current() && selected.current === id;
    } catch (error) {
      if (current()) {
        if (kind === 'stop') entry.stopRequested = false;
        apply(entry, { type: 'error', error: errorMessage(error) });
      }
      return false;
    } finally {
      if (current()) { entry.pending = null; render(); }
    }
  }

  async function postMessage(session: string, message: OutboxEntry) {
    outbox.set(session, { ...message, retry: false }); render();
    try {
      const result = await api.send(session, message.content, message.images, message.files, message.id);
      const current = outbox.entries(session).find(entry => entry.id === message.id);
      if (current) {
        const ack = { ...current, startedSeq: result.started_seq,
          interrupted: result.interrupted, retry: Boolean(result.interrupted) };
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
    } catch {
      const current = outbox.entries(session).find(entry => entry.id === message.id);
      if (current) outbox.set(session, { ...current, retry: true });
    } finally { render(); }
  }

  function sendTo(session: string, content: string, images: string[], files: string[]) {
    void postMessage(session, { id: newMessageId(), content, images, files, retry: false });
    return true;
  }

  return {
    ...displayed, ready, connected: Boolean(entry?.connected), connectionFailed: Boolean(entry?.failed), confirmed, readThrough,
    loadMore, loadingMore: entry?.loadingMore ?? false, historyError: entry?.historyError ?? null,
    retryHistory: () => { if (id) retry(id); },
    pending: entry?.pending ?? (displayed.busy && entry?.stopRequested ? 'stop' : null),
    outbox: id ? outbox.entries(id) : [],
    hasOutbox: (sessionId: string) => outbox.entries(sessionId).length > 0,
    sendTo,
    send: (content: string, images: string[], files: string[]) => Boolean(id && sendTo(id, content, images, files)),
    retryMessage: (messageId: string) => {
      const message = id && outbox.entries(id).find(entry => entry.id === messageId && entry.retry);
      if (!id || !message) return;
      if (!message.interrupted) { void postMessage(id, message); return; }
      // A durable receipt with no live turn cannot start again. A deliberate
      // retry after that server verdict is a new attempt, not a network retry.
      const next = { ...message, id: newMessageId(), interrupted: false };
      outbox.replace(id, messageId, next);
      void postMessage(id, next);
    },
    clearOutbox: (session: string) => outbox.clear(session),
    guide: (messageId: string, text: string, images: string[], files: string[] = []) => command('guide', session => api.guide(session, messageId, text, images, files)),
    registerImage: (image: ImageAsset) => { if (entry) apply(entry, { type: 'image', image }); },
    stop: () => command('stop', session => api.stop(session)),
    switchModel: (provider: string, model: string, effort?: string) => command('model', async session => {
      const result = await api.switchModel(session, provider, model, effort);
      if (entry && views.current.get(session) === entry) apply(entry, { type: 'model', model: result.model });
    }),
  };
}
