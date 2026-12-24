import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from './client';

afterEach(() => vi.unstubAllGlobals());

const admin = { mode: 'enterprise', id: 'one', name: 'Ada', role: 'admin' };
const member = { id: 'id/with?#', name: 'Lin', role: 'member', active: true };

function mockFetch(body: unknown, status = 200) {
  const fetch = vi.fn(async () => Response.json(body, { status }));
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

describe('enterprise account API', () => {
  it.each([{ mode: 'local' }, admin])('reads %j on the same origin without redirecting or caching', async account => {
    const request = mockFetch(account);
    await expect(api.account()).resolves.toEqual(account);
    expect(request).toHaveBeenCalledWith('/api/account', expect.objectContaining({
      cache: 'no-store', redirect: 'error', signal: expect.any(AbortSignal),
    }));
  });

  it.each([401, 403, 409])('preserves server status %s for UI error handling', async status => {
    mockFetch({ detail: 'not granted' }, status);
    await expect(api.account()).rejects.toMatchObject({ status, message: 'not granted' });
  });

  it('lists accounts and creates only the issuer-scoped invitation fields', async () => {
    const request = mockFetch({ accounts: [member] });
    await expect(api.accounts()).resolves.toEqual({ accounts: [member] });
    expect(request).toHaveBeenCalledWith('/api/accounts', expect.not.objectContaining({ method: expect.anything() }));
    const invite = { subject: 'provider|sub-42', name: 'Lin', role: 'member' as const, issuer: 'not supplied', active: false };
    request.mockImplementationOnce(async () => Response.json(member));
    await expect(api.inviteAccount(invite)).resolves.toEqual(member);
    expect(request).toHaveBeenLastCalledWith('/api/accounts', expect.objectContaining({
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ subject: 'provider|sub-42', name: 'Lin', role: 'member' }),
    }));
  });

  it('encodes the path component and updates only activation', async () => {
    const saved = { ...member, active: false };
    const request = mockFetch(saved);
    await expect(api.setAccountActive(member.id, false)).resolves.toEqual(saved);
    expect(request).toHaveBeenCalledWith('/api/accounts/id%2Fwith%3F%23', expect.objectContaining({
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: '{"active":false}',
    }));
  });
});
