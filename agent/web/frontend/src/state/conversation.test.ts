import { describe, expect, it } from 'vitest';
import type { AgentEvent, SessionState } from '../api/types';
import { conversationReducer as reduce, emptyConversation, type Conversation } from './conversation';

const model = { provider: 'deepseek', name: 'deepseek-chat' };
const initialState = (seq: number, busy = false): SessionState => ({ id: 'test', seq, after: 0, reset: false, busy, model });
const start: AgentEvent = { seq: 1, type: 'turn.started', prompt: 'hello', runId: 'run' };
const modelStart: AgentEvent = { seq: 2, type: 'model.started', round: 0, runId: 'run' };
const text: AgentEvent = { seq: 3, type: 'message.delta', text: 'partial', round: 0, runId: 'run' };
const requested: AgentEvent = { seq: 4, type: 'tool.requested', tool: 'search', callId: 'call', arguments: { query: 'hello' } };
const completed: AgentEvent = { seq: 5, type: 'tool.completed', tool: 'search', callId: 'call', result: 'found' };

function replay(events: AgentEvent[], snap = initialState(events.at(-1)?.seq ?? 0)): Conversation {
  const view = reduce(reduce(emptyConversation(), { type: 'initialize', session: snap }), { type: 'events', events });
  return reduce(view, { type: 'ready', seq: snap.seq });
}

