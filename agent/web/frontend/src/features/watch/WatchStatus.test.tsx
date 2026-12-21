import type { BackgroundProcess } from '../../api/types';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { WatchStatus } from './WatchStatus';

const state = vi.hoisted(() => ({ resources: [] as Record<string, unknown>[], error: false, retry: vi.fn() }));
const menu = vi.hoisted(() => ({ current: null as { open: boolean } | null }));
const listen = vi.hoisted(() => vi.fn<(effect: () => (() => void) | undefined) => void>());
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useRef: () => menu,
  useEffect: listen,
}));
vi.mock('./useWatch', () => ({ useWatch: () => state }));
const render = (processes: BackgroundProcess[] = []) => renderToStaticMarkup(
  <WatchStatus sessionId="parent" onChange={() => {}} processes={processes} />);

beforeEach(() => { state.resources = []; state.error = false; menu.current = null; listen.mockClear(); });
afterEach(() => vi.unstubAllGlobals());

it('lists only running agents and hides the menu after the last one finishes', () => {
  state.resources = [
    { id: 'agent:1', kind: 'agent', status: 'running', title: '正在检查' },
    { id: 'agent:2', kind: 'agent', status: 'completed', title: '已经完成' },
    { id: 'agent:3', kind: 'agent', status: 'failed', title: '执行失败' },
    { id: 'agent:4', kind: 'agent', status: 'cancelled', title: '已经停止' },
    { id: 'mailbox', kind: 'mailbox', unread_count: 1 },
  ];
  const html = render();
  expect(html).toContain('1 个运行中');
  expect(html).toContain('正在检查');
  for (const title of ['已经完成', '执行失败', '已经停止', '个已结束']) expect(html).not.toContain(title);
  state.resources[0].status = 'completed';
  expect(render()).toBe('');
});

it('keeps connection errors visible without agents', () => {
  state.error = true;
  expect(render()).toContain('后台状态重连中');
});

const exited: BackgroundProcess = {
  id: 'ended', session_id: 'parent', title: 'npm test', status: 'exited', exit_code: 0, pid: 4321,
};

it('shows only active background commands with their PID and owner', () => {
  state.resources = [{ id: 'agent:1', kind: 'agent', status: 'completed', title: '已经完成' }];
  const html = render([
    { id: 'running', session_id: 'child', owner_title: '开发助手', title: 'npm run dev',
      status: 'running', exit_code: null, pid: 1234, tty: true },
    exited,
  ]);
  expect(html).toContain('1 个运行中');
  expect(html).not.toContain('个已结束');
  expect(html).toContain('后台进程');
  expect(html).not.toContain('已经完成');
  expect(html).toContain('npm run dev');
  expect(html).toContain('开发助手 · PID 1234 · PTY');
  expect(html).not.toContain('npm test');
  expect(html).not.toContain('PID 4321');
  expect(html.match(/停止进程/g)).toHaveLength(1);
});

it('hides the panel if all background processes have ended and there are no agents', () => {
  expect(render([exited, { ...exited, id: 'stopped', status: 'cancelled' },
    { ...exited, id: 'error', status: 'error' }])).toBe('');
});


it('closes on an outside pointer press but not on an inside one, and removes its listener', () => {
  const addEventListener = vi.fn<(type: string, handler: (event: Pick<Event, 'composedPath'>) => void, capture: boolean) => void>();
  const removeEventListener = vi.fn();
  vi.stubGlobal('document', { addEventListener, removeEventListener });
  state.error = true;
  render();
  const cleanup = listen.mock.calls[0][0]();
  const [type, handlePointer, capture] = addEventListener.mock.calls[0];
  const details = menu.current = { open: true };
  handlePointer({ composedPath: () => [details as unknown as EventTarget] });
  expect(details.open).toBe(true);
  handlePointer({ composedPath: () => [] });
  expect(details.open).toBe(false);
  expect(type).toBe('pointerdown');
  cleanup?.();
  expect(removeEventListener).toHaveBeenCalledWith(type, handlePointer, capture);
});
