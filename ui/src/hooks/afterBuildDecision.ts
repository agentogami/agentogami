import { useEffect, useRef } from 'react';
import { buildDecidedEvent } from '../api/blueprintClient';

/** When the client approves a build, the host commits it a moment AFTER the decision is acknowledged, and a long designer turn
 * (the self-test) may run on for minutes before it settles, so a read made at the decision can still see the old state. Reads
 * the page's evidence (the blueprint, the review card) again right away and then at growing gaps for about a minute. It only
 * asks the host again; every state shown still comes from the host's records. */
const gaps = [0, 1000, 2000, 4000, 8000, 15000, 30000];

export function useAfterBuildDecision(refresh: () => void): void {
  const latest = useRef(refresh);
  latest.current = refresh;
  useEffect(() => {
    let timers: number[] = [];
    const start = () => {
      timers.forEach(window.clearTimeout);
      timers = gaps.map(gap => window.setTimeout(() => latest.current(), gap));
    };
    window.addEventListener(buildDecidedEvent, start);
    return () => { window.removeEventListener(buildDecidedEvent, start); timers.forEach(window.clearTimeout); };
  }, []);
}
