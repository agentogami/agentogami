import { useState } from 'react';
import { BrandMark } from '@agentogami/brand';
import { ArrowUp, BookOpen, Plus, Sparkles, Wrench } from 'lucide-react';
import { Badge, Button, Card, ConfirmDialog, EmptyState, ErrorState, Field, IconTile, Loader, SegmentedControl, Tabs, Toast } from '../components/ui/primitives';
import { ThemeToggle } from '../components/ui/ThemeToggle';
import { Mark, RunActivity } from '../components/RunActivity';
import { KINDS, type Kind } from '../components/toolKinds';
import { AgentAvatar, type AgentState } from '@agentogami/brand';
import type { LiveTool } from '../hooks/useKernelRun';
import '../components/Blueprint.css';
import '../components/KernelApprovalCard.css';
import './Studio.css';
import './DevUi.css';

// Design kit v2 (Lagoon), README Phase 2: a hidden page (/dev/ui, linked from nowhere) that shows every primitive in its states, for
// review in light and dark (the top bar's switch, or the screenshot tour e2e/design-shots.spec.ts). It reads no data and calls no API.
const colours = ['background', 'bg-sunken', 'surface-1', 'surface-2', 'surface-3', 'primary', 'primary-soft', 'ai', 'ai-solid', 'ai-soft',
  'success', 'success-soft', 'warning', 'warning-soft', 'destructive', 'destructive-soft', 'border-strong', 'input'] as const;

const tool = (id: string, name: string, state: LiveTool['state'], duration?: number): LiveTool =>
  ({ tool_call_id: id, tool: name, preview: '', state, duration, started: 0 });
const brainSteps = [tool('a', 'learn_business_from_website', 'done', 4), tool('b', 'read_attachment', 'done', 2), tool('c', 'web_search', 'done', 3),
  tool('d', 'write_file', 'running')];
// brand.md §15.3 and §15.5: one example tool per kind, and the brain's four avatar states.
const kindExample: Record<Kind, string> = { search: 'web_search', web: 'browser_navigate', read: 'read_file', write: 'write_file', code: 'run_code', data: 'sql_explore',
  knowledge: 'memory', test: 'run_agent_test', design: 'propose_spec', task: 'create_task', delegate: 'delegate_task', ship: 'open_pr', other: 'mcp__crm__lookup' };
const markStates = ['running', 'done', 'failed', 'refused'] as const;
const avatarStates: AgentState[] = ['idle', 'thinking', 'speaking', 'done'];
const stages = [['Describe', 'Your business and the job', 'verified'], ['Design', 'Purpose, knowledge and actions', 'verified'],
  ['Build', 'Building version 1', 'drafted'], ['Test', 'Not started', 'not_started'], ['Live', 'Not started', 'not_started']] as const;

