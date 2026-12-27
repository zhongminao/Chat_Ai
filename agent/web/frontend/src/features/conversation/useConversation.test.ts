import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../../api/client';
import type { StreamTarget } from '../../api/events';
import type { HistoryPage, SessionSummary } from '../../api/types';
import { sessionIndicator } from '../sessions/useSessionReadState';
import { conversationReducer } from '../../state/conversation';
import { useConversation } from './useConversation';

const hooks = vi.hoisted(() => ({
  values: [] as unknown[], index: 0,
  effects: [] as { deps?: unknown[]; cleanup?: () => void }[],
  pending: [] as (() => void)[],
  targets: new Map<string, StreamTarget>(),
}));
vi.mock('react', () => ({
  useState(initial: unknown) {
    const index = hooks.index++;
    if (!(index in hooks.values)) hooks.values[index] = typeof initial === 'function' ? initial() : initial;
    return [hooks.values[index], (value: unknown) => {
      hooks.values[index] = typeof value === 'function' ? value(hooks.values[index]) : value;
    }];
  },
  useRef(current: unknown) {
    const index = hooks.index++;
    return hooks.values[index] ??= { current };
  },
  useReducer(reducer: (value: number) => number, initial: number) {
    const index = hooks.index++;
    hooks.values[index] ??= initial;
    return [hooks.values[index], () => { hooks.values[index] = reducer(hooks.values[index] as number); }];
  },
  useEffect(setup: () => void | (() => void), deps?: unknown[]) {
    const index = hooks.index++;
    const previous = hooks.effects[index];
    if (previous && deps?.every((value, position) => Object.is(value, previous.deps?.[position]))) return;
    const effect = hooks.effects[index] = { deps, cleanup: previous?.cleanup };
    hooks.pending.push(() => { effect.cleanup?.(); effect.cleanup = setup() || undefined; });
  },
}));
vi.mock('../../api/client', async original => ({ ...await original<typeof import('../../api/client')>(),
  api: { history: vi.fn(), send: vi.fn(), resume: vi.fn(), guide: vi.fn(), withdrawGuidance: vi.fn(), expediteGuidance: vi.fn() } }));
vi.mock('../../api/events', () => ({ SessionStream: class {
  setTargets(targets: Map<string, StreamTarget>) { hooks.targets = targets; }
  stop() { hooks.targets.clear(); }
} }));
vi.mock('../../state/conversation', async original => {
  const actual = await original<typeof import('../../state/conversation')>();
  return { ...actual, conversationReducer: vi.fn(actual.conversationReducer) };
});

const page: HistoryPage = {
  events: [{ type: 'turn.started', seq: 1, prompt: 'hello' }, { type: 'message.delta', seq: 2, text: 'old', round: 0 }],
  snapshot_seq: 2, min_seq: 1, has_more: false,
};
const one: SessionSummary = { id: 'one', title: 'One', createdAt: null, updatedAt: 0, busy: true, activitySeq: 2 };
const two: SessionSummary = { ...one, id: 'two', busy: false, activitySeq: 0 };
let sessions: SessionSummary[];
function render(id: string | null) {
  hooks.index = 0;
  const view = useConversation(id, sessions, () => {});
  hooks.pending.splice(0).forEach(run => run());
  return view;
}
function initialize(id: string, seq: number, busy: boolean, pendingGuidance?: import('../../api/types').PendingGuidance[]) {
  const target = hooks.targets.get(id)!;
  target.connection(true);
  target.initialize({ id, seq, after: target.cursor(), busy, runId: busy ? 'run-one' : null, pendingGuidance, reset: false, model: { provider: 'local', name: 'test' } });
  return target;
}

