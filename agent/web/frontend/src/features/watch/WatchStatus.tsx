import { useState } from 'react';
import type { BackgroundProcess } from '../../api/types';
import { useWatch } from './useWatch';

const statusLabels: Record<string, string> = {
  running: '运行中', completed: '已完成', failed: '失败', exited: '已退出', cancelled: '已停止', error: '执行异常',
};

export function WatchStatus({ sessionId, onChange, processes = [], onStop, onSelect }: {
  sessionId: string | null; onChange: () => void; processes?: BackgroundProcess[];
  onStop?: (process: BackgroundProcess) => Promise<void>; onSelect?: (id: string) => void;
}) {
  const watch = useWatch(sessionId, onChange);
  const [stopping, setStopping] = useState<string | null>(null);
  const [error, setError] = useState(false);
  const agents = watch.resources.filter(item => item.kind === 'agent');
  if (!sessionId || (!agents.length && !processes.length && !watch.error)) return null;
  const running = [...agents, ...processes].filter(item => item.status === 'running').length;
  const finished = agents.length + processes.length - running;
  async function stop(process: BackgroundProcess) {
    if (!onStop || stopping) return;
    setStopping(process.id); setError(false);
    try { await onStop(process); }
    catch { setError(true); }
    finally { setStopping(null); }
  }
  return <div className="watch-panel" aria-label="后台任务状态">
    <details className="watch-menu">
      <summary>后台任务：<span className="watch-counts">{running} 个运行中 · {finished} 个已结束</span></summary>
      <div className="watch-list">
        {watch.error && <div>后台状态重连中 <button type="button" onClick={watch.retry}>重试</button></div>}
        {error && <div role="alert">停止进程失败，请重试。</div>}
        {agents.length > 0 && <section aria-label="子助手"><strong>子助手</strong>
          <ul>{agents.map(agent => <li key={agent.id}>
            <button type="button" onClick={() => { if (agent.session_id) onSelect?.(agent.session_id); }}>
              {agent.title || '子助手'}</button>
            <span>{statusLabels[agent.status ?? ''] ?? agent.status}</span>
          </li>)}</ul></section>}
        {processes.length > 0 && <section aria-label="后台进程"><strong>后台进程</strong>
          <ul>{processes.map(process => <li key={process.id}>
            <div className="watch-process"><code title={process.title}>{process.title || 'Bash'}</code>
              <small>{process.session_id === sessionId ? '主助手' : (process.owner_title || '子助手')}{process.tty ? ' · PTY' : ''} · {statusLabels[process.status]}
                {process.exit_code !== null && ` · 退出码 ${process.exit_code}`}</small>
            </div>
            {process.status === 'running' && <button type="button" disabled={stopping !== null} onClick={() => { void stop(process); }}>
              {stopping === process.id ? '停止中' : '停止进程'}
            </button>}
          </li>)}</ul></section>}
      </div>
    </details>
  </div>;
}
