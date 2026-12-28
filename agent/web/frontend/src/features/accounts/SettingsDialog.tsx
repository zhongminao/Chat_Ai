import { useId, useRef, useState, type ReactNode } from 'react';
import type { EnterpriseIdentity } from '../../api/types';
import { Icon, type IconName } from '../../ui/Icon';
import { AccountsPanel } from './AccountsPanel';
import { roleLabel, SIGN_IN, SIGN_OUT } from './accountLabels';
import { guestAvatar } from './guestAvatar';
import './accounts.css';

const sections = [
  { id: 'account', label: '账户信息', icon: 'account' },
  { id: 'archive', label: '归档会话', icon: 'archive' },
  { id: 'management', label: '账号管理', icon: 'settings' },
] as const satisfies readonly { id: string; label: string; icon: IconName }[];

type Section = (typeof sections)[number]['id'];

export function SettingsDialog({ account, archiveCount, renderArchive }: {
  account?: EnterpriseIdentity;
  archiveCount: number;
  renderArchive: (close: () => void) => ReactNode;
}) {
  const titleId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const content = useRef<HTMLElement>(null);
  const [section, setSection] = useState<Section | null>(null);
  const close = () => dialog.current?.close();
  const current = sections.find(item => item.id === section);
  const avatar = account?.role === 'guest' ? guestAvatar(account.id) : undefined;
  return <div className="settings-footer">
    <button className="settings-trigger" type="button" aria-haspopup="dialog" onClick={() => {
      dialog.current?.showModal(); setSection('account');
    }}>
      {avatar ? <img className="guest-avatar" src={avatar} alt="" width={24} height={24} /> : <Icon name="settings" />}
      账户信息与设置
    </button>
    <dialog className="account-dialog" ref={dialog} aria-labelledby={titleId} onClose={() => setSection(null)}
      onClick={event => {
        if (event.target !== event.currentTarget) return;
        const { left, right, top, bottom } = event.currentTarget.getBoundingClientRect();
        if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) close();
      }}>
      <header className="account-dialog-header">
        <h2 id={titleId}>账户信息与设置</h2>
        <button className="icon-button" type="button" aria-label="关闭设置" onClick={close}><Icon name="close" /></button>
      </header>
      {current && <div className="settings-layout">
        <nav className="settings-nav" aria-label="设置分类">
          {sections.filter(item => item.id !== 'management' || account?.role === 'admin' || account?.role === 'guest').map(item =>
            <button key={item.id} type="button" aria-current={section === item.id ? 'true' : undefined}
              onClick={() => { if (content.current) content.current.scrollTop = 0; setSection(item.id); }}>
              <Icon name={item.icon} size={16} /><span>{item.label}</span>
              {item.id === 'archive' && <span className="archive-count">{archiveCount}</span>}
            </button>)}
        </nav>
        <section className="settings-content" ref={content} aria-label={current.label}>
          {section === 'account' && (account ? <div className="settings-identity">
            <div className="settings-profile">
              {avatar && <img className="guest-avatar" src={avatar} alt="" width={48} height={48} />}
              <div>
                <strong>{account.name}</strong>
                <div className="account-role">{avatar ? '临时访问' : roleLabel[account.role]}</div>
              </div>
            </div>
            {account.role !== 'guest' && <a className="account-button" href={SIGN_OUT}>退出登录</a>}
          </div> : <p className="account-role">本地模式，无需登录。</p>)}
          {section === 'archive' && renderArchive(close)}
          {section === 'management' && account?.role === 'admin' && <AccountsPanel selfId={account.id} />}
          {section === 'management' && account?.role === 'guest' &&
            <a className="account-button primary" href={SIGN_IN}>以管理员身份登录</a>}
        </section>
      </div>}
    </dialog>
  </div>;
}
