import { useRef, useState } from 'react';
import type { EnterpriseIdentity } from '../../api/types';
import { Icon } from '../../ui/Icon';
import { AccountsPanel } from './AccountsPanel';
import { roleLabel, SIGN_OUT } from './accountLabels';

export function EnterpriseAccount({ account }: { account: EnterpriseIdentity }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  return <section className="account-identity" aria-label="企业账号">
    <strong title={account.name}>{account.name}</strong>
    <span className="account-role">{roleLabel[account.role]}</span>
    <div className="account-actions">
      {account.role === 'admin' && <button className="account-button" type="button" aria-haspopup="dialog" onClick={() => {
        dialog.current?.showModal(); setOpen(true);
      }}>账号管理</button>}
      <a className="account-button" href={SIGN_OUT}>退出登录</a>
    </div>
    {account.role === 'admin' && <dialog className="account-dialog" ref={dialog} aria-labelledby="accounts-title" onClose={() => setOpen(false)}>
      <header className="account-dialog-header">
        <h2 id="accounts-title">账号管理</h2>
        <button className="icon-button" type="button" aria-label="关闭账号管理" onClick={() => dialog.current?.close()}><Icon name="close" /></button>
      </header>
      {open && <AccountsPanel selfId={account.id} />}
    </dialog>}
  </section>;
}
