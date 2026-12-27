import type { AgentEvent, PendingGuidance } from '../../api/types';

export type OutgoingMessage = { id: string; content: string; images: string[]; files: string[]; acceptedSeq?: number; runId?: string; rejected?: boolean; interrupted?: boolean };
export type OutboxEntry = OutgoingMessage & { retry: boolean };

// getRandomValues also works when the app is accessed over HTTP on the LAN.
export function newMessageId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function storageKey(session: string) { return `chat-ai:outbox:${session}`; }

export function hasSavedMessages(session: string) {
  try { return Boolean(sessionStorage.getItem(storageKey(session))); } catch { return false; }
}

export class MessageOutbox {
  private sessions = new Map<string, OutboxEntry[]>();

  constructor(private readonly persist = true) {}

  entries(session: string): OutboxEntry[] {
    const cached = this.sessions.get(session);
    if (cached) return cached;
    let entries: OutboxEntry[] = [];
    if (this.persist) try {
      const saved: OutgoingMessage[] = JSON.parse(sessionStorage.getItem(storageKey(session)) ?? '[]');
      entries = saved.map(message => ({ ...message, retry: !message.rejected }));
    } catch { /* Some browsers disable tab storage. Keep the in-memory copy. */ }
    this.sessions.set(session, entries);
    return entries;
  }

  set(session: string, message: OutboxEntry) {
    const current = this.entries(session);
    this.save(session, current.some(entry => entry.id === message.id)
      ? current.map(entry => entry.id === message.id ? message : entry) : [...current, message]);
  }

  remove(session: string, id: string) {
    this.save(session, this.entries(session).filter(entry => entry.id !== id));
  }

  reconcile(session: string, events: AgentEvent[], seq: number, pending: PendingGuidance[] = []) {
    const current = this.entries(session);
    if (!current.length) return;
    const confirmed = new Set(events.flatMap(event => {
      if (event.type === 'turn.started' && event.clientMessageId) return [event.clientMessageId];
      if (event.type === 'guidance.queued' || event.type === 'guidance.applied' || event.type === 'guidance.withdrawn') return [event.messageId];
      return [];
    }));
    for (const item of pending) confirmed.add(item.messageId);
    const remaining = current.filter(entry => !confirmed.has(entry.id) && (entry.acceptedSeq === undefined || entry.acceptedSeq > seq));
    if (remaining.length !== current.length) this.save(session, remaining);
  }

  clear(session: string) { this.save(session, []); }

  replace(session: string, id: string, message: OutboxEntry) {
    this.save(session, this.entries(session).map(entry => entry.id === id ? message : entry));
  }

  private save(session: string, entries: OutboxEntry[]) {
    this.sessions.set(session, entries);
    if (!this.persist) return;
    try {
      if (entries.length) sessionStorage.setItem(storageKey(session), JSON.stringify(entries));
      else sessionStorage.removeItem(storageKey(session));
    } catch { /* In-memory fallback. */ }
  }
}
