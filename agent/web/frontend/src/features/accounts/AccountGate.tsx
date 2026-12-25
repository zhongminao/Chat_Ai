import { useEffect, useState, type ReactNode } from 'react';
import { api, ApiError } from '../../api/client';
import type { AccountIdentity } from '../../api/types';
import { SIGN_IN, SIGN_OUT } from './accountLabels';
import './accounts.css';

type AccountState = AccountIdentity | { mode: 'loading' | 'signed-out' | 'denied' | 'error' };

export function AccountGate({ children }: { children: (account: AccountIdentity) => ReactNode }) {
  const [account, setAccount] = useState<AccountState>({ mode: 'loading' });
  const [attempt, setAttempt] = useState(0);
  const recheck = () => { setAccount({ mode: 'loading' }); setAttempt(value => value + 1); };
  useEffect(() => {
    // Back/forward cache can otherwise revive a workspace after proxy logout.
    const restore = (event: PageTransitionEvent) => { if (event.persisted) recheck(); };
    window.addEventListener('pageshow', restore);
    return () => window.removeEventListener('pageshow', restore);
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    api.account(abort.signal).then(value => {
      if (abort.signal.aborted) return;
      if (value?.mode === 'local' || (value?.mode === 'enterprise' && typeof value.id === 'string' &&
        typeof value.name === 'string' && (value.role === 'admin' || value.role === 'member' || value.role === 'guest'))) {
        setAccount(value);
      } else setAccount({ mode: 'error' });
    }).catch(error => {
      if (abort.signal.aborted) return;
      const status = error instanceof ApiError ? error.status : 0;
      setAccount({ mode: status === 401 ? 'signed-out' : status === 403 ? 'denied' : 'error' });
    });
    return () => abort.abort();
  }, [attempt]);

  if (account.mode === 'local' || account.mode === 'enterprise') return children(account);
  return <main className="account-gate">
    <section className="account-gate-card" aria-labelledby="account-gate-title">
      <h1 id="account-gate-title">chat_ai</h1>
      {account.mode === 'loading' && <p role="status">正在检查登录状态…</p>}
      {account.mode === 'signed-out' && <>
        <p>请登录企业工作区。</p>
        <a className="account-button primary" href={SIGN_IN}>登录</a>
      </>}
      {account.mode === 'denied' && <>
        <p role="alert">当前账号没有访问权限。请联系管理员，或退出后使用其他账号登录。</p>
        <a className="account-button" href={SIGN_OUT}>退出登录</a>
      </>}
      {account.mode === 'error' && <>
        <p role="alert">无法检查登录状态，请重试。</p>
        <button className="account-button" type="button" onClick={recheck}>重试</button>
      </>}
    </section>
  </main>;
}