export function DevUi() {
  const [mode, setMode] = useState<'chat' | 'work'>('chat');
  const [tab, setTab] = useState('overview');
  const [dialog, setDialog] = useState(false);
  const [toast, setToast] = useState(true);
  return <div className="dev-ui">
    <header className="dev-ui-head"><div><h1>Design kit</h1><p>Every Studio primitive in its states. Use the switch to see the other mode.</p></div><ThemeToggle /></header>

    <section aria-labelledby="dev-colours"><h2 id="dev-colours">Colour roles</h2>
      <p>Teal is for actions, mint for live and healthy, iris for the Brain, amber and red for attention.</p>
      <ul className="dev-swatches">{colours.map(name => <li key={name}><span className={`dev-swatch dev-swatch--${name}`} /><code>{name}</code></li>)}</ul>
      <div className="dev-row"><span className="dev-aura" aria-hidden="true" /><span className="dev-signal" aria-hidden="true" /><span className="ui-secondary">The aura (the Brain at work) and the signal (the logo)</span></div>
    </section>

    <section aria-labelledby="dev-brain"><h2 id="dev-brain">The Brain at work</h2>
      <p>The message box carries the moving aura light (one per screen). Below it, the live work of the Brain, the pipeline, a self-test
        and an approval bar.</p>
      <div className="dev-grid dev-grid--wide">
        <div className="dev-stack">
          <div className="beam studio-beam"><div className="beam-inner studio-beam-inner">
            <textarea aria-label="Tell the Brain what to change" className="studio-composer-input dev-chat-input" placeholder="Tell the Brain what to change" />
            <Button variant="ai"><ArrowUp />Send</Button></div></div>
          <div className="beam studio-beam" data-state="thinking"><div className="beam-inner studio-beam-inner">
            <textarea aria-label="While the Brain works" className="studio-composer-input dev-chat-input" placeholder="While the Brain works, the light runs fast" />
            <Button variant="ai" disabled><ArrowUp />Send</Button></div></div>
          <div className="ui-card"><p className="studio-who">Brain</p>
            <RunActivity brain tools={brainSteps} status="running" connected checking={false} clock={{ from: Date.now() - 42000, held: null }} /></div>
        </div>
        <div className="dev-stack">
          <ol aria-label="Pipeline" className="blueprint-stages">{stages.map(([name, summary, state], index) => <li key={name} data-state={state}
            data-current={index === 2 || undefined}><span className="blueprint-stage-name">{name}</span><span>{summary}</span></li>)}</ol>
          <div className="run-activity selftest-progress" data-mode="working">
            <p className="run-activity-now"><span className="run-now-mark" aria-hidden="true" /><span>Testing your agent: 24 of 30 cases</span></p>
            <progress className="selftest-bar" aria-label="Self-test progress" value={24} max={30} /></div>
          <div className="ui-card"><h3>Run the test case &ldquo;Allergens&rdquo;</h3><p className="ui-secondary">The agent wants to read your menu file.</p>
            <div className="approval-decision"><p>Expires in 58 min</p><div className="ui-actions"><Button variant="primary">Allow once</Button>
              <Button variant="danger">Deny</Button><Button>Request changes</Button></div></div></div>
        </div>
      </div>
    </section>

    <section aria-labelledby="dev-buttons"><h2 id="dev-buttons">Buttons</h2>
      <p>Hover, press and focus them: press shows a ripple and a ring of light. Primary and Brain buttons sweep light on hover.</p>
      <div className="dev-row"><Button variant="primary"><Plus />New agent</Button><Button>Review tests</Button><Button variant="quiet">Rename</Button>
        <Button variant="ai" className="bm-hover"><BrandMark size={16} mono />Ask the Brain</Button><Button variant="danger">Delete draft</Button></div>
      <div className="dev-row"><Button variant="primary" disabled>New agent</Button><Button disabled>Review tests</Button><Button variant="quiet" disabled>Rename</Button>
        <Button variant="ai" disabled>Ask the Brain</Button><Button variant="danger" disabled>Delete draft</Button></div>
      <div className="dev-row"><Button variant="primary" aria-busy="true" disabled>Deploying</Button><Button aria-busy="true" disabled>Running tests</Button>
        <Button variant="ai" aria-busy="true" disabled>Thinking</Button></div>
    </section>

    <section aria-labelledby="dev-badges"><h2 id="dev-badges">Badges</h2>
      <div className="dev-row"><span className="ui-badge ui-badge--success"><span className="live-dot" aria-hidden="true" />Live</span>
        <Badge tone="success" mark>Tests passed</Badge><Badge tone="ai">Written by the Brain</Badge><Badge tone="brand">Next</Badge>
        <Badge tone="warning" mark>Needs you</Badge><Badge tone="danger" mark>Failed</Badge><Badge>Draft</Badge></div>
    </section>

    <section aria-labelledby="dev-cards"><h2 id="dev-cards">Cards and tiles</h2>
      <div className="dev-grid">
        <Card><div className="dev-card-head"><IconTile icon={BookOpen} /><div><h3>Help pages</h3><p className="ui-secondary">12 pages read</p></div></div></Card>
        <a className="ui-card dev-link-card" href="#dev-cards"><div className="dev-card-head"><IconTile icon={Sparkles} tone="ai" /><div><h3>Card you can open</h3><p className="ui-secondary">It lifts on hover</p></div></div></a>
        <Card><div className="dev-card-head"><IconTile icon={Wrench} tone="success" /><div><h3>Inset facts</h3></div></div>
          <div className="ui-inset dev-facts"><span>Version</span><span className="nums">3</span><span>Cost</span><span className="nums">$0.09</span></div></Card>
      </div>
    </section>

    <section aria-labelledby="dev-fields"><h2 id="dev-fields">Fields</h2>
      <form className="dev-fields" aria-label="Sample fields" onSubmit={event => event.preventDefault()}>
        <Field label="Website address" hint="For example https://example.com">{(id, hint) => <input id={id} aria-describedby={hint} placeholder="https://example.com" />}</Field>
        <Field label="Shop name" hint="Add https:// to the start of the address.">{(id, hint) => <input id={id} aria-describedby={hint} aria-invalid="true" defaultValue="example.com" />}</Field>
        <Field label="Kind">{id => <select id={id} defaultValue="shop"><option value="shop">Online shop</option><option value="help">Help pages</option></select>}</Field>
        <Field label="Disabled">{id => <input id={id} disabled defaultValue="Read only" />}</Field>
        <Field label="Your message" className="dev-wide">{id => <textarea id={id} rows={3} placeholder="Tell the agent what to do" />}</Field>
      </form>
      <SegmentedControl label="Mode" value={mode} onChange={setMode} options={[{ value: 'chat', label: 'Just talk' }, { value: 'work', label: 'Make changes' }]} />
    </section>

    <section aria-labelledby="dev-tabs"><h2 id="dev-tabs">Tabs</h2>
      <Tabs label="Sample tabs" value={tab} onChange={setTab} tabs={[
        { value: 'overview', label: 'Overview', content: <p className="ui-secondary">The indicator slides to the chosen tab.</p> },
        { value: 'activity', label: 'Activity', content: <p className="ui-secondary">Activity content.</p> },
        { value: 'settings', label: 'Settings', content: <p className="ui-secondary">Settings content.</p> }]} />
    </section>

    <section aria-labelledby="dev-table"><h2 id="dev-table">Table</h2>
      <div className="ui-table-wrap"><table className="ui-table"><thead><tr><th>Test</th><th>Result</th><th className="dev-num">Time</th></tr></thead>
        <tbody><tr><td>Opening hours</td><td><Badge tone="success" mark>Passed</Badge></td><td className="dev-num nums">1.2 s</td></tr>
          <tr><td>Allergens</td><td><Badge tone="success" mark>Passed</Badge></td><td className="dev-num nums">0.9 s</td></tr>
          <tr><td>Duplicate order numbers</td><td><Badge tone="danger" mark>Failed</Badge></td><td className="dev-num nums">2.4 s</td></tr></tbody></table></div>
    </section>

    <section aria-labelledby="dev-kinds"><h2 id="dev-kinds">Step kinds and the Brain avatar</h2>
      <p>Each step in the run timeline shows its kind of work as an icon, and how it went as the mark&rsquo;s tone and a corner badge. The Brain&rsquo;s
        avatar thinks while it works, speaks while steps stream in, and shows done once.</p>
      <div className="dev-row dev-avatars">{avatarStates.map(state => <figure key={state}><AgentAvatar size={64} label={state} state={state} level={state === 'speaking' ? 0.6 : undefined} />
        <figcaption><code>{state}</code></figcaption></figure>)}</div>
      <div className="ui-card dev-kinds"><table><thead><tr><th scope="col">Kind</th>{markStates.map(state => <th scope="col" key={state}>{state}</th>)}</tr></thead>
        <tbody>{KINDS.map(kind => <tr key={kind}><th scope="row"><code>{kind}</code></th>{markStates.map(state => <td key={state}>
          <ol className="run-timeline"><li className="run-step" data-state={state}><Mark state={state} tool={kindExample[kind]} /></li></ol></td>)}</tr>)}</tbody></table></div>
    </section>

    <section aria-labelledby="dev-states"><h2 id="dev-states">Loading, empty and error</h2>
      <div className="dev-grid">
        <Card><Loader label="Getting tests" /></Card>
        <EmptyState title="No agents yet" description="Describe the job, and the Brain designs an agent with you."><Button variant="primary"><Plus />New agent</Button></EmptyState>
        <ErrorState title="Could not load the tests" description="The server did not answer. Check your connection, then try again."><Button>Try again</Button></ErrorState>
      </div>
    </section>

    <section aria-labelledby="dev-overlays"><h2 id="dev-overlays">Dialog and notice</h2>
      <div className="dev-row"><Button onClick={() => setDialog(true)}>Open a dialog</Button><Button onClick={() => setToast(true)}>Show a notice</Button></div>
      <ConfirmDialog open={dialog} title="Deploy agent" description="Blue Door FAQ, version 3, goes live for your customers." confirmLabel="Deploy agent"
        onClose={() => setDialog(false)} onConfirm={() => undefined} />
      {toast && <Toast message="Agent deployed" onDismiss={() => setToast(false)} timeoutMs={600000} />}
    </section>
  </div>;
}