beforeEach(() => {
  hooks.effects.forEach(effect => effect?.cleanup?.());
  hooks.values = []; hooks.effects = []; hooks.pending = [];
  sessions = [one, two];
  const eventTarget = { addEventListener: vi.fn(), removeEventListener: vi.fn() };
  vi.stubGlobal('window', eventTarget);
  vi.stubGlobal('document', { ...eventTarget, visibilityState: 'visible', hasFocus: () => true });
  vi.clearAllMocks();
  vi.mocked(api.history).mockResolvedValue(page);
});

describe('background conversation synchronization', () => {
  it('keeps a running view subscribed after switching away and uses its completed cache on return', async () => {
    render('one'); await Promise.resolve(); render('one');
    const target = initialize('one', 2, true);
    target.ready(2);
    render('two'); await Promise.resolve(); render('two');
    expect(hooks.targets.get('one')).toBe(target);
    vi.mocked(conversationReducer).mockClear();
    target.events([{ type: 'message.delta', seq: 3, text: '+background', round: 0 }, { type: 'turn.completed', seq: 4 }]);
    expect(conversationReducer).toHaveBeenCalledTimes(1);
    sessions = [{ ...one, busy: false, activitySeq: 4 }, two];
    const background = render('two');
    expect(sessionIndicator(sessions[0], background.readThrough.one, background.confirmed.one)).toBe('unread');
    const view = render('one');
    expect(view.busy).toBe(false);
    expect(view.seq).toBe(4);
    expect(view.items.at(-1)).toMatchObject({ kind: 'text', content: 'old+background' });
    expect(api.history).toHaveBeenCalledTimes(2);
  });

  it('starts background catch-up from a newer summary and waits for replay before showing a badge', async () => {
    sessions = [{ ...one, busy: false }, two];
    render(null);
    sessions = [{ ...sessions[0], activitySeq: 4 }, two];
    const unsynced = render(null);
    expect(sessionIndicator(sessions[0], unsynced.readThrough.one, unsynced.confirmed.one ?? 0)).toBeNull();
    await Promise.resolve(); render(null);
    const target = initialize('one', 4, false);
    target.events([{ type: 'message.delta', seq: 3, text: '+final', round: 0 }, { type: 'turn.completed', seq: 4 }]);
    expect(render(null).confirmed.one).toBe(0);
    target.ready(4);
    const synced = render(null);
    expect(sessionIndicator(sessions[0], synced.readThrough.one, synced.confirmed.one)).toBe('unread');
    expect(render('one').items.at(-1)).toMatchObject({ content: 'old+final' });
    expect(api.history).toHaveBeenCalledExactlyOnceWith('one', expect.any(AbortSignal));
  });
});

describe('display history requests', () => {
  it('uses only caller cancellation for both the first page and older pages', async () => {
    const { api: client } = await vi.importActual<typeof import('../../api/client')>('../../api/client');
    const request = vi.fn(async () => Response.json(page));
    vi.stubGlobal('fetch', request);
    try {
      const controller = new AbortController();
      await expect(client.history('one')).resolves.toEqual(page);
      await expect(client.history('one', controller.signal)).resolves.toEqual(page);
      await expect(client.history('one', controller.signal, 2, 10)).resolves.toEqual(page);
      expect(request.mock.calls).toEqual([
        ['/api/sessions/one/history', { signal: undefined }],
        ['/api/sessions/one/history', { signal: controller.signal }],
        ['/api/sessions/one/history?before=2&through=10', { signal: controller.signal }],
      ]);
    } finally { vi.unstubAllGlobals(); }
  });
});

describe('conversation connection recovery', () => {
  it('exposes connection failure and reopens the session through the existing retry action', async () => {
    render('one'); await Promise.resolve(); render('one');
    const failed = hooks.targets.get('one')!;
    failed.error('会话连接失败');
    const broken = render('one');
    expect(broken).toMatchObject({ ready: false, connected: false, error: '会话连接失败' });
    expect(hooks.targets.has('one')).toBe(false);
    broken.retryHistory();
    await Promise.resolve(); render('one');
    expect(hooks.targets.get('one')).not.toBe(failed);
    const reopened = initialize('one', 2, true);
    reopened.ready(2);
    expect(render('one')).toMatchObject({ ready: true, connected: true, error: null });
    expect(api.history).toHaveBeenCalledTimes(2);
  });
});

