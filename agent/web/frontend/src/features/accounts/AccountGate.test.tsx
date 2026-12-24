import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { AccountGate } from './AccountGate';
import { EnterpriseAccount } from './EnterpriseAccount';
import type { AccountIdentity } from '../../api/types';

const state = vi.hoisted(() => ({ account: null as unknown }));
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useState: (initial: unknown) => [
    initial && typeof initial === 'object' && 'mode' in initial ? state.account : initial, vi.fn(),
  ],
}));

function render(account: AccountIdentity | { mode: 'loading' | 'signed-out' | 'denied' | 'error' }) {
  state.account = account;
  return renderToStaticMarkup(<AccountGate>{identity => <>
    <p>会话内容</p>
    {identity.mode === 'enterprise' && <EnterpriseAccount account={identity} />}
  </>}</AccountGate>);
}

const enterprise = { mode: 'enterprise' as const, id: 'account-1', name: '<User>' };

describe('enterprise account affordances', () => {
  it('leaves local mode free of account UI', () => {
    expect(render({ mode: 'local' })).toBe('<p>会话内容</p>');
  });

  it('shows identity and a proxy logout link but no admin entry to a member', () => {
    const html = render({ ...enterprise, role: 'member' });
    expect(html).toContain('&lt;User&gt;');
    expect(html).toContain('成员');
    expect(html).toContain('href="/oauth2/sign_out?rd=%2F"');
    expect(html).not.toContain('账号管理');
  });

  it('shows the admin dialog entry but does not render its invite form until opened', () => {
    const html = render({ ...enterprise, role: 'admin' });
    expect(html).toContain('管理员');
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain('<dialog');
    expect(html).not.toContain('OIDC subject');
  });

  it('offers the proxy sign-in link with no workspace or password form', () => {
    const html = render({ mode: 'signed-out' });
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