describe('existing event protocol -> conversation', () => {
  it('keeps turn time metadata out of live and restored chat items', () => {
    const timedStart: AgentEvent = { ...start, currentTime: '2026-11-04T23:59:59+08:00' };
    const expected = replay([start, modelStart, text]);
    const live = reduce(reduce(emptyConversation(), { type: 'initialize', session: initialState(3, true) }),
      { type: 'events', events: [timedStart, modelStart, text] });
    expect(live.items).toEqual(expected.items);
    const restored = reduce(emptyConversation(), { type: 'history', page: {
      events: [timedStart, modelStart, text], snapshot_seq: 3, min_seq: 1, has_more: false,
    } });
    expect(restored.items).toEqual(expected.items);
    expect(JSON.stringify(restored.items)).not.toContain(timedStart.currentTime);
  });

  it('does not render runtime mailbox notices in live or restored conversation', () => {
    const notice: AgentEvent = { seq: 4, type: 'mailbox.notified', messageIds: ['private-mail-id'] };
    const before = replay([start, modelStart, text], initialState(3, true));
    const live = reduce(before, { type: 'events', events: [notice] });
    expect(live.items).toEqual(before.items);
    const restored = replay([start, modelStart, text, notice], initialState(4, true));
    expect(restored.items).toEqual(before.items);
    expect(JSON.stringify(restored.items)).not.toContain('private-mail-id');
  });

  it('keeps runtime notices out of both live and HTTP-restored chat bubbles', () => {
    const events: AgentEvent[] = [
      { ...start, currentTime: '2026-11-09T23:00:00+08:00' }, modelStart, text,
      { seq: 4, type: 'mailbox.notified', messageIds: ['internal-mail-marker'] },
      { seq: 5, type: 'completion.reminded', content: 'internal-submit-marker' },
    ];
    const expected = replay([start, modelStart, text]).items;
    const live = replay(events, { ...initialState(5, true), model: { provider: 'local-qwen3p5-9b', name: 'local-qwen3p5-9b' } });
    const restored = reduce(emptyConversation(), { type: 'history', page: {
      events, snapshot_seq: 5, min_seq: 1, has_more: false,
    } });
    expect(live.items).toEqual(expected);
    expect(restored.items).toEqual(expected);
  });

  it('replays local interruptions and skipped tools without ending the turn', () => {
    const events: AgentEvent[] = [start, modelStart, text,
      { seq: 4, type: 'model.interrupted', round: 0, answer: 'partial text' },
      { seq: 5, type: 'model.started', round: 1 }, { ...requested, seq: 6 },
      { ...completed, seq: 7, status: 'interrupted' },
      { ...completed, seq: 8, callId: 'never-started', status: 'skipped' },
      { seq: 9, type: 'mailbox.correction', messageId: 'correction-id', senderId: 'parent', content: 'new plan' },
    ];
    const view = replay(events, initialState(9, true));
    expect(view.busy).toBe(true);
    expect(view.items).toHaveLength(5);
    expect(view.items[1]).toMatchObject({ content: 'partial text' });
    expect(view.items[2]).toMatchObject({ status: 'interrupted' });
    expect(view.items[3]).toMatchObject({ status: 'skipped' });
    expect(view.items[4]).toMatchObject({ name: 'agent_correction', result: 'new plan', arguments: { sender_id: 'parent' } });
  });

  it('waits for explicit replay completion, including empty history', () => {
    const empty = reduce(emptyConversation(), { type: 'initialize', session: initialState(0) });
    expect(empty.ready).toBe(false);
    expect(reduce(empty, { type: 'ready', seq: 0 }).ready).toBe(true);
    const partial = reduce(emptyConversation(), { type: 'initialize', session: initialState(3) });
    expect(reduce(partial, { type: 'ready', seq: 3 }).ready).toBe(false);
  });

  it('retains messages across reconnect and corrects a restarted runtime at the same seq', () => {
    const view = replay([start, modelStart, text, requested], initialState(4, true));
    const disconnected = reduce(view, { type: 'disconnected' });
    expect(disconnected.ready).toBe(false);
    const resumed = reduce(disconnected, { type: 'initialize', session: { ...initialState(4), after: 4 } });
    expect(resumed.items).toEqual(view.items);
    expect(resumed.ready).toBe(false);
    const ready = reduce(resumed, { type: 'ready', seq: 4 });
    expect(ready.ready).toBe(true);
    expect(ready.busy).toBe(false);
    expect(ready.items[2]).toMatchObject({ status: 'interrupted' });
  });

  it('deduplicates replay after reconnect and preserves partial assistant text', () => {
    const view = replay([start, modelStart, text], initialState(3, true));
    const resumed = reduce(view, { type: 'initialize', session: { ...initialState(5), after: 3 } });
    const caughtUp = reduce(resumed, { type: 'events', events: [text, { ...text, seq: 4, text: ' rest' },
      { seq: 5, type: 'turn.completed' }] });
    expect(caughtUp.ready).toBe(false);
    const ready = reduce(caughtUp, { type: 'ready', seq: 5 });
    expect(ready.items).toHaveLength(2);
    expect(ready.items[1]).toMatchObject({ content: 'partial rest' });
    expect(reduce(ready, { type: 'events', events: [text] })).toEqual(ready);
  });

  it('clears stale state only when the server resets an ahead cursor', () => {
    const view = replay([start, modelStart, text], initialState(3, true));
    const reset = reduce(view, { type: 'initialize', session: { ...initialState(1), reset: true } });
    expect(reset.items).toEqual([]);
    expect(reset.seq).toBe(0);
    expect(reduce(reduce(reset, { type: 'events', events: [start] }), { type: 'ready', seq: 1 }).ready).toBe(true);
  });

  it('keeps current image names and selected model while replaying older metadata', () => {
    const image = { id: 'img', name: 'latest', ordinal: 1, filename: 'x.png', mime: 'image/png', width: 1, height: 1, size: 1 };
    const selected = { provider: 'local', name: 'selected' };
    const view = replay([{ ...start, images: [{ ...image, name: 'old' }] },
      { seq: 2, type: 'model.started', round: 0 },
      { seq: 3, type: 'model.changed', new: model }], { ...initialState(3), model: selected, images: [image] });
    expect(view.images[0].name).toBe('latest');
    expect(view.model).toEqual(selected);
  });

  it('keeps the restored route even before replay reaches session.ready', () => {
    const ordinary = { provider: 'gpt', name: 'gpt-6.3-astra' };
    const dedicated = { ...ordinary, provider: 'gpt-res' };
    const session = { ...initialState(1), model: dedicated };
    let view = reduce(emptyConversation(), { type: 'initialize', session });
    view = reduce(view, { type: 'events', events: [{ seq: 1, type: 'model.changed', new: ordinary }] });
    expect(view.model).toEqual(dedicated);
    view = reduce(view, { type: 'ready', seq: 1 });
    view = reduce(view, { type: 'events', events: [{ seq: 2, type: 'model.changed', new: ordinary }] });
    expect(view.model).toEqual(ordinary);
  });

  it('shows accepted guidance while the earlier assistant and complete tool batch keep updating above it', () => {
    const queued: AgentEvent = { seq: 4, type: 'guidance.queued', messageId: 'g', content: 'new requirements' };
    const view = replay([start, modelStart, text, queued,
      { ...text, seq: 5, text: ' continues' }, { ...requested, seq: 6 }, { ...completed, seq: 7 }], initialState(7, true));
    expect(view.items).toMatchObject([{ role: 'user' }, { role: 'assistant', content: 'partial continues' },
      { kind: 'tool', status: 'completed' }, { role: 'user', content: 'new requirements', guidance: 'queued' }]);
    const next = reduce(view, { type: 'events', events: [
      { seq: 8, type: 'guidance.applied', messageId: 'g', content: 'new requirements' },
      { seq: 9, type: 'model.started', round: 1 }, { ...text, seq: 10, round: 1, text: 'guided response' },
      { seq: 11, type: 'report.submitted', content: 'revised report' }, { seq: 12, type: 'turn.completed' },
    ] });
    expect(next.items).toMatchObject([{ role: 'user' }, { role: 'assistant' }, { kind: 'tool' },
      { role: 'user', content: 'new requirements', guidance: 'applied' }, { kind: 'report', content: 'revised report' }]);
  });

  it('preserves queued guidance after cancellation or restart until explicitly applied or undelivered', () => {
    const queued: AgentEvent = { seq: 3, type: 'guidance.queued', messageId: 'g', content: 'not yet delivered' };
    expect(replay([start, modelStart, queued], initialState(3, false)).items[1]).toMatchObject({ guidance: 'queued' });
    expect(replay([start, modelStart, queued, { seq: 4, type: 'turn.cancelled' }]).items[1])
      .toMatchObject({ guidance: 'queued' });
    const view = replay([start, modelStart, queued, { seq: 4, type: 'guidance.undelivered', messageId: 'g' },
      { seq: 5, type: 'turn.cancelled' }]);
    expect(view.items[1]).toMatchObject({ role: 'user', content: 'not yet delivered', guidance: 'undelivered' });
    const resumed = reduce(replay([start, modelStart, queued, { seq: 4, type: 'turn.cancelled' }]),
      { type: 'events', events: [
        { seq: 5, type: 'turn.started', prompt: 'continue' },
        { seq: 6, type: 'guidance.applied', messageId: 'g', content: 'not yet delivered' },
      ] });
    expect(resumed.items[2]).toMatchObject({ guidance: 'applied' });
    const reported = reduce(resumed, { type: 'events', events: [{ seq: 7, type: 'report.submitted', content: 'done' }] });
    expect(reported.items[2]).toMatchObject({ guidance: 'applied' });
    expect(reported.items.at(-1)).toMatchObject({ kind: 'report', process: [] });
  });
  it('recovers queued guidance from an initialization snapshot and never resurrects it during history pagination', () => {
    const oldQueue = { type: 'guidance.queued', seq: 2, messageId: 'withdrawn', content: 'old draft' } as const;
    const current = { messageId: 'g', content: 'pending across turns', urgent: true };
    const before = reduce(emptyConversation(), { type: 'history', page: {
      events: [{ ...start, seq: 3 }, { ...modelStart, seq: 4 }], snapshot_seq: 4, min_seq: 3, has_more: true,
    } });
    let view = reduce(before, { type: 'initialize', session: {
      ...initialState(5, true), runId: 'run', pendingGuidance: [current],
    } });
    view = reduce(view, { type: 'events', events: [{ type: 'guidance.withdrawn', seq: 5, messageId: 'withdrawn' }] });
    view = reduce(view, { type: 'ready', seq: 5 });
    expect(view.items.at(-1)).toMatchObject({ id: 'guidance:g', guidance: 'queued', urgent: true });
    view = reduce(view, { type: 'events', events: [{ type: 'guidance.applied', seq: 6, messageId: 'g', content: current.content }] });
    view = reduce(view, { type: 'history', older: true, page: { events: [start, oldQueue], min_seq: 1, snapshot_seq: 4, has_more: false } });
    expect(view.items.map(item => item.id)).toEqual(['user:1', 'user:3', 'guidance:g']);
    expect(view.items.at(-1)).toMatchObject({ guidance: 'applied' });
  });

  it('preserves FIFO when marking a queued message urgent and removes only the withdrawn message', () => {
    const view = replay([start,
      { type: 'guidance.queued', seq: 2, messageId: 'a', content: 'A' },
      { type: 'guidance.queued', seq: 3, messageId: 'b', content: 'B' },
      { type: 'guidance.queued', seq: 4, messageId: 'c', content: 'C' },
      { type: 'guidance.urgent', seq: 5, messageId: 'c' },
      { type: 'guidance.withdrawn', seq: 6, messageId: 'b' },
    ], initialState(6, true));
    expect(view.items.map(item => item.id)).toEqual(['user:1', 'guidance:a', 'guidance:c']);
    expect(view.items[2]).toMatchObject({ urgent: true });
  });

  it('keeps rejected operations distinct from executed tools on replay', () => {
    const view = replay([start, requested, { ...completed, result: '[tool denied] 用户拒绝本次操作' }]);
    expect(view.items[1]).toMatchObject({ status: 'rejected' });
  });
  it('restores partial output while the same turn is still running', () => {
    const view = replay([start, modelStart, text], initialState(3, true));
    expect(view.ready).toBe(true);
    expect(view.busy).toBe(true);
    expect(view.items).toMatchObject([{ role: 'user', content: 'hello' }, { role: 'assistant', content: 'partial' }]);
    const next = reduce(view, { type: 'events', events: [{ ...text, seq: 4, text: ' answer' }] });
    expect(next.items[1]).toMatchObject({ content: 'partial answer' });
    expect(next.items).toHaveLength(2);
  });

  it('has identical output for batched history and individually received events', () => {
    const events: AgentEvent[] = [start, modelStart, text, requested, completed, { seq: 6, type: 'turn.completed' }];
    const initial = reduce(emptyConversation(), { type: 'initialize', session: initialState(6) });
    const live = reduce(events.reduce((state, event) => reduce(state, { type: 'events', events: [event] }), initial), { type: 'ready', seq: 6 });
    expect(live).toEqual(replay(events));
    expect(live.items[2]).toMatchObject({ name: 'search', result: 'found', status: 'completed' });
  });

  it('ignores duplicate and older records after an SSE reconnect', () => {
    const view = replay([start, modelStart, text], initialState(3, true));
    expect(reduce(view, { type: 'events', events: [start, modelStart, text] })).toEqual(view);
  });

  it('marks unfinished old tools as interrupted when the runtime is idle', () => {
    const view = replay([start, modelStart, text, requested], initialState(4, false));
    expect(view.busy).toBe(false);
    expect(view.items[2]).toMatchObject({ status: 'interrupted' });
    expect(view.items[1]).toMatchObject({ content: 'partial' });
  });

  it('does not finish loading or enable sending halfway through history replay', () => {
    const view = replay([start, modelStart], initialState(4, true));
    expect(view.ready).toBe(false);
    const next = reduce(view, { type: 'events', events: [text, requested] });
    expect(next.ready).toBe(false);
    expect(reduce(next, { type: 'ready', seq: 4 }).ready).toBe(true);
    expect(next.busy).toBe(true);
  });

  it('does not apply an old initialState to newer live events', () => {
    const view = replay([start, modelStart, text], initialState(2, false));
    expect(view.ready).toBe(true);
    // The replay watermark was crossed at seq=2; a later live turn updates it.
    const next = reduce(view, { type: 'events', events: [{ seq: 4, type: 'turn.started', prompt: 'next' }] });
    expect(next.busy).toBe(true);
  });

  it('handles cancellation and failure without leaving running tool cards', () => {
    for (const event of [{ seq: 5, type: 'turn.cancelled' }, { seq: 5, type: 'turn.failed', reason: 'offline' }] as AgentEvent[]) {
      const view = replay([start, modelStart, text, requested, event]);
      expect(view.busy).toBe(false);
      expect(view.items[2]).toMatchObject({ status: 'interrupted' });
      if (event.type === 'turn.failed') expect(view.error).toBe('offline');
    }
  });

  it('starts a new assistant bubble after a tool round', () => {
    const view = replay([start, modelStart, text, requested, completed,
      { seq: 6, type: 'model.started', round: 1 },
      { seq: 7, type: 'message.delta', text: 'final', round: 1 },
      { seq: 8, type: 'turn.completed' }]);
    expect(view.items).toHaveLength(4);
    expect(view.items[3]).toMatchObject({ role: 'assistant', content: 'final' });
  });

  it('advances the cursor for legacy reasoning deltas without text', () => {
    const view = replay([start, { seq: 2, type: 'reasoning.delta' }], initialState(2, true));
    expect(view.seq).toBe(2);
    expect(view.ready).toBe(true);
    expect(view.items).toHaveLength(1);
  });

  it('keeps a submit reminder internal and leaves the original turn running', () => {
    const view = replay([start, modelStart, text,
      { seq: 4, type: 'completion.reminded', content: 'Call submit with the final report.' }], initialState(4, true));
    expect(view.seq).toBe(4);
    expect(view.busy).toBe(true);
    expect(view.error).toBeNull();
    expect(view.items).toMatchObject([{ role: 'user', content: 'hello' }, { role: 'assistant', content: 'partial' }]);
    expect(view.items).toHaveLength(2);
  });

  it('handles a new empty session and fully clears state on a session change', () => {
    expect(replay([]).ready).toBe(true);
    expect(reduce(replay([start, modelStart, text]), { type: 'reset' })).toEqual(emptyConversation());
  });

  it('replays context progress and keeps the completed marker outside submitted process', () => {
    const events: AgentEvent[] = [start,
      { seq: 2, type: 'context.compaction.started', compactionId: 'compact', beforeTokens: 33000 },
      { seq: 3, type: 'context.compacted', compactionId: 'compact', beforeTokens: 33000, afterTokens: 9000 },
      { ...modelStart, seq: 4 }, { ...text, seq: 5 },
      { seq: 6, type: 'report.submitted', content: 'final' }, { seq: 7, type: 'turn.completed' }];
    const view = replay(events);
    expect(view.items).toMatchObject([{ role: 'user' }, { kind: 'context', status: 'completed' },
      { kind: 'report', content: 'final', process: [{ kind: 'text', content: 'partial' }] }]);
    const live = reduce(events.reduce((state, event) => reduce(state, { type: 'events', events: [event] }),
      reduce(emptyConversation(), { type: 'initialize', session: initialState(7) })), { type: 'ready', seq: 7 });
    expect(live).toEqual(view);
    expect(reduce(view, { type: 'events', events })).toEqual(view);
  });

  it('shows active compression only while running and settles interrupted replay', () => {
    const progress: AgentEvent = { seq: 2, type: 'context.compaction.started', compactionId: 'compact', beforeTokens: 33000 };
    expect(replay([start, progress], initialState(2, true)).items[1]).toMatchObject({ status: 'running' });
    expect(replay([start, progress], initialState(2, false)).items[1]).toMatchObject({ status: 'interrupted' });
    for (const ending of [
      { seq: 3, type: 'context.compaction.cancelled', compactionId: 'compact' },
      { seq: 3, type: 'context.compaction.failed', compactionId: 'compact', reason: 'invalid summary' },
    ] as AgentEvent[]) {
      const view = replay([start, progress, ending]);
      expect(view.items[1]).toMatchObject({ status: ending.type === 'context.compaction.cancelled' ? 'cancelled' : 'failed' });
    }
  });

  it('renders submit as one report without a duplicate tool card, including replay', () => {
    const events: AgentEvent[] = [start, modelStart,
      { seq: 3, type: 'tool.requested', callId: 'submit', tool: 'submit', arguments: { content: '# Result' } },
      { seq: 4, type: 'tool.completed', callId: 'submit', tool: 'submit', result: 'Report submitted.' },
      { seq: 5, type: 'report.submitted', content: '# Result' },
      { seq: 6, type: 'turn.completed' }];
    const view = replay(events);
    expect(view.items).toEqual([
      expect.objectContaining({ kind: 'text', role: 'user' }),
      expect.objectContaining({ kind: 'report', content: '# Result' }),
    ]);
    expect(reduce(view, { type: 'events', events })).toEqual(view);
    expect(view.busy).toBe(false);
  });

  it('folds model and tool loops into the submitted answer using the full execution duration', () => {
    const view = replay([
      { ...start, time: 1e9 }, modelStart, text, requested, completed,
      { seq: 6, type: 'model.started', round: 1 },
      { seq: 7, type: 'message.delta', text: 'done', round: 1 },
      { seq: 8, type: 'report.submitted', content: '# Result', time: 66e9 },
      { seq: 9, type: 'turn.completed' },
    ]);
    expect(view.items).toHaveLength(2);
    expect(view.items[1]).toMatchObject({ kind: 'report', content: '# Result', durationSeconds: 65,
      process: [{ content: 'partial' }, { name: 'search', result: 'found' }, { content: 'done' }] });
  });

  it('keeps a manually requested background-result response in its own user turn', () => {
    const view = replay([
      start, modelStart, text, { seq: 4, type: 'turn.completed' },
      { seq: 5, type: 'turn.started', prompt: '处理后台任务', time: 10e9 },
      { seq: 6, type: 'model.started', round: 0 },
      { seq: 7, type: 'message.delta', text: 'reading report', round: 0 },
      { seq: 8, type: 'report.submitted', content: 'result', time: 12e9 },
      { seq: 9, type: 'turn.completed' },
    ]);
    expect(view.items).toHaveLength(4);
    expect(view.items[1]).toMatchObject({ content: 'partial' });
    expect(view.items[2]).toMatchObject({ role: 'user', content: '处理后台任务' });
    expect(view.items[3]).toMatchObject({ content: 'result', durationSeconds: 2, process: [{ content: 'reading report' }] });
  });
});