describe('optimistic sends', () => {
  it('shows two local messages before the network responds, with independent retry IDs', async () => {
    let fail!: (e: Error) => void;
    vi.mocked(api.send).mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }))
      .mockRejectedValueOnce(new Error('offline'));
    const view = render('two');
    expect(view.send('A', ['img'], ['file'])).toBe(true);
    expect(view.send('B', [], [])).toBe(true);
    expect(render('two').outbox.map(m => [m.content, m.retry])).toEqual([['A', false], ['B', false]]);
    expect(render('two').busy).toBe(false);
    fail(new Error('offline'));
    await Promise.resolve();
    const [a, b] = render('two').outbox;
    expect(a.retry && b.retry).toBe(true);
    expect(a.id).not.toBe(b.id);
    vi.mocked(api.send).mockRejectedValueOnce(new Error('busy'));
    render('two').retryMessage(b.id);
    expect(api.send).toHaveBeenLastCalledWith('two', 'B', [], [], b.id);
    await Promise.resolve();
    expect(render('two').outbox).toEqual([a, b]);
  });

  it('keeps an ACK without a journal confirmation optimistic only until the outbox retry window expires', async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(api.send).mockResolvedValueOnce({ accepted: true });
      render('two').send('new message', [], []);
      await Promise.resolve();
      expect(render('two').outbox[0]).toMatchObject({ retry: false });
      vi.advanceTimersByTime(14_999);
      expect(render('two').outbox[0]).toMatchObject({ retry: false });
      vi.advanceTimersByTime(1);
      expect(render('two').outbox[0]).toMatchObject({ retry: true });
    } finally { vi.useRealTimers(); }
  });

  it('merges a turn event arriving before the lost HTTP reply without marking it failed', async () => {
    let fail!: (e: Error) => void;
    vi.mocked(api.send).mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    render('two'); await Promise.resolve(); render('two');
    const target = initialize('two', 2, false);
    target.ready(2);
    render('two').send('new message', [], []);
    const id = render('two').outbox[0].id;
    target.events([{ type: 'turn.started', seq: 3, prompt: 'new message', clientMessageId: id }]);
    fail(new Error('ACK lost'));
    await Promise.resolve();
    const view = render('two');
    expect(view.outbox).toEqual([]);
    expect(view.items.at(-1)).toMatchObject({ id: `user:${id}`, content: 'new message' });
    expect(view.busy).toBe(true);
  });
});

it('retries unconfirmed guidance with the same ID and turn, then reconciles the server queue', async () => {
  vi.mocked(api.guide).mockRejectedValueOnce(new Error('network')).mockResolvedValueOnce({ accepted: true, queued_seq: 3 });
  render('one'); await Promise.resolve(); render('one');
  const stream = initialize('one', 2, true, []); stream.ready(2);
  expect(render('one').guide('change direction', ['pic'], ['file'])).toBe(true);
  await Promise.resolve();
  const local = render('one').guidanceOutbox[0];
  expect(render('one').outbox).toEqual([]);
  expect(local).toMatchObject({ runId: 'run-one', retry: true });
  render('one').retryMessage(local.id);
  expect(api.guide).toHaveBeenCalledTimes(2);
  expect(api.guide).toHaveBeenLastCalledWith('one', local.id, 'run-one', 'change direction', ['pic'], ['file']);
  stream.events([{ type: 'guidance.queued', seq: 3, messageId: local.id, content: 'change direction' }]);
  await Promise.resolve();
  expect(render('one').guidanceOutbox).toEqual([]);
  expect(render('one').guidance).toMatchObject([{ messageId: local.id }]);
  expect(api.send).not.toHaveBeenCalled();
});

