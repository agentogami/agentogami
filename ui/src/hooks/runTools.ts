import { useSyncExternalStore } from 'react';
import type { LiveTool } from './useKernelRun';

/** One subscription per run. The designer turn owns the run's single event stream (`useKernelRun`) and publishes
 * its live tool frames here; the blueprint tiles only read them. Nothing here opens a connection or has authority. */
const published = new Map<string, readonly LiveTool[]>();
const listeners = new Set<() => void>();
const none: readonly LiveTool[] = [];

export function publishRunTools(runId: string, tools: readonly LiveTool[] | null) {
  if (tools === null || tools.length === 0) { if (!published.delete(runId)) return; }
  else published.set(runId, tools);
  listeners.forEach(listener => listener());
}

export function useRunTools(runId: string): readonly LiveTool[] {
  return useSyncExternalStore(listener => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    () => published.get(runId) ?? none, () => none);
}
