import { useEffect, useRef, useState } from 'react';
import { api } from '../../api/client';
import type { BackgroundProcess } from '../../api/types';

export function useBackgroundProcesses(sessionId: string | null) {
  const [snapshot, setSnapshot] = useState<{ id: string; items: BackgroundProcess[] }>();
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    if (!sessionId) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let reading = false;
    let queued = false;
    async function read(id: string) {
      if (reading) { queued = true; return; }
      clearTimeout(timer);
      reading = true;
      try {
        const { processes } = await api.processes(id, abort.signal);
        if (!abort.signal.aborted) setSnapshot({ id, items: processes });
      } catch { /* Retry without discarding the most recent snapshot. */ }
      finally {
        reading = false;
        if (!abort.signal.aborted) {
          const delay = queued ? 0 : 2000;
          queued = false;
          timer = setTimeout(() => { void read(id); }, delay);
        }
      }
    }
    refresh.current = () => { void read(sessionId); };
    refresh.current();
    return () => { abort.abort(); clearTimeout(timer); refresh.current = () => {}; };
  }, [sessionId]);
  return {
    items: snapshot?.id === sessionId ? snapshot.items : [],
    stop: async (process: BackgroundProcess) => {
      await api.stopProcess(process.session_id, process.id);
      refresh.current();
    },
  };
}
