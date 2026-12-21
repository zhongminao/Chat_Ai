import { useEffect, useRef, useState } from 'react';
import type { BackgroundProcess } from '../../api/types';
import { useWatch } from './useWatch';

export function WatchStatus({ sessionId, onChange, processes = [], onStop, onSelect }: {
  sessionId: string | null; onChange: () => void; processes?: BackgroundProcess[];
  onStop?: (process: BackgroundProcess) => Promise<void>; onSelect?: (id: string) => void;
}) {
  const watch = useWatch(sessionId, onChange);
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const closeOutside = (event: PointerEvent) => {
      const details = menu.current;
      if (details?.open && !event.composedPath().includes(details)) details.open = false;
    };
    document.addEventListener('pointerdown', closeOutside, true);
    return () => document.removeEventListener('pointerdown', closeOutside, true);
  }, []);
  const [stopping, setStopping] = useState<string | null>(null);
  const [error, setError] = useState(false);
  const activeAgents = watch.resources.filter(item => item.kind === 'agent' && item.status === 'running');
  const activeProcesses = processes.filter(process => process.status === 'running');
  const running = activeAgents.length + activeProcesses.length;
  if (!sessionId || (!running && !watch.error)) return null;
  async function stop(process: BackgroundProcess) {
    if (!onStop || stopping) return;
    setStopping(process.id); setError(false);
    try { await onStop(process); }
    catch { setError(true); }
    finally { setStopping(null); }
  }
  return <div className="watch-panel" aria-label="后台任务状态">
    <details ref={menu} className="watch-menu">
      <summary>后台任务：<span className="watch-counts">{running} 个运行中</span></summary>
      <div className="watch-list">
        {watch.error && <div>后台状态重连中 <button type="button" onClick={watch.retry}>重试</button></div>}
        {error && <div role="alert">停止进程失败，请重试。</div>}
        {activeAgents.length > 0 && <section aria-label="子助手"><strong>子助手</strong>
          <ul>{activeAgents.map(agent => <li key={agent.id}>
            <button type="button" onClick={() => { if (agent.session_id) onSelect?.(agent.session_id); }}>
              {agent.title || '子助手'}</button>
            <span>运行中</span>
          </li>)}</ul></section>}
        {activeProcesses.length > 0 && <section aria-label="后台进程"><strong>后台进程</strong>
          <ul>{activeProcesses.map(process => <li key={process.id}>
            <div className="watch-process"><code title={process.title}>{process.title || 'Bash'}</code>
              <small>
                {process.session_id === sessionId ? '主助手' : (process.owner_title || '子助手')}
                {process.pid !== undefined && ` · PID ${process.pid}`}
                {process.tty && ' · PTY'}
              </small>
            </div>
            <button type="button" disabled={stopping !== null} onClick={() => { void stop(process); }}>
              {stopping === process.id ? '停止中' : '停止进程'}
            </button>
          </li>)}</ul></section>}
      </div>
    </details>
  </div>;
}
