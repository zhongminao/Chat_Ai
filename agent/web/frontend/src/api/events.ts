import type { AgentEvent, SessionState } from './types';

export interface StreamTarget {
  cursor: () => number;
  initialize: (state: SessionState) => void;
  ready: (seq: number) => void;
  events: (events: AgentEvent[]) => void;
  connection: (connected: boolean) => void;
  error: (message: string) => void;
}

function receiver(id: string, target: StreamTarget) {
  let pending: AgentEvent[] = [];
  let timer: ReturnType<typeof setTimeout> | undefined;
  let snapshot: number | null = null;
  let failed = false;
  let ready = false;
  const discard = () => { clearTimeout(timer); timer = undefined; pending = []; };
  const flush = () => {
    const batch = pending;
    discard();
    if (batch.length) target.events(batch);
  };
  const error = (message: string) => {
    if (failed) return;
    failed = true; discard(); target.error(message);
  };
  return { discard, error, settled: () => failed || ready, receive(event: AgentEvent | ({ type: 'session.init' } & SessionState) | { type: 'session.ready'; seq: number }) {
    if (failed) return;
    if (!event || !Number.isSafeInteger(event.seq) || event.seq < 0 || typeof event.type !== 'string') {
      error('收到无法识别的执行事件'); return;
    }
    if (event.type === 'session.init') {
      if (snapshot !== null || event.id !== id || !Number.isSafeInteger(event.after) || event.after < 0 || event.after > event.seq ||
          typeof event.reset !== 'boolean' || typeof event.busy !== 'boolean' || !event.model ||
          (!event.reset && event.after !== target.cursor())) {
        error('收到无法识别的会话初始化状态'); return;
      }
      snapshot = event.seq;
      target.initialize(event); return;
    }
    if (snapshot === null) { error('未收到会话初始化状态'); return; }
    if (event.type === 'session.ready') {
      flush();
      if (event.seq !== snapshot || target.cursor() !== snapshot) { error('会话事件不连续，请重新打开会话'); return; }
      ready = true; target.ready(event.seq); return;
    }
    const cursor = pending.at(-1)?.seq ?? target.cursor();
    if (event.seq <= cursor) return;
    if (event.seq !== cursor + 1) { error('会话事件不连续，请重新打开会话'); return; }
    pending.push(event);
    timer ??= setTimeout(flush, 32);
  } };
}

/** All watched conversations share one HTTP connection, including on HTTP/1.1. */
export class SessionStream {
  private targets = new Map<string, StreamTarget>();
  private close?: () => void;
  private timer?: ReturnType<typeof setTimeout>;
  private retry = 500;
  private deadline = 0;

  setTargets(targets: Map<string, StreamTarget>) {
    if (targets.size === this.targets.size && [...targets].every(([id, target]) => this.targets.get(id) === target)) return;
    this.targets = targets;
    this.deadline = 0;
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.connect(), 0);
  }

  stop() {
    this.targets.clear(); clearTimeout(this.timer); this.close?.();
    this.retry = 500; this.deadline = 0;
  }

  private connect() {
    this.close?.();
    if (!this.targets.size) return;
    const targets = new Map(this.targets);
    const query = new URLSearchParams();
    const receivers = new Map([...targets].map(([id, target]) => {
      query.append('cursor', `${id}:${target.cursor()}`);
      return [id, receiver(id, target)];
    }));
    const fail = (message: string) => {
      this.close?.();
      for (const [id, target] of targets) if (this.targets.get(id) === target) receivers.get(id)!.error(message);
    };
    const message = '会话连接超时，请检查网络或服务后重新打开会话';
    const settle = () => { clearTimeout(timeout); this.deadline = 0; this.retry = 500; };
    const expire = () => {
      if (!opened) { fail(message); return; }
      // An open HTTP stream may only send heartbeats or initialize some targets.
      for (const [id, handler] of receivers) {
        if (targets.get(id) === this.targets.get(id) && !handler.settled()) handler.error(message);
      }
      settle();
    };
    // Keep one deadline across retries; fast network errors must not extend it.
    this.deadline ||= Date.now() + 30_000;
    const remaining = this.deadline - Date.now();
    if (remaining <= 0) { fail(message); return; }
    let opened = false;
    const source = new EventSource(`/api/session-stream?${query}`);
    const timeout = setTimeout(expire, remaining);
    this.close = () => {
      this.close = undefined;
      clearTimeout(timeout);
      source.onmessage = source.onerror = source.onopen = null;
      source.close();
      for (const handler of receivers.values()) handler.discard();
    };
    source.onopen = () => {
      opened = true;
      for (const [id, target] of targets) if (this.targets.get(id) === target) target.connection(true);
    };
    source.onmessage = ({ data }) => {
      try {
        const { id, event, error } = JSON.parse(data);
        if (targets.get(id) !== this.targets.get(id)) return;
        if (typeof error === 'string') receivers.get(id)?.error(error);
        else receivers.get(id)?.receive(event);
        if ([...receivers.values()].every(handler => handler.settled())) settle();
      } catch { fail('收到无法识别的会话连接响应，请重新打开会话'); }
    };
    const reconnect = () => {
      this.close?.();
      for (const [id, target] of targets) if (this.targets.get(id) === target) target.connection(false);
      clearTimeout(this.timer);
      this.deadline ||= Date.now() + 30_000;
      this.timer = setTimeout(() => this.connect(), Math.min(this.retry, Math.max(0, this.deadline - Date.now())));
      this.retry = Math.min(this.retry * 2, 8000);
    };
    source.onerror = () => {
      // EventSource closes permanently on rejected HTTP responses (e.g. 404)
      // or an invalid content type; only transient network errors can recover.
      if (source.readyState === EventSource.CLOSED) fail('会话连接失败，请检查服务是否正常后重新打开会话');
      else reconnect();
    };
  }
}
