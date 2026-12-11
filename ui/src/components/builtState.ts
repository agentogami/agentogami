import { testOf, type ReviewCard } from '../api/designerFlowClient';
import type { MessageKey } from '../i18n';

/** Go live after build (owner, 2026-11-27): a built agent can be used and put live by the client at once; the final test runs beside it
 * and is information only. What the panel and the header say of a built agent, from the review card alone:
 * `improving` while the designer prepares a new version (the design or the build is out of date), else the test's own state, with
 * `none` (no test of this build yet) read as being tested only while the designer is working or not known, else as `untested`. */
export type BuiltState = 'testing' | 'issues' | 'passed' | 'improving' | 'not_run' | 'untested';

export function builtState(card: ReviewCard, designerWorking: boolean | null = null): BuiltState {
  // the designer works on the built version by itself now (the host's run rows, `improving`)
  if (card.improving) return 'improving';
  if (card.phases.some(item => (item.phase === 'design' || item.phase === 'build') && item.status === 'out_of_date')) return 'improving';
  const { state } = testOf(card);
  // No test set yet: the designer is writing the tests while it works (or its state is not known: an older host, a read not answered yet),
  // so that is being tested. Once it waits for the person or has finished with none, nothing is being tested: said as it is.
  if (state === 'none') return designerWorking === false ? 'untested' : 'testing';
  return state === 'running' ? 'testing' : state;
}

/** The one badge family wherever the agent's status is shown: "Built", "Built · being tested", "Built · improving" (and "Live"). The
 * brain at work (testing, improving) is iris; a finished test, whatever it found, is a neutral fact, never an alarm. */
export function builtBadge(state: BuiltState, numbered: boolean): { key: MessageKey; tone: 'ai' | 'neutral' } {
  if (state === 'testing') return { key: numbered ? 'agent.status.builtTestingN' : 'agent.status.builtTesting', tone: 'ai' };
  if (state === 'improving') return { key: numbered ? 'agent.status.builtImprovingN' : 'agent.status.builtImproving', tone: 'ai' };
  return { key: numbered ? 'agent.status.builtN' : 'agent.status.built', tone: 'neutral' };
}
