import { useEffect, useState } from 'react';
import type { ModelActivity } from '../../state/conversation';

const SILENCE_MS = 30_000;

export function useModelStatus(activity: ModelActivity | null): string | null {
  const at = activity && !activity.recovering ? activity.at : undefined;
  // Event time is in Unix nanoseconds and may come from history on reconnect.
  const wait = at === undefined ? undefined : Math.min(SILENCE_MS, at / 1e6 + SILENCE_MS - Date.now());
  const [, tick] = useState(0);
  useEffect(() => {
    if (wait === undefined || wait <= 0) return;
    const timer = setTimeout(() => tick(value => value + 1), Math.ceil(wait));
    return () => clearTimeout(timer);
  }, [at, wait]);
  if (!activity) return null;
  if (activity.recovering) return '连接中断，正在尝试恢复…';
  return wait !== undefined && wait <= 0 ? '等待模型响应…' : '正在思考…';
}
