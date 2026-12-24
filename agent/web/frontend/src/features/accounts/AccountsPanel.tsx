import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError } from '../../api/client';
import type { Account, AccountRole } from '../../api/types';
import { roleLabel, SIGN_IN } from './accountLabels';

type Failure = 'load' | 'invite' | 'update' | 'invalid' | 'duplicate' | 'restricted' | 'signed-out' | 'forbidden';
const failureMessage: Record<Failure, string> = {
  load: '无法加载账号列表，请重试。',
  invite: '无法确认是否已添加账号。请刷新列表后再试。',
  update: '无法确认是否已更新账号。请刷新列表后再试。',
  invalid: '账号资料无效。请检查 OIDC subject 和显示名称。',
  duplicate: '无法添加账号：此 OIDC subject 可能已在名单中。',
  restricted: '无法更改该账号状态：账号状态可能已变化，或此操作受管理员保护规则限制。',
  'signed-out': '登录状态已失效，请重新登录。',
  forbidden: '当前账号没有管理账号的权限。',
};

function accountFailure(error: unknown, action: 'load' | 'invite' | 'update'): Failure {
  if (!(error instanceof ApiError)) return action;
  if (error.status === 401) return 'signed-out';
  if (error.status === 403) return 'forbidden';
  if (action === 'invite' && (error.status === 400 || error.status === 422)) return 'invalid';
  if (error.status === 409 && action !== 'load') return action === 'invite' ? 'duplicate' : 'restricted';
  return action;
}

export function AccountsPanel({ selfId }: { selfId: string }) {
  const [accounts, setAccounts] = useState<Account[] | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState<string | boolean>(false);
  const locked = useRef(false);
  const [subject, setSubject] = useState('');
  const [name, setName] = useState('');
  const [role, setRole] = useState<AccountRole>('member');

  useEffect(() => {
    const abort = new AbortController();
    api.accounts(abort.signal).then(({ accounts }) => {
      if (!Array.isArray(accounts)) throw new Error('Invalid account list');
      if (!abort.signal.aborted) setAccounts(accounts);
    }).catch(error => {
      if (!abort.signal.aborted) setFailure(accountFailure(error, 'load'));
    });
    return () => abort.abort();
  }, [attempt]);

  async function mutate(action: 'invite' | 'update', key: string | true, request: () => Promise<Account>) {
    if (locked.current) return false;
    locked.current = true; setBusy(key); setFailure(null); setNotice('');
    try {
      const saved = await request();
      setAccounts(current => {
        const rows = current ?? [];
        return rows.some(row => row.id === saved.id) ? rows.map(row => row.id === saved.id ? saved : row) : [...rows, saved];
      });
      setNotice(action === 'invite' ? `已添加 ${saved.name}。` : `已${saved.active ? '启用' : '停用'} ${saved.name}。`);
      return true;
    } catch (error) {
      setFailure(accountFailure(error, action));
      return false;
    } finally { locked.current = false; setBusy(false); }
  }

  async function invite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!subject.trim() || !name.trim()) return;
    if (await mutate('invite', true, () => api.inviteAccount({ subject, name: name.trim(), role }))) {
      setSubject(''); setName(''); setRole('member');
    }
  }

  const denied = failure === 'signed-out' || failure === 'forbidden';
  const uncertain = failure === 'invite' || failure === 'update';
  const reload = () => {
    setAccounts(null); setFailure(null); setNotice(''); setAttempt(value => value + 1);
  };
  return <>
    {failure && <p className="account-error" role="alert">{failureMessage[failure]} {failure === 'signed-out' && <a href={SIGN_IN}>登录</a>}</p>}
    <p className="account-notice" role="status">{notice || (!accounts && !failure ? '正在加载账号列表…' : '')}</p>
    {(failure === 'load' || uncertain) && <button className="account-button" type="button" onClick={reload}>刷新账号列表</button>}
    {accounts && !denied && <>
      <form className="account-form" onSubmit={invite}>
        <fieldset disabled={Boolean(busy) || uncertain}>
          <legend>添加到登录名单</legend>
          <label>OIDC subject（sub）
            <input required maxLength={255} value={subject} aria-describedby="account-subject-help" onChange={event => setSubject(event.target.value)} autoComplete="off" spellCheck={false} />
          </label>
          <p id="account-subject-help">填写组织身份提供方分配的 subject，而非电子邮件。此操作只授予登录资格，不发送邀请邮件。</p>
          <label>显示名称<input required maxLength={80} value={name} onChange={event => setName(event.target.value)} /></label>
          <label>角色<select value={role} onChange={event => setRole(event.target.value === 'admin' ? 'admin' : 'member')}>
            <option value="member">成员</option><option value="admin">管理员</option>
          </select></label>
          <button className="account-button primary" type="submit" disabled={!subject.trim() || !name.trim()}>
            {busy === true ? '正在添加…' : '添加账号'}
          </button>
        </fieldset>
      </form>
      <h3>账号列表</h3>
      {!accounts.length && <p>暂无账号。</p>}
      <ul className="account-list">{accounts.map(account => <li key={account.id}>
        <div><strong>{account.name}</strong>{account.id === selfId && '（当前账号）'}
          <div className="account-role">{roleLabel[account.role]} · {account.active ? '已启用' : '已停用'}</div>
        </div>
        {account.id !== selfId && <button className="account-button" type="button" disabled={Boolean(busy) || uncertain}
          aria-label={`${account.active ? '停用' : '启用'} ${account.name}`} onClick={() => {
            void mutate('update', account.id, () => api.setAccountActive(account.id, !account.active));
          }}>{busy === account.id ? '正在更新…' : account.active ? '停用' : '启用'}</button>}
      </li>)}</ul>
    </>}
  </>;
}
