import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SessionStream, type StreamTarget } from './events';
import type { AgentEvent } from './types';

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  close = vi.fn();
  constructor(public url: string) { FakeEventSource.instances.push(this); }
  emit(id: string, event: object) { this.onmessage?.({ data: JSON.stringify({ id, event }) }); }
  fail(id: string, error: string) { this.onmessage?.({ data: JSON.stringify({ id, error }) }); }
}

const latest = () => FakeEventSource.instances.at(-1)!;
const cursors = () => new URL(latest().url, 'http://local').searchParams.getAll('cursor');
const initial = (id: string, after: number, seq: number) => ({
  type: 'session.init', id, seq, after, reset: false, busy: true, model: { provider: 'local', name: 'test' },
});
const ready = (seq: number) => ({ type: 'session.ready', seq });
const delta = (seq: number): AgentEvent => ({ type: 'message.delta', seq, text: 'hi', round: 0 });
function target(sequence: number): StreamTarget & { events: ReturnType<typeof vi.fn> } {
  return { cursor: () => sequence, initialize: vi.fn(), ready: vi.fn(), connection: vi.fn(), error: vi.fn(),
    events: vi.fn((events: AgentEvent[]) => { sequence = events.at(-1)!.seq; }) };
}

let stream: SessionStream;
beforeEach(() => {
  vi.useFakeTimers(); FakeEventSource.instances = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  stream = new SessionStream();
});
afterEach(() => { stream.stop(); vi.useRealTimers(); vi.unstubAllGlobals(); });

describe('shared SSE session stream', () => {
  it('uses one stream with independent cursors and flushes each replay before its ready frame', () => {
    const one = target(5), two = target(10);
    stream.setTargets(new Map([['one', one], ['two', two]])); vi.advanceTimersByTime(0);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(cursors()).toEqual(['one:5', 'two:10']);
    const source = latest();
    source.emit('one', initial('one', 5, 6)); source.emit('two', initial('two', 10, 11));
    source.emit('two', delta(11)); source.emit('one', delta(6)); source.emit('one', ready(6));
    expect(one.events).toHaveBeenCalledExactlyOnceWith([delta(6)]);
    expect(two.events).not.toHaveBeenCalled();
    expect(one.ready).toHaveBeenCalledWith(6);
    source.emit('two', ready(11));
    expect(two.events).toHaveBeenCalledExactlyOnceWith([delta(11)]);
    source.emit('two', delta(12)); vi.advanceTimersByTime(32);
    expect(two.events).toHaveBeenLastCalledWith([delta(12)]);
  });

  it('reconnects from applied cursors on disconnect or a changed set of watched sessions', () => {
    const one = target(6), two = target(10);
    const clock = (ms: number) => vi.advanceTimersByTime(ms);
    stream.setTargets(new Map([['one', one]])); clock(0);
    const first = latest();
    first.emit('one', initial('one', 6, 6)); first.emit('one', ready(6));
    first.emit('one', delta(7)); clock(32);
    first.emit('one', delta(8)); first.onerror?.(); clock(500);
    expect(first.close).toHaveBeenCalledOnce();
    expect(one.connection).toHaveBeenLastCalledWith(false);
    expect(cursors()).toEqual(['one:7']);
    const second = latest();
    stream.setTargets(new Map([['one', one], ['two', two]])); clock(0);
    expect(second.close).toHaveBeenCalledOnce();
    expect(cursors()).toEqual(['one:7', 'two:10']);
    stream.setTargets(new Map([['one', one], ['two', two]])); clock(100);
    expect(FakeEventSource.instances).toHaveLength(3);
  });

  it('isolates errors, cursor gaps and malformed initialization to the affected session', () => {
    const one = target(0), two = target(0), three = target(4);
    stream.setTargets(new Map([['one', one], ['two', two], ['three', three]])); vi.advanceTimersByTime(0);
    const source = latest();
    source.emit('one', initial('one', 0, 2)); source.emit('one', delta(2));
    source.fail('two', '会话已不存在');
    source.emit('three', initial('three', 4, 5)); source.emit('three', delta(5)); source.emit('three', ready(5));
    expect(one.error).toHaveBeenCalledWith('会话事件不连续，请重新打开会话');
    expect(two.error).toHaveBeenCalledWith('会话已不存在');
    expect(three.events).toHaveBeenCalledExactlyOnceWith([delta(5)]);
    expect(source.close).not.toHaveBeenCalled();
  });
});