it('does not hide a card until SSE confirms withdrawal, and disables duplicate actions', async () => {
  let confirm!: (reply: { withdrawn: boolean }) => void;
  vi.mocked(api.withdrawGuidance).mockImplementationOnce(() => new Promise(resolve => { confirm = resolve; }));
  render('one'); await Promise.resolve(); render('one');
  const stream = initialize('one', 2, true, [{ messageId: 'g', content: 'Queued' }]); stream.ready(2);
  const operation = render('one').withdrawGuidance('g');
  void render('one').expediteGuidance('g');
  expect(api.expediteGuidance).not.toHaveBeenCalled();
  confirm({ withdrawn: true }); await operation;
  expect(render('one').guidance).toHaveLength(1);
  expect(render('one').guidanceActions?.has('g')).toBe(true);
  stream.events([{ type: 'guidance.withdrawn', seq: 3, messageId: 'g' }]);
  expect(render('one').guidance).toEqual([]);
  expect(render('one').guidanceActions?.has('g')).toBe(false);
});


it('preserves rejected guidance and never silently sends it in another turn', async () => {
  vi.mocked(api.guide).mockRejectedValueOnce(new ApiError('本轮已结束', 409));
  vi.mocked(api.send).mockResolvedValueOnce({ accepted: true });
  render('one'); await Promise.resolve(); render('one');
  const stream = initialize('one', 2, true, []); stream.ready(2);
  expect(render('one').guide('new question', [], [])).toBe(true);
  await Promise.resolve();
  const rejected = render('one').guidanceOutbox[0];
  expect(rejected).toMatchObject({ rejected: true, retry: false });
  render('one').sendRejected(rejected.id);
  expect(api.send).not.toHaveBeenCalled();
  stream.events([{ type: 'turn.completed', seq: 3, runId: 'run-one' }]);
  render('one').sendRejected(rejected.id);
  expect(api.send).toHaveBeenCalledExactlyOnceWith('one', 'new question', [], [], expect.any(String));
  expect(render('one').outbox[0].id).not.toEqual(rejected.id);
});

it('treats an already-delivered urgent request as silent synchronization', async () => {
  vi.mocked(api.expediteGuidance).mockResolvedValueOnce({ accepted: true, already_applied: true });
  render('one'); await Promise.resolve(); render('one');
  const stream = initialize('one', 2, true, [{ messageId: 'g', content: 'Queued' }]); stream.ready(2);
  await render('one').expediteGuidance('g');
  stream.events([{ type: 'guidance.applied', seq: 3, messageId: 'g', content: 'Queued' }]);
  expect(render('one').guidance).toEqual([]);
  expect(render('one').error).toBeNull();
  expect(render('one').guidanceActions?.has('g')).toBe(false);
});


it('uses run id and failed sequence once and waits for the journal before clearing a resumable failure', async () => {
  vi.mocked(api.resume).mockResolvedValue({ accepted: true });
  render('one'); await Promise.resolve(); render('one');
  const target = initialize('one', 2, true);
  target.ready(2);
  target.events([{ seq: 3, type: 'turn.failed', runId: 'run-one', recoverable: true, reason: 'disconnected' }]);
  const failed = render('one');
  expect(failed.recoverable?.seq).toBe(3);
  expect(await failed.resume()).toBe(true);
  const accepted = render('one');
  expect(accepted.error).toBe('disconnected');
  expect(accepted.pending).toBe('resume');
  expect(await accepted.resume()).toBe(false);
  expect(api.resume).toHaveBeenCalledExactlyOnceWith('one', 'run-one', 3);
  expect(api.send).not.toHaveBeenCalled();
  target.events([{ seq: 4, type: 'turn.resumed', runId: 'run-one', failedSeq: 3 }]);
  const resumed = render('one');
  expect(resumed.busy).toBe(true);
  expect(resumed.error).toBeNull();
  expect(resumed.recoverable).toBeNull();
  expect(resumed.pending).toBeNull();
});
