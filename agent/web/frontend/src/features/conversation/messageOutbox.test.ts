import { afterEach, expect, it, vi } from 'vitest';
import { MessageOutbox, type OutboxEntry } from './messageOutbox';

const message: OutboxEntry = { id: 'a', content: 'same text', images: ['x'], files: ['y'], retry: false };
afterEach(() => vi.unstubAllGlobals());

it('persists across refresh and reconciles by ID or the server-confirmed sequence, never by text', () => {
  const data = new Map<string, string>();
  vi.stubGlobal('sessionStorage', {
    getItem: (key: string) => data.get(key), setItem: (key: string, text: string) => data.set(key, text),
    removeItem: (key: string) => data.delete(key),
  });
  const initial = new MessageOutbox();
  initial.set('one', message);
  initial.set('one', { ...message, id: 'b', acceptedSeq: 42 });
  initial.set('two', message);
  const reloaded = new MessageOutbox();
  expect(reloaded.entries('one').map(entry => entry.retry)).toEqual([true, true]);
  reloaded.reconcile('one', [{ type: 'turn.started', clientMessageId: 'a', seq: 41, prompt: 'same text' }], 41);
  expect(reloaded.entries('one').map(entry => entry.id)).toEqual(['b']);
  reloaded.reconcile('one', [], 42);
  expect(new MessageOutbox().entries('one')).toEqual([]);
  expect(reloaded.entries('two')).toEqual([{ ...message, retry: true }]);
});

it('keeps guest sends strictly in memory, even with stale browser storage', () => {
  const storage = { getItem: vi.fn(), setItem: vi.fn(), removeItem: vi.fn() };
  vi.stubGlobal('sessionStorage', storage);
  const guest = new MessageOutbox(false);
  guest.set('guest-session', message);
  expect(guest.entries('guest-session')).toEqual([message]);
  expect(new MessageOutbox(false).entries('guest-session')).toEqual([]);
  guest.clear('guest-session');
  expect(guest.entries('guest-session')).toEqual([]);
  expect(storage.getItem).not.toHaveBeenCalled();
  expect(storage.setItem).not.toHaveBeenCalled();
  expect(storage.removeItem).not.toHaveBeenCalled();
});
