import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AccountGate } from './AccountGate';
import { SettingsDialog } from './SettingsDialog';
import { guestAvatar } from './guestAvatar';
import type { AccountIdentity } from '../../api/types';

vi.mock('./AccountsPanel', () => ({ AccountsPanel: ({ selfId }: { selfId: string }) => <p>管理列表：{selfId}</p> }));

type GateState = AccountIdentity | { mode: 'loading' | 'signed-out' | 'denied' | 'error' };
const state = vi.hoisted(() => ({
  account: { mode: 'loading' } as GateState, section: null as string | null, effects: [] as (() => void | (() => void))[],
}));
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useEffect: (effect: () => void | (() => void)) => { state.effects.push(effect); },
  useState: (initial: unknown) => initial && typeof initial === 'object' && 'mode' in initial
    ? [state.account, (account: GateState) => { state.account = account; }]
    : [initial === null ? state.section : initial, vi.fn()],
}));

function render(account: GateState = state.account) {
  state.account = account;
  return renderToStaticMarkup(<AccountGate>{identity => <>
    <p>会话内容</p>
    <SettingsDialog account={identity.mode === 'enterprise' ? identity : undefined} archiveCount={1}
      renderArchive={() => <p>归档内容</p>} />
  </>}</AccountGate>);
}

async function bootstrap(response: Response) {
  const fetch = vi.fn().mockResolvedValue(response);
  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('window', new EventTarget());
  expect(render({ mode: 'loading' })).not.toContain('会话内容');
  const cleanups = state.effects.map(effect => effect());
  try {
    await vi.waitFor(() => expect(state.account.mode).not.toBe('loading'));
    expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/account', expect.any(Object));
  } finally {
    cleanups.forEach(cleanup => cleanup?.());
  }
}

const enterprise = { mode: 'enterprise' as const, id: 'account-1', name: '<User>' };
const guest: AccountIdentity = { mode: 'enterprise', role: 'guest', id: 'guest-1', name: '游客', tools_enabled: false };

beforeEach(() => { state.section = null; state.effects = []; });
afterEach(() => { vi.unstubAllGlobals(); });

describe('account gate and settings', () => {
  it('renders the shared settings entry and defers settings content until opened', () => {
    state.section = null;
    const html = render({ mode: 'local' });
    expect(html).toContain('账户信息与设置');
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).not.toContain('guest-avatar');
    expect(html).toContain('<dialog');
    expect(html).not.toMatch(/本地模式|设置分类|归档内容|退出登录/);
  });

  it('describes local mode without inventing a profile, administration or logout', () => {
    state.section = 'account';
    const html = render({ mode: 'local' });
    expect(html).toContain('本地模式，无需登录。');
    expect(html).toContain('归档会话');
    expect(html).not.toMatch(/账号管理|退出登录|管理员|归档内容/);
  });

  it('shows identity and a proxy logout link but no admin entry to a member', () => {
    state.section = 'account';
    const html = render({ ...enterprise, role: 'member' });
    expect(html).toContain('&lt;User&gt;');
    expect(html).toContain('成员');
    expect(html).toContain('href="/oauth2/sign_out?rd=%2F"');
    expect(html).not.toContain('账号管理');
    expect(html).not.toContain('guest-avatar');
  });

  it('shows archive contents only when visiting the archive section', () => {
    state.section = 'archive';
    expect(render({ mode: 'local' })).toContain('归档内容');
  });

  it('opens the workspace from a guest response and offers admin sign-in only in account management', async () => {
    await bootstrap(Response.json(guest));
    expect(state.account).toEqual(guest);
    expect(render()).toContain('会话内容');
    state.section = 'account';
    const identity = render();
    expect(identity).toContain('<strong>游客</strong>');
    expect(identity).toContain('临时访问');
    expect(identity).not.toContain('<h3');
    expect(identity).toContain(`class="guest-avatar" src="${guestAvatar(guest.id)}" alt="" width="24" height="24"`);
    expect(identity).toContain(`class="guest-avatar" src="${guestAvatar(guest.id)}" alt="" width="48" height="48"`);
    expect(render({ ...guest, id: 'guest-2' })).not.toContain(`src="${guestAvatar(guest.id)}"`);
    expect(identity).toContain('账号管理');
    expect(identity).not.toMatch(/退出登录|\/oauth2\/(start|sign_out)|管理列表/);
    state.section = 'management';
    const management = render();
    expect(management).toContain('href="/oauth2/start?rd=%2F">以管理员身份登录');
    expect(management).not.toMatch(/退出登录|\/oauth2\/sign_out|管理列表|<form/);
  });

  it('reserves the admin panel for administrators and defers it until selected', () => {
    state.section = 'account';
    const account = { ...enterprise, role: 'admin' as const };
    const html = render(account);
    expect(html).toContain('管理员');
    expect(html).toContain('href="/oauth2/sign_out?rd=%2F"');
    expect(html).toContain('账号管理');
    expect(html).not.toContain('管理列表：account-1');
    state.section = 'management';
    expect(render(account)).toContain('管理列表：account-1');
  });

  it('offers the proxy sign-in link with no workspace or password form on a 401 response', async () => {
    await bootstrap(new Response('', { status: 401 }));
    const html = render();
    expect(html).toContain('href="/oauth2/start?rd=%2F"');
    expect(html).not.toMatch(/会话内容|<form|<input/);
  });

  it('does not return denied users to sign-in automatically', () => {
    const html = render({ mode: 'denied' });
    expect(html).toContain('role="alert"');
    expect(html).toContain('href="/oauth2/sign_out?rd=%2F"');
    expect(html).not.toMatch(/会话内容|\/oauth2\/start/);
  });

  it('handles loading and error without falling back to the workspace', () => {
    expect(render({ mode: 'loading' })).toContain('role="status"');
    expect(render({ mode: 'error' })).toContain('重试');
    expect(render({ mode: 'error' })).not.toContain('会话内容');
  });
});