describe('bounded history and live event merging', () => {
  it('reconnects a cached view without deleting its loaded history, then catches up', () => {
    const page = { events: [{ ...start, seq: 10 }, { ...text, seq: 11 }],
      snapshot_seq: 11, min_seq: 10, has_more: true };
    const cached = reduce(emptyConversation(), { type: 'history', page });
    const restored = reduce(cached, { type: 'disconnected' });
    expect(restored.items).toEqual(cached.items);
    expect(restored.ready).toBe(false);
    expect(restored.session).toBeNull();
    expect(restored.snapshotSeq).toBe(11);
    const fresh = reduce(restored, { type: 'initialize', session: { ...initialState(12), after: 11 } });
    const caughtUp = reduce(fresh, { type: 'events', events: [{ seq: 12, type: 'turn.completed' }] });
    expect(reduce(caughtUp, { type: 'ready', seq: 12 }).ready).toBe(true);
    expect(caughtUp.items).toEqual(cached.items);
  });

  it('opens a recent page at a nonzero seq and accepts the next SSE event', () => {
    const page = { events: [{ ...start, seq: 10 }, { ...text, seq: 11 }], snapshot_seq: 11,
      min_seq: 10, has_more: true };
    const recent = reduce(emptyConversation(), { type: 'history', page });
    expect(recent.items).toMatchObject([{ role: 'user' }, { content: 'partial' }]);
    expect(recent.seq).toBe(11);
    const active = reduce(recent, { type: 'events', events: [{ ...text, seq: 12, text: ' live' }] });
    expect(active.items[1]).toMatchObject({ content: 'partial live' });
    expect(active.minSeq).toBe(10);
  });

  it('joins a page after its snapshot with newer live events and retains metadata', () => {
    const selected = { provider: 'local', name: 'latest' };
    const recent = { events: [{ ...start, seq: 10 }, { ...text, seq: 11 }],
      snapshot_seq: 11, min_seq: 10, has_more: true };
    let view = reduce(emptyConversation(), { type: 'history', page: recent });
    view = reduce(view, { type: 'initialize', session: { ...initialState(13, false), after: 11, model: selected } });
    view = reduce(view, { type: 'events', events: [
      { ...text, seq: 12, text: ' next' }, { seq: 13, type: 'turn.completed' },
    ] });
    view = reduce(view, { type: 'ready', seq: 13 });
    const older = { events: [{ ...start, seq: 8 }, { seq: 9, type: 'turn.completed' as const }],
      snapshot_seq: 11, min_seq: 8, has_more: true };
    const joined = reduce(view, { type: 'history', page: older, older: true });
    expect(joined.minSeq).toBe(8);
    expect(joined.seq).toBe(13);
    expect(joined.ready).toBe(true);
    expect(joined.busy).toBe(false);
    expect(joined.model).toEqual(selected);
    expect(joined.items.at(-1)).toMatchObject({ content: 'partial next' });
  });

  it('rebuilds older pages once with the same report renderer while preserving live deltas', () => {
    const recent = { events: [{ ...start, seq: 10 }, { ...text, seq: 11 }],
      snapshot_seq: 11, min_seq: 10, has_more: true };
    let view = reduce(emptyConversation(), { type: 'history', page: recent });
    view = reduce(view, { type: 'events', events: [{ ...text, seq: 12, text: ' live' }] });
    const older = { events: [{ ...start, seq: 6 }, { seq: 7, type: 'report.submitted' as const, content: 'old report' },
      { seq: 8, type: 'turn.completed' as const }, { seq: 9, type: 'model.changed' as const, new: model }],
      snapshot_seq: 11, min_seq: 6, has_more: true };
    const joined = reduce(view, { type: 'history', page: older, older: true });
    expect(joined.items[1]).toMatchObject({ kind: 'report', content: 'old report' });
    expect(joined.items.at(-1)).toMatchObject({ content: 'partial live' });
    expect(joined.seq).toBe(12);
    expect(joined.minSeq).toBe(6);
    expect(reduce(joined, { type: 'events', events: [{ ...text, seq: 12 }] })).toEqual(joined);
    expect(reduce(joined, { type: 'history', page: older, older: true })).toEqual(joined);
  });
});

