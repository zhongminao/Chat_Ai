import { describe, expect, it } from 'vitest';
import type { SessionSummary } from '../../api/types';
import { groupArchivedSessions } from './archiveGroups';

const session = (id: string, archivedAt?: number | null): SessionSummary => ({
  id, title: id, createdAt: null, updatedAt: 0, archived: true, archivedAt,
});
const time = (value: string) => Date.parse(value) / 1000;

describe('archive month groups', () => {
  it('uses Shanghai month boundaries and orders months and rows by archive time, not activity', () => {
    const sessions = [
      { ...session('before', time('2026-10-31T15:59:59Z')), updatedAt: 9999999999 },
      session('midnight', time('2026-10-31T16:00:00Z')),
      session('later', time('2026-11-18T17:00:00Z')),
      session('unknown'), session('null', null),
    ];
    const groups = groupArchivedSessions(sessions);
    expect(groups.map(group => [group.date, group.sessions.map(item => item.id)])).toEqual([
      ['2026-11', ['later', 'midnight']], ['2026-10', ['before']],
      ['归档时间未知', ['unknown', 'null']],
    ]);
    expect(sessions.map(item => item.id)).toEqual(['before', 'midnight', 'later', 'unknown', 'null']);
  });
  it('returns only populated dates and keeps the Unix epoch as a known time', () => {
    expect(groupArchivedSessions([])).toEqual([]);
    expect(groupArchivedSessions([session('epoch', 0)])[0].date).toBe('1970-01');
  });
  it('can reverse archive order without promoting unknown dates', () => {
    const groups = groupArchivedSessions([session('unknown'), session('new', time('2026-04-10')),
      session('old', time('2026-03-01')), session('middle', time('2026-03-05'))], 'archive-asc');
    expect(groups.map(group => group.sessions.map(item => item.id))).toEqual([['old', 'middle'], ['new'], ['unknown']]);
  });
  it('sorts globally by creation or activity, rather than by archive month', () => {
    const sessions = [
      { ...session('a', time('2026-05-01')), updatedAt: 1, createdAt: '2026-03-01T00:00:00Z' },
      { ...session('b', time('2026-04-01')), updatedAt: 2, createdAt: '2026-02-01T00:00:00Z' },
      session('unknown'),
    ];
    expect(groupArchivedSessions(sessions, 'created')).toEqual([{ date: '', sessions }]);
    expect(groupArchivedSessions(sessions, 'updated')).toEqual([{ date: '', sessions: [sessions[1], sessions[0], sessions[2]] }]);
  });

});
