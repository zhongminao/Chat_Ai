import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ComponentProps, ReactElement, ReactNode } from 'react';
import { Composer } from './Composer';
import { GuidanceQueue } from './GuidanceQueue';
import { writeTextDraft } from './textDraft';

const hooks = vi.hoisted(() => ({ values: [] as unknown[], index: 0, effects: [] as (() => void)[] }));
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useEffect: vi.fn((callback: () => void) => { hooks.effects.push(callback); }),
  useLayoutEffect: vi.fn(),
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
}));

function find(node: ReactNode, type: unknown): ReactElement<Record<string, any>> {
  if (node && typeof node === 'object' && 'type' in node) {
    const element = node as ReactElement<Record<string, any>>;
    if (element.type === type) return element;
    for (const child of [element.props.children].flat()) {
      try { return find(child, type); } catch { /* Try the next child. */ }
    }
  }
  throw new Error(`Missing element ${String(type)}`);
}

beforeEach(() => { hooks.values = []; hooks.index = 0; hooks.effects = []; });

describe('guidance uses the server queue', () => {
  it('sends to guidance immediately; queue actions target the original message ID', async () => {
    writeTextDraft('running', '先读这个');
    const props: ComponentProps<typeof Composer> = {
      busy: true, ready: true, connected: true, readOnly: false, pending: null,
      accessMode: 'audit', accessDisabled: false, approvals: null, onAccessChange: vi.fn(),
      model: null, models: [], modelsRefreshing: false, modelsError: null, onRefreshModels: async () => {},
      sessionId: 'running', images: [], onUploaded: vi.fn(), onSend: vi.fn(() => true),
      onGuide: vi.fn(() => true), guidance: [{ messageId: 'first', content: 'older' }],
      onWithdraw: vi.fn(), onExpedite: vi.fn(), onStop: vi.fn(async () => true), onModelChange: async () => true,
    };
    const render = () => { hooks.index = 0; return Composer(props); };
    find(render(), 'form').props.onSubmit({ preventDefault: vi.fn() });
    expect(props.onGuide).toHaveBeenCalledExactlyOnceWith('先读这个', [], []);
    expect(props.onSend).not.toHaveBeenCalled();
    await Promise.resolve();
    expect(find(render(), 'textarea').props.value).toBe('');
    const queue = find(render(), GuidanceQueue).props;
    expect(queue.items).toEqual(props.guidance);
    queue.onExpedite('first'); queue.onWithdraw('first');
    expect(props.onExpedite).toHaveBeenCalledWith('first');
    expect(props.onWithdraw).toHaveBeenCalledWith('first');
  });
});

it('submits directly without waiting for SSE and clears just the captured draft', async () => {
  writeTextDraft('loading', '第一条');
  const props: ComponentProps<typeof Composer> = {
    busy: false, ready: false, connected: false, connectionFailed: true, readOnly: false, pending: null,
    accessMode: 'audit', accessDisabled: false, approvals: null, onAccessChange: vi.fn(),
    model: null, models: [], modelsRefreshing: false, modelsError: null, onRefreshModels: async () => {},
    sessionId: 'loading', images: [], onUploaded: vi.fn(), onSend: vi.fn(() => true),
    onGuide: vi.fn(() => true), guidance: [], onWithdraw: vi.fn(), onExpedite: vi.fn(), onStop: vi.fn(async () => true),
    onModelChange: async () => true,
  };
  const render = () => { hooks.index = 0; return Composer(props); };
  find(render(), 'form').props.onSubmit({ preventDefault: vi.fn() });
  expect(props.onSend).toHaveBeenCalledExactlyOnceWith('第一条', [], []);
  await Promise.resolve();
  expect(find(render(), 'textarea').props.value).toBe('');
  expect(props.onGuide).not.toHaveBeenCalled();
});

it('refuses to edit when the input already has a draft and restores only after withdrawal is confirmed', async () => {
  const sessionId = 'edit-test';
  const item = { messageId: 'edit-me', content: 'formatted message', draft: { content: 'Editable text', files: [] } };
  const withdraw = vi.fn<(id: string, edit?: boolean) => Promise<boolean>>();
  const props: ComponentProps<typeof Composer> = {
    busy: true, ready: true, connected: true, readOnly: false, pending: null,
    accessMode: 'audit', accessDisabled: false, approvals: null, onAccessChange: vi.fn(),
    model: null, models: [], modelsRefreshing: false, modelsError: null, onRefreshModels: async () => {},
    sessionId, images: [], guidance: [item], onUploaded: vi.fn(), onSend: vi.fn(() => true), onGuide: vi.fn(() => true),
    onWithdraw: withdraw, onExpedite: vi.fn(), onStop: async () => true, onModelChange: async () => true,
  };
  writeTextDraft(sessionId, 'keep my draft');
  const render = () => { hooks.index = 0; return Composer(props); };
  find(render(), GuidanceQueue).props.onEdit(item);
  expect(withdraw).not.toHaveBeenCalled();
  expect(find(render(), 'textarea').props.value).toBe('keep my draft');
  find(render(), 'textarea').props.onChange({ target: { value: '' } });
  withdraw.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
  find(render(), GuidanceQueue).props.onEdit(item);
  await Promise.resolve();
  expect(find(render(), 'textarea').props.value).toBe('');
  find(render(), GuidanceQueue).props.onEdit(item);
  expect(find(render(), 'textarea').props.readOnly).toBe(true);
  await Promise.resolve();
  expect(find(render(), 'textarea').props.value).toBe('Editable text');
  expect(withdraw).toHaveBeenLastCalledWith('edit-me', true);
});