describe('context usage snapshot and live updates', () => {
  const usage = { usedTokens: 1000, limitTokens: 128000, estimated: true };
  const measured: AgentEvent = { seq: 1, type: 'context.measured', ...usage };
  it('restores snapshot usage and ignores older measurements during replay', () => {
    const current = { ...usage, usedTokens: 2000 };
    const view = replay([measured], { ...initialState(1), contextUsage: current });
    expect(view.contextUsage).toEqual(current);
  });
  it('updates live measurements without adding chat messages and invalidates on model switch', () => {
    const view = reduce(emptyConversation(), { type: 'events', events: [measured] });
    expect(view.contextUsage).toEqual(usage);
    expect(view.items).toEqual([]);
    const switched = reduce(view, { type: 'events', events: [{ seq: 2, type: 'model.changed', new: model }] });
    expect(switched.contextUsage).toBeNull();
  });
  it('keeps current usage when loading an older history page', () => {
    const first = reduce(emptyConversation(), { type: 'history', page: {
      events: [{ ...measured, seq: 2 }], snapshot_seq: 2, min_seq: 2, has_more: true,
    } });
    const loaded = reduce(first, { type: 'history', older: true, page: {
      events: [{ ...measured, usedTokens: 10 }], snapshot_seq: 2, min_seq: 1, has_more: false,
    } });
    expect(loaded.contextUsage).toEqual(usage);
  });
});


