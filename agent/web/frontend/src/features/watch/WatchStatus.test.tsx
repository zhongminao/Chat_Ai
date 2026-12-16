import type { BackgroundProcess } from '../../api/types';
import { renderToStaticMarkup } from 'react-dom/server';
import { beforeEach, expect, it, vi } from 'vitest';
import { WatchStatus } from './WatchStatus';

const state = vi.hoisted(() => ({ resources: [] as Record<string, unknown>[], error: false, retry: vi.fn() }));
vi.mock('./useWatch', () => ({ useWatch: () => state }));
const render = (processes: BackgroundProcess[] = []) => renderToStaticMarkup(
  <WatchStatus sessionId="parent" onChange={() => {}} processes={processes} />);

beforeEach(() => { state.resources = []; state.error = false; });

it('counts only agents when mailbox resources are present', () => {
  state.resources = [
    { id: 'agent:1', kind: 'agent', status: 'completed' },
    { id: 'agent:2', kind: 'agent', status: 'failed' },
    { id: 'mailbox', kind: 'mailbox', unread_count: 1 },
  ];
  expect(render()).toContain('0 个运行中 · 2 个已结束');
  state.resources[0].status = 'running';
  expect(render()).toContain('1 个运行中 · 1 个已结束');
});

it('hides task counts when only the mailbox exists', () => {
  state.resources = [{ id: 'mailbox', kind: 'mailbox' }];
  expect(render()).toBe('');
});

it('keeps connection errors visible without agents', () => {
  state.error = true;
  expect(render()).toContain('后台状态重连中');
});


it('shows background commands even without any child agent', () => {
  const html = render([
    { id: 'running', session_id: 'parent', title: 'npm run dev', status: 'running', exit_code: null },
    { id: 'ended', session_id: 'child', owner_title: '检查构建', title: 'npm test', status: 'exited', exit_code: 0 },
  ]);
  expect(html).toContain('1 个运行中 · 1 个已结束');
  expect(html).toContain('后台进程');
  expect(html).toContain('npm run dev');
  expect(html).toContain('检查构建');
  expect(html).toContain('退出码 0');
  expect(html.match(/停止进程/g)).toHaveLength(1);
});
