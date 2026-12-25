import { SettingsDialog } from '../accounts/SettingsDialog';
import type { EnterpriseIdentity, SessionSummary } from '../../api/types';
import { Icon } from '../../ui/Icon';
import { SessionRow } from './SessionRow';
import { ArchivedSessions } from './ArchivedSessions';

interface Props {
  sessions: SessionSummary[];
  selected: string | null;
  readThrough?: Record<string, number>;
  syncedThrough?: Record<string, number>;
  activeBusy?: boolean;
  loading: boolean;
  deleting: string | null;
  updating: string | null;
  onUpdate: (id: string, changes: { title?: string; pinned?: boolean; archived?: boolean }) => Promise<boolean>;
  open: boolean;
  busy: boolean;
  onSelect: (id: string) => void;
  onCreate?: () => void;
  onDelete: (id: string) => void;
  onClose: () => void;
  account?: EnterpriseIdentity;
  error?: string | null;
}

export function SessionSidebar(props: Props) {
  const roots = props.sessions.filter(session => !session.parent_session_id && !session.empty);
  const active = roots.filter(session => !session.archived).sort((a, b) => b.updatedAt - a.updatedAt);
  const pinned = active.filter(session => session.pinned);
  const history = active.filter(session => !session.pinned);
  const archived = roots.filter(session => session.archived);
  const selectedRoot = props.sessions.find(session => session.id === props.selected)?.parent_session_id ?? props.selected;
  const row = (session: SessionSummary, onSelect = props.onSelect) => <SessionRow key={session.id} session={session}
    running={session.id === props.selected ? props.activeBusy : undefined}
    readThrough={props.readThrough?.[session.id]} syncedThrough={props.syncedThrough ? props.syncedThrough[session.id] ?? 0 : undefined}
    selected={session.id === selectedRoot} busy={props.busy} deleting={props.deleting}
    updating={props.updating} onUpdate={props.onUpdate}
    onSelect={onSelect} onDelete={props.onDelete} />;

  return <>
    {props.open && <button className="sidebar-backdrop" aria-label="关闭会话列表" onClick={props.onClose} />}
    <aside id="session-sidebar" className={`sidebar ${props.open ? 'is-open' : ''}`} aria-label="会话列表">
      <div className="sidebar-heading"><span className="brand">chat_ai</span>
        <button className="icon-button" aria-label="关闭会话列表" title="收起会话列表" onClick={props.onClose}><Icon name="menu" /></button>
      </div>
      {props.onCreate && <button className="new-session" onClick={props.onCreate} disabled={props.loading}>
        <Icon name="plus" />新会话
      </button>}
      <div className="session-list session-groups">
        {props.loading && <p className="muted sidebar-empty">加载中…</p>}
        {pinned.length > 0 && <section className="session-group" aria-label="置顶会话">
          <div className="sidebar-label">置顶会话</div>
          <nav aria-label="置顶会话列表">{pinned.map(session => row(session))}</nav>
        </section>}
        <section className="session-group" aria-label="历史会话">
          <div className="sidebar-label">历史会话</div>
          <nav aria-label="历史会话列表">
            {!props.loading && !history.length && <p className="muted sidebar-empty">暂无历史会话</p>}
            {history.map(session => row(session))}
          </nav>
        </section>
      </div>
      <SettingsDialog account={props.account} archiveCount={archived.length} renderArchive={close =>
        <ArchivedSessions sessions={archived} error={props.error} renderRow={session => row(session, id => {
          close(); props.onSelect(id);
        })} />} />
    </aside>
  </>;
}