describe('bash process metadata', () => {
  const request: AgentEvent = { seq: 1, type: 'tool.requested', tool: 'bash', callId: 'bash', arguments: { command: 'echo hello' } };
  const running: AgentEvent = { seq: 2, type: 'tool.process', tool: 'bash', callId: 'bash',
    process: { pid: 123, pgid: 123, exitCode: null, reason: 'running' } };
  const exited: AgentEvent = { ...running, seq: 3, process: { ...running.process, exitCode: 7, reason: 'exited' } };
  const complete: AgentEvent = { seq: 4, type: 'tool.completed', tool: 'bash', callId: 'bash', result: 'hello' };

  it('updates process without losing arguments or result and ignores legacy display images', () => {
    let view = reduce(emptyConversation(), { type: 'events', events: [request, running] });
    expect(view.items[0]).toMatchObject({ arguments: request.arguments, status: 'running', process: running.process });
    view = reduce(view, { type: 'events', events: [exited, complete] });
    expect(view.items[0]).toMatchObject({ arguments: request.arguments, result: 'hello', status: 'completed', process: exited.process });
    const withImage = { ...complete, seq: 5, images: [{ id: 'image', name: 'image', ordinal: 1, filename: 'x.png', mime: 'image/png', width: 1, height: 1, size: 1 }] };
    view = reduce(view, { type: 'events', events: [withImage, { ...exited, seq: 6 }] });
    expect(view.items[0]).toMatchObject({ arguments: request.arguments, result: 'hello', readImageIds: [], process: exited.process });
  });

  it('replays process metadata through HTTP history and report execution items', () => {
    const events: AgentEvent[] = [start, { ...request, seq: 2 }, { ...running, seq: 3 }, { ...exited, seq: 4 },
      { ...complete, seq: 5 }, { seq: 6, type: 'report.submitted', content: 'done' }];
    const live = reduce(emptyConversation(), { type: 'events', events });
    const restored = reduce(emptyConversation(), { type: 'history', page: {
      events, snapshot_seq: 6, min_seq: 1, has_more: false,
    } });
    expect(restored.items).toEqual(live.items);
    expect(restored.items[1]).toMatchObject({ kind: 'report', process: [{ process: exited.process }] });
    const updated = reduce(restored, { type: 'events', events: [{ ...exited, seq: 7, process: { ...exited.process, reason: 'timeout' } }] });
    expect(updated.items[1]).toMatchObject({ kind: 'report', process: [{ process: { reason: 'timeout' } }] });
  });

  it('catches up after disconnect and updates a reported tool instead of duplicating it', () => {
    const begin: AgentEvent[] = [start, { ...request, seq: 2, runId: 'run' }];
    const missed: AgentEvent[] = [
      { ...running, seq: 3, runId: 'run' },
      { seq: 4, type: 'report.submitted', content: 'done', runId: 'run' },
      { ...exited, seq: 5, runId: 'run' },
      { ...complete, seq: 6, runId: 'run' },
      { seq: 7, type: 'turn.completed', runId: 'run' },
    ];
    const live = replay(begin, initialState(2, true));
    expect(live.items[1]).toMatchObject({ kind: 'tool', arguments: request.arguments });
    const offline = reduce(live, { type: 'disconnected' });
    expect(offline.items).toEqual(live.items);
    const resumed = reduce(offline, { type: 'initialize', session: { ...initialState(7), after: 2 } });
    const received = reduce(resumed, { type: 'events', events: [begin[1], ...missed] });
    const ready = reduce(received, { type: 'ready', seq: 7 });
    const refreshed = reduce(emptyConversation(), { type: 'history', page: {
      events: [...begin, ...missed], min_seq: 1, snapshot_seq: 7, has_more: false,
    } });
    expect(ready.items).toEqual(refreshed.items);
    expect(ready.items).toHaveLength(2);
    expect(ready.items[1]).toMatchObject({ kind: 'report', process: [
      { kind: 'tool', arguments: request.arguments, process: exited.process, result: 'hello', status: 'completed' },
    ] });
  });

  it('keeps calls with the same provider ID in different runs separate', () => {
    const view = reduce(emptyConversation(), { type: 'events', events: [
      { ...request, runId: 'old' }, { ...complete, seq: 2, runId: 'old', result: 'old result' },
      { ...request, seq: 3, runId: 'new', arguments: { command: 'new command' } },
      { ...complete, seq: 4, runId: 'new', result: 'new result' },
    ] });
    expect(view.items.map(item => item.id)).toHaveLength(2);
    expect(new Set(view.items.map(item => item.id)).size).toBe(2);
    expect(view.items).toMatchObject([
      { arguments: request.arguments, result: 'old result' },
      { arguments: { command: 'new command' }, result: 'new result' },
    ]);
  });

  it('restores a tool from its result alone and updates the same record when its process arrives', () => {
    const result = { ...complete, runId: 'run' };
    const restored = reduce(emptyConversation(), { type: 'history', page: {
      events: [result], min_seq: 4, snapshot_seq: 4, has_more: true,
    } });
    const view = reduce(restored, { type: 'events', events: [{ ...exited, seq: 5, runId: 'run' }] });
    expect(view.items).toHaveLength(1);
    expect(view.items[0]).toMatchObject({ kind: 'tool', result: 'hello', process: exited.process });
    expect(view.items[0]).not.toHaveProperty('arguments');
  });

  it('supports a page beginning at tool.process without inventing arguments or an exit code', () => {
    const view = reduce(emptyConversation(), { type: 'history', page: {
      events: [running], snapshot_seq: 2, min_seq: 2, has_more: true,
    } });
    expect(view.items[0]).toEqual({ id: 'tool:bash', kind: 'tool', name: 'bash', status: 'running', process: running.process });
  });

  it('does not invent metadata for old bash records or unknown tools', () => {
    const view = reduce(emptyConversation(), { type: 'events', events: [request, complete,
      { ...requested, seq: 5 }, { ...completed, seq: 6 }] });
    for (const item of view.items) expect(item).not.toHaveProperty('process');
  });
});

