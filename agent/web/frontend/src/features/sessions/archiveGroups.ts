import type { SessionSummary } from '../../api/types';

export const archiveSorts = {
  'archive-desc': '归档时间 · 最新优先',
  'archive-asc': '归档时间 · 最早优先',
  updated: '最近活动',
  created: '最近创建',
} as const;
export type ArchiveSort = keyof typeof archiveSorts;

const archiveMonth = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit',
});

function sortTime(session: SessionSummary, sort: ArchiveSort): number | null {
  if (sort === 'updated') return session.updatedAt;
  if (sort === 'created') {
    const time = Date.parse(session.createdAt ?? '');
    return Number.isFinite(time) ? time : null;
  }
  return session.archivedAt ?? null;
}

export function groupArchivedSessions(sessions: SessionSummary[], sort: ArchiveSort = 'archive-desc') {
  const sorted = [...sessions].sort((a, b) => {
    const left = sortTime(a, sort), right = sortTime(b, sort);
    if (left === null) return right === null ? 0 : 1;
    if (right === null) return -1;
    return sort === 'archive-asc' ? left - right : right - left;
  });
  if (sort === 'updated' || sort === 'created') return sorted.length ? [{ date: '', sessions: sorted }] : [];
  const groups = new Map<string, SessionSummary[]>();
  for (const session of sorted) {
    const date = session.archivedAt == null ? '归档时间未知' : archiveMonth.format(new Date(session.archivedAt * 1000));
    const group = groups.get(date);
    if (group) group.push(session);
    else groups.set(date, [session]);
  }
  return Array.from(groups, ([date, items]) => ({ date, sessions: items }));
}
