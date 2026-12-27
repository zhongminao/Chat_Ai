import { useEffect, useState } from 'react';

const MIN_STATUS_MS = 400;
const SETTLE_STATUS_MS = 120;

/** Smooth running-label changes only. A missing label clears immediately; a new local send can start fresh. */
export function useRunStatus(label: string | null, immediate = false) {
  const [displayed, setDisplayed] = useState<{ label: string | null; since: number }>({ label: null, since: 0 });
  useEffect(() => {
    if (label === displayed.label) return;
    const update = () => setDisplayed({ label, since: Date.now() });
    if (immediate || !label || !displayed.label) { update(); return; }
    // Ignore brief intermediate states even after the visible label has had its full dwell time.
    const remaining = MIN_STATUS_MS - (Date.now() - displayed.since);
    const timer = setTimeout(update, Math.max(SETTLE_STATUS_MS, remaining));
    return () => clearTimeout(timer);
  }, [label, immediate, displayed]);
  return immediate ? label : label && (displayed.label ?? label);
}