describe('interactive questions', () => {
  const asked: AgentEvent = { seq: 3, type: 'question.requested', questionId: 'q1', callId: 'ask1',
    question: '选择一个方向', options: [
      { title: '方向甲', description: '先验证接口' }, { title: '方向乙', description: '先验证布局' },
    ] };
  const events: AgentEvent[] = [start,
    { seq: 2, type: 'tool.requested', callId: 'ask1', tool: 'ask_user', arguments: {} }, asked];
  it('replaces the generic tool card with a pending question and keeps the full answer', () => {
    let view = reduce(emptyConversation(), { type: 'events', events });
    expect(view.items).toHaveLength(2);
    expect(view.items[1]).toMatchObject({ kind: 'question', status: 'pending', options: asked.options });
    view = reduce(view, { type: 'events', events: [
      { seq: 4, type: 'question.answered', questionId: 'q1', callId: 'ask1', answer: { option_index: 1, text: '方向乙\n先验证布局' } },
      { seq: 5, type: 'tool.completed', callId: 'ask1', tool: 'ask_user', result: 'answered' },
      { seq: 6, type: 'report.submitted', content: 'done' },
    ] });
    expect(view.items.filter(item => item.kind === 'question')).toEqual([
      expect.objectContaining({ status: 'answered', answer: { option_index: 1, text: '方向乙\n先验证布局' } }),
    ]);
    expect(view.items.some(item => item.kind === 'tool')).toBe(false);
  });
  it('restores open questions from history and marks cancelled questions', () => {
    const history: AgentEvent[] = [...events.slice(0, 2), { ...asked, options: [] },
      { seq: 4, type: 'question.cancelled', questionId: 'q1', callId: 'ask1' }];
    const view = reduce(emptyConversation(), { type: 'history', page: {
      events: history, snapshot_seq: 4, min_seq: 1, has_more: false,
    } });
    expect(view.items[1]).toMatchObject({ kind: 'question', options: [], status: 'cancelled' });
  });
  it('does not leave unanswered questions interactive after a stopped turn', () => {
    const view = reduce(emptyConversation(), { type: 'events', events: [...events, { seq: 4, type: 'turn.cancelled' }] });
    expect(view.items[1]).toMatchObject({ kind: 'question', status: 'cancelled' });
  });
});

