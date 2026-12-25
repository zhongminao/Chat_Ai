import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { api } from '../../api/client';
import type { SessionSummary } from '../../api/types';
import { Icon } from '../../ui/Icon';
import { archiveSorts, groupArchivedSessions, type ArchiveSort } from './archiveGroups';

export function ArchivedSessions({ sessions, error, renderRow }: {
  sessions: SessionSummary[]; error?: string | null; renderRow: (session: SessionSummary) => ReactNode;
}) {
  const id = useId();
  const [months, setMonths] = useState<Record<string, boolean>>({});
  const [sort, setSort] = useState<ArchiveSort>('archive-desc');
  const [query, setQuery] = useState('');
  const [matches, setMatches] = useState<Set<string> | null>(null);
  const [searchError, setSearchError] = useState(false);
  const [searching, setSearching] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const visible = matches ? sessions.filter(session => matches.has(session.id)) : sessions;

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const term = query.trim();
    if (!term) return;
    pending.current?.abort();
    const request = new AbortController();
    pending.current = request;
    setSearching(true); setSearchError(false); setMatches(null);
    try {
      const result = await api.searchArchives(term, request.signal);
      if (!request.signal.aborted) { setMatches(new Set(result.ids)); setMonths({}); }
    } catch {
      if (!request.signal.aborted) setSearchError(true);
    } finally {
      if (pending.current === request) { pending.current = null; setSearching(false); }
    }
  }

  function editQuery(value: string) {
    pending.current?.abort(); pending.current = null;
    setQuery(value); setMatches(null); setSearchError(false); setSearching(false);
  }

  return <>
    <div className="archive-controls">
      <form role="search" onSubmit={search}>
        <input type="search" aria-label="搜索归档对话" placeholder="搜索标题或对话内容" maxLength={200}
          value={query} onChange={event => editQuery(event.target.value)} />
        <button className="account-button" disabled={!query.trim() || searching}>搜索</button>
        {query && <button type="button" className="account-button" onClick={() => editQuery('')}>清除</button>}
      </form>
      <select aria-label="归档会话排序" value={sort} onChange={event => {
        setSort(event.target.value as ArchiveSort); setMonths({});
      }}>{Object.entries(archiveSorts).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
    </div>
    {error && <p className="account-error" role="alert">{error}</p>}
    {searchError && <p className="account-error" role="alert">搜索失败，请重试。</p>}
    {searching && <p className="muted sidebar-empty" role="status">正在搜索…</p>}
    {matches && <p className="muted sidebar-empty" role="status">{visible.length ? `找到 ${visible.length} 个会话` : '没有匹配的归档会话'}</p>}
    {!matches && !sessions.length && <p className="muted sidebar-empty">暂无归档会话</p>}
    <nav aria-label="归档会话列表" aria-busy={searching}>
      {!searching && !searchError && groupArchivedSessions(visible, sort).map((group, index) => {
        if (!group.date) return group.sessions.map(renderRow);
        const expanded = months[group.date] ?? (matches !== null || index === 0);
        const listId = `${id}-${group.date}`;
        return <section key={group.date} aria-label={group.date}>
          <button type="button" className="archive-date-toggle" aria-expanded={expanded} aria-controls={listId}
            onClick={() => setMonths(value => ({ ...value, [group.date]: !expanded }))}>
            <Icon name="down" size={12} /><span>{group.date}</span><span className="archive-count">{group.sessions.length}</span>
          </button>
          <div id={listId} hidden={!expanded}>{expanded && group.sessions.map(renderRow)}</div>
        </section>;
      })}
    </nav>
  </>;
}
