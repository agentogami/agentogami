import type { AgentNext } from '../api/generated';

export const TERMINAL = new Set(['completed', 'failed', 'cancelled', 'limit_reached']);
const GOING = new Set(['starting', 'waiting', 'stopping']);

/** A self-test is about to start by itself or runs, whether or not the build was ever put live. */
const testAhead = (next: AgentNext | undefined) => Boolean(next?.built && (next.built.self_test || next.built.test?.state === 'running' || next.built.test?.due));

/** How often the one read is asked again. It is the page's only poll of where the agent stands, so every state that can move by itself has a
 * pace here: every 3 s while the designer works, a self-test runs or is due, or the server starts or stops the agent; every 15 s while a
 * built version waits for its Go live click; otherwise not (a change the person makes elsewhere on the page asks again). */
export function nextInterval(next: AgentNext | undefined): number | false {
  if (!next) return false;
  const built = next.built;
  if ((next.run && !TERMINAL.has(next.run.status)) || (next.live && GOING.has(next.live.status)) || testAhead(next)) return 3000;
  if (!built || built.clicked) return false;
  if ((built.test?.state ?? 'none') === 'none') return 3000;
  return built.can_go_live ? false : 15000;
}

// NET-NEW (presentation only): how long the page goes on asking after a self-test was last seen due or running. The platform's next step comes by
// itself some seconds later and nothing in between says so: the test that was due starts, or the Brain's turn on the result does.
const AFTER_TEST_MS = 30_000;
// NET-NEW (presentation only): a page the person comes back to reads once if its last answer is older than this: an agent at rest has no pace,
// so what was changed on another device shows then, and going back and forth between two tabs asks nothing.
export const RETURN_MS = 15_000;
const lastTest = new WeakMap<object, number>();

/** `nextInterval` for one page's read (`read`: its cache entry, told every answer), and the moment after a self-test. */
export function paceOf(read: object, next: AgentNext | undefined, now = Date.now()): number | false {
  if (testAhead(next)) lastTest.set(read, now);
  return nextInterval(next) || (now - (lastTest.get(read) ?? -Infinity) < AFTER_TEST_MS ? 3000 : false);
}