it('preserves the original transcript through recovery, failure, and same-turn resume replay', () => {
  const time = 1_800_000_000_000_000_000;
  const interrupted: AgentEvent = { seq: 6, type: 'model.interrupted', runId: 'run', round: 0, answer: 'partial', reason: 'stream_interrupted' };
  const recovering: AgentEvent = { seq: 7, type: 'model.recovering', runId: 'run', round: 0 };
  const recoveringStart: AgentEvent = { ...modelStart, seq: 8, time };
  const failure: AgentEvent = { seq: 9, type: 'turn.failed', runId: 'run', recoverable: true, reason: 'disconnected' };
  const resumed: AgentEvent = { seq: 10, type: 'turn.resumed', runId: 'run', failedSeq: 9 };
  const inFlight = [start, modelStart, text, requested, completed, interrupted, recovering, recoveringStart];
  let view = replay(inFlight, initialState(8, true));
  expect(view.modelActivity).toEqual({ recovering: true });
  view = reduce(view, { type: 'events', events: [failure] });
  expect(view.recoverable).toEqual({ seq: 9, runId: 'run', reason: 'disconnected' });
  expect(view.busy).toBe(false);
  const snapshot = [...inFlight, failure, resumed];
  view = replay(snapshot, { ...initialState(10, true), runId: 'run' });
  expect(view.recoverable).toBeNull();
  expect(view.error).toBeNull();
  expect(view.runId).toBe('run');
  expect(view.items).toEqual(expect.arrayContaining([
    expect.objectContaining({ role: 'user', content: 'hello' }),
    expect.objectContaining({ role: 'assistant', content: 'partial' }),
    expect.objectContaining({ kind: 'tool', status: 'completed', result: 'found' }),
  ]));
  view = reduce(view, { type: 'events', events: [
    { ...recovering, seq: 11 }, { ...recoveringStart, seq: 12 },
    { seq: 13, time, type: 'model.progress', runId: 'run', round: 0 },
    { ...text, seq: 14, time, text: 'continued' },
  ] });
  expect(view.modelActivity).toEqual({ recovering: false, at: time });
  expect(view.items.filter(item => item.kind === 'text' && item.role === 'user')).toHaveLength(1);
  expect(view.items.at(-1)).toMatchObject({ role: 'assistant', content: 'continued' });
});
