import { useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AgentAvatar } from '@agentogami/brand';
import { ArrowUp, Check, ChevronRight, FileText, FlaskConical, Hammer, KeyRound, MessageCircle, Paperclip, Plus, Rocket, Search,
  SlidersHorizontal, UserRound } from 'lucide-react';
import { Badge, Button, IconTile, TestRunBar } from '../components/ui/primitives';
import { ThemeToggle } from '../components/ui/ThemeToggle';
import './Studio.css';
import './DevLooks.css';

/** Studio redesign plan 2026-11-29, slice 1: three static directions in the Lagoon system for Talk, Home and Conversations, for the owner
 * to pick one before the cards are restyled (studio.md: show options for a large redesign). A hidden dev page (/dev/looks, like /dev/ui):
 * it reads no data and calls no API; every word and number on it is a made-up example. The cards, the status strip and the try card that
 * slices 2 to 4 ship are built so that any of the three can restyle them later; nothing in those slices waits for the choice.
 *
 * - A, "Calm thread": one centred column, the strip as a slim line on top, every card in the thread, finished ones folded to a line.
 * - B, "Story rail": the same thread hung on a rail of icons down the inline-start side, so the agent's story reads at a glance.
 * - C, "Desk with dock": the conversation beside a narrow "Needs you" dock that holds every open card; on a phone the dock is a chip row. */
const LOOKS = [['a', 'Calm thread'], ['b', 'Story rail'], ['c', 'Desk with dock']] as const;
const SCREENS = [['talk', 'Talk'], ['home', 'Home'], ['conversations', 'Conversations']] as const;
type Look = (typeof LOOKS)[number][0];
type Screen = (typeof SCREENS)[number][0];

export function DevLooks() {
  const [params, setParams] = useSearchParams();
  const look = (LOOKS.find(([key]) => key === params.get('look'))?.[0] ?? 'a') as Look;
  const screen = (SCREENS.find(([key]) => key === params.get('screen'))?.[0] ?? 'talk') as Screen;
  const set = (key: string, value: string) => { const next = new URLSearchParams(params); next.set(key, value); setParams(next, { replace: true }); };
  return <div className="looks" data-look={look} data-screen={screen}>
    <header className="looks-bar">
      <div><h1>Three looks</h1><p>Static examples for choosing a direction. Every name and number here is made up.</p></div>
      <div className="looks-pickers">
        <div role="radiogroup" aria-label="Look" className="looks-segments">{LOOKS.map(([key, label]) =>
          <button key={key} type="button" role="radio" aria-checked={look === key} onClick={() => set('look', key)}>{key.toUpperCase()} · {label}</button>)}</div>
        <div role="radiogroup" aria-label="Screen" className="looks-segments">{SCREENS.map(([key, label]) =>
          <button key={key} type="button" role="radio" aria-checked={screen === key} onClick={() => set('screen', key)}>{label}</button>)}</div>
        <ThemeToggle />
      </div>
    </header>
    <main className="looks-stage" aria-label={`${LOOKS.find(([key]) => key === look)?.[1]}: ${screen}`}>
      {screen === 'talk' ? <Talk look={look} /> : screen === 'home' ? <Home look={look} /> : <Conversations look={look} />}
    </main>
  </div>;
}

/* ---- Talk ------------------------------------------------------------------------------------------------------------------------- */

function Strip({ look }: { look: Look }) {
  return <div className="looks-strip" role="region" aria-label="Where things stand">
    <div className="looks-strip-who"><h2>Returns helper</h2><Badge tone="neutral">Built</Badge></div>
    <p className="looks-strip-line"><span>Version 1 is built</span><span aria-hidden="true">·</span><span className="nums">18 of 20 tests passed</span>
      {look !== 'a' && <><span aria-hidden="true">·</span><span>nothing is live yet</span></>}</p>
    <Button variant="primary"><Rocket aria-hidden="true" strokeWidth={1.75} />Go live</Button>
  </div>;
}

function Folded({ icon, children }: { icon: typeof FileText; children: ReactNode }) {
  const Icon = icon;
  return <div className="looks-folded"><span className="looks-folded-icon" aria-hidden="true"><Icon strokeWidth={1.75} /></span>
    <span>{children}</span><Check className="looks-tick" aria-label="done" strokeWidth={1.75} /></div>;
}

function Bubble({ who, children }: { who: 'you' | 'designer'; children: ReactNode }) {
  return <div className={`looks-bubble looks-bubble--${who}`}>
    {who === 'designer' && <AgentAvatar size={28} label="" />}
    <div><p className="looks-who">{who === 'you' ? 'You' : 'Your designer'}</p><p>{children}</p></div>
  </div>;
}

function TestReport() {
  return <section className="looks-card" aria-label="Test report">
    <header><IconTile icon={FlaskConical} tone="success" /><div><h3>Test report</h3><p className="looks-meta">Version 1 · finished 4 min ago</p></div></header>
    <p className="looks-big nums">18 <span>of 20 passed</span></p>
    <TestRunBar passed={18} failed={2} total={20} />
    <p className="looks-meta">2 answers missed the return window for sale items. You can go live now; your designer keeps improving it.</p>
    <div className="looks-actions"><Button variant="quiet">See what failed</Button><Button variant="quiet">Test again</Button></div>
  </section>;
}

function TryCard() {
  return <section className="looks-card" aria-label="Try it">
    <header><IconTile icon={MessageCircle} /><div><h3>Try it here</h3><p className="looks-meta">Version 1 · nothing you say here reaches customers</p></div></header>
    <div className="looks-try">
      <p className="looks-try-q">Can I return shoes I wore once?</p>
      <p className="looks-try-a">You can return shoes within 30 days if they are unworn. Worn shoes can be exchanged for store credit.</p>
    </div>
    <div className="looks-try-box"><span>Ask your agent something</span><Button><ArrowUp aria-hidden="true" strokeWidth={1.75} />Ask</Button></div>
    <div className="looks-actions"><Button variant="quiet">Use sample data</Button></div>
  </section>;
}

function GoLive() {
  return <section className="looks-card looks-card--open" aria-label="Go live">
    <header><IconTile icon={Rocket} /><div><h3>Version 1 is ready to go live</h3><p className="looks-meta">Built 6 min ago · 18 of 20 tests</p></div></header>
    <ul className="looks-list"><li>A chat page with its own link</li><li>A chat box for your website</li><li>Answers only from your return policy and your shop</li></ul>
    <div className="looks-actions"><Button variant="primary"><Rocket aria-hidden="true" strokeWidth={1.75} />Go live</Button>
      <span className="looks-meta">Usually live in about 2 minutes</span></div>
  </section>;
}

function Composer() {
  return <div className="looks-composer">
    <div className="beam studio-beam"><div className="beam-inner studio-beam-inner">
      <Paperclip aria-hidden="true" strokeWidth={1.75} className="looks-clip" />
      <span className="looks-placeholder">Talk to your designer</span>
      <Button variant="ai"><ArrowUp aria-hidden="true" strokeWidth={1.75} />Send</Button></div></div>
  </div>;
}

const STORY: { icon: typeof FileText; node: ReactNode }[] = [
  { icon: UserRound, node: <Bubble who="you">Help my customers with return questions from my shop website.</Bubble> },
  { icon: FileText, node: <Folded icon={FileText}>18 pages read from shop.example.com</Folded> },
  { icon: KeyRound, node: <Folded icon={KeyRound}>Shop key saved and tested</Folded> },
  { icon: Hammer, node: <Folded icon={Hammer}>You approved the build · version 1</Folded> },
  { icon: FlaskConical, node: <TestReport /> },
  { icon: MessageCircle, node: <TryCard /> },
  { icon: Rocket, node: <GoLive /> },
];

function Talk({ look }: { look: Look }) {
  const thread = <ol className="looks-thread">{STORY.map(({ icon: Icon, node }, index) => <li key={index}>
    {look === 'b' && <span className="looks-rail-node" aria-hidden="true"><Icon strokeWidth={1.75} /></span>}{node}</li>)}
    <li><Bubble who="designer">Version 1 is built. Try it above, or press Go live when you are happy. I will keep testing it meanwhile.</Bubble></li></ol>;
  if (look === 'c') return <div className="looks-talk looks-talk--desk">
    <Strip look={look} />
    <div className="looks-desk"><div className="looks-desk-main">{thread}<Composer /></div>
      <aside className="looks-dock" aria-label="Needs you"><h3>Needs you</h3>
        <button type="button" className="looks-dock-item"><Rocket aria-hidden="true" strokeWidth={1.75} /><span>Go live with version 1</span><ChevronRight aria-hidden="true" strokeWidth={1.75} /></button>
        <h3>Done</h3>
        <p className="looks-meta">Pages read · Key saved · Build approved · Tested</p></aside></div>
  </div>;
  return <div className={`looks-talk looks-talk--${look}`}><Strip look={look} />{thread}
    <div className="looks-needs" aria-label="Needs you"><span>Needs you</span><button type="button" className="looks-chip"><Rocket aria-hidden="true" strokeWidth={1.75} />Go live</button></div>
    <Composer /></div>;
}

/* ---- Home ------------------------------------------------------------------------------------------------------------------------- */

/** Conversations per day for a live agent; `null` is a day with no data, drawn as a gap, never as a zero. */
const DAYS: (number | null)[] = [4, 6, 5, null, 7, 9, 10];
function Sparkline() {
  const max = Math.max(...DAYS.map(value => value ?? 0));
  const runs: string[] = [];
  let current: string[] = [];
  DAYS.forEach((value, index) => {
    if (value === null) { if (current.length) runs.push(current.join(' ')); current = []; return; }
    current.push(`${index * 12},${22 - (value / max) * 18}`);
  });
  if (current.length) runs.push(current.join(' '));
  return <svg className="looks-spark" viewBox="0 0 72 24" aria-hidden="true">{runs.map(points => <polyline key={points} points={points} />)}</svg>;
}

function AgentCard({ live, name, fact, needs }: { live: boolean; name: string; fact: string; needs?: string }) {
  return <a href="#agent" className="looks-agent lift" aria-label={name}>
    <div className="looks-agent-top"><span className={`looks-dot${live ? ' looks-dot--live' : ''}`} aria-hidden="true" />
      <span className="looks-agent-state">{live ? 'Live' : 'Draft'}</span>{needs && <Badge tone="warning" mark>Needs you</Badge>}</div>
    <h3>{name}</h3><p className="looks-meta">{fact}</p>{live && <Sparkline />}
  </a>;
}

function Home({ look }: { look: Look }) {
  const digest = <ul className="looks-digest" aria-label="While you were away">
    <li><span className="looks-dot looks-dot--live" aria-hidden="true" />Returns helper had <strong className="nums">41</strong> conversations this week, <strong className="nums">3</strong> unhappy.<a href="#open">Open</a></li>
    <li><span className="looks-dot" aria-hidden="true" />Lead replier waits for you to choose its pages.<a href="#open">Open</a></li></ul>;
  const agents = <div className="looks-agents" aria-label="Your agents">
    <AgentCard live name="Returns helper" fact="41 conversations this week" />
    <AgentCard live={false} name="Lead replier" fact="18 of 52 pages ticked" needs="pages" />
    <a href="#new" className="looks-agent looks-agent--new lift"><Plus aria-hidden="true" strokeWidth={1.75} /><span>New agent</span></a></div>;
  const box = <div className="looks-home-box"><div className="beam studio-beam"><div className="beam-inner studio-beam-inner">
    <span className="looks-placeholder">What should we do? Describe a new agent or ask about yours</span>
    <Button variant="ai"><ArrowUp aria-hidden="true" strokeWidth={1.75} />Send</Button></div></div>
    <div className="looks-examples">{['Answer questions from my website', 'Reply to new leads by email', 'Sort support emails'].map(text =>
      <button key={text} type="button" className="looks-chip">{text}</button>)}</div></div>;
  const greet = <div className="looks-greet"><AgentAvatar size={look === 'b' ? 56 : 40} label="" /><div><h2>Good morning, Sara</h2>
    <p className="looks-meta">Your designer is here. Earlier talk is folded below.</p></div></div>;
  if (look === 'c') return <div className="looks-home looks-home--c"><div className="looks-home-main">{greet}{digest}{box}
    <button type="button" className="looks-earlier">Earlier talk</button></div><aside>{agents}</aside></div>;
  return <div className={`looks-home looks-home--${look}`}>{greet}{look === 'b' ? <>{agents}{digest}</> : <>{digest}{agents}</>}{box}
    <button type="button" className="looks-earlier">Earlier talk</button></div>;
}

/* ---- Conversations ---------------------------------------------------------------------------------------------------------------- */

const ROWS = [
  { id: 1, summary: 'Return of worn shoes', first: 'Can I return shoes I already wore outside?', outcome: 'Handed to staff', tone: 'warning', unhappy: true, ago: '12 min ago', length: '6 messages', lang: 'EN · website' },
  { id: 2, summary: 'Order 4471 delivery date', first: 'سفارش ۴۴۷۱ کی می‌رسد؟', outcome: 'Solved', tone: 'success', unhappy: false, ago: '40 min ago', length: '3 messages', lang: 'FA · website' },
  { id: 3, summary: 'Refund for a sale item', first: 'Do sale items get a refund?', outcome: 'Agent unsure', tone: 'neutral', unhappy: false, ago: '2 h ago', length: '4 messages', lang: 'EN · chat page' },
  { id: 4, summary: 'Exchange size', first: 'Can I swap these for a bigger size?', outcome: 'Solved', tone: 'success', unhappy: false, ago: 'Yesterday', length: '5 messages', lang: 'EN · website' },
] as const;

function Numbers() {
  return <div className="looks-numbers" aria-label="This week">
    <dl>{[['41', 'conversations'], ['36', 'solved by the agent'], ['3', 'unhappy'], ['9 s', 'to the first answer'], ['$1.80', 'cost']].map(([value, label]) =>
      <div key={label}><dt>{label}</dt><dd className="nums">{value}</dd></div>)}</dl>
    <p className="looks-meta">Unhappy counts what people did: a thumbs down, or "No" to "Did you get your answer?". The agent&rsquo;s own guess is shown on each conversation, labelled.</p>
  </div>;
}

function Inbox({ look, open, onOpen }: { look: Look; open: number; onOpen: (id: number) => void }) {
  return <div className="looks-inbox">
    <div className="looks-filters"><span className="looks-search"><Search aria-hidden="true" strokeWidth={1.75} />Search</span>
      {['Needs you 5', 'Unhappy 3', 'Unsure 2', 'Handed to staff 4', 'All'].map((label, index) =>
        <button key={label} type="button" className="looks-chip" aria-pressed={index === 4}>{label}</button>)}
      <button type="button" className="looks-chip"><SlidersHorizontal aria-hidden="true" strokeWidth={1.75} />Filters</button></div>
    {look === 'b' && <p className="looks-day">Today</p>}
    <ul className="looks-rows">{ROWS.map(row => <li key={row.id}><button type="button" className="looks-row" aria-current={open === row.id} onClick={() => onOpen(row.id)}>
      <span className="looks-row-head"><strong>{row.summary}</strong><span className="looks-meta">{row.ago}</span></span>
      <span className="looks-row-first" dir="auto">{row.first}</span>
      <span className="looks-row-tags"><Badge tone={row.tone} mark={row.tone !== 'neutral'}>{row.outcome}</Badge>{row.unhappy && <Badge tone="danger">Unhappy</Badge>}
        <span className="looks-meta">{row.length} · {row.lang}</span></span></button></li>)}</ul>
  </div>;
}

function Detail() {
  return <section className="looks-card looks-detail" aria-label="Conversation">
    <header><div><h3>Return of worn shoes</h3><p className="looks-meta">12 min ago · website · handed to staff</p></div></header>
    <Bubble who="you">Can I return shoes I already wore outside?</Bubble>
    <p className="looks-agent-answer">Worn shoes cannot be returned, but I can ask the team about an exchange. Shall I pass this to them?</p>
    <p className="looks-meta">The agent&rsquo;s own estimate: unsure · the customer seemed unhappy</p>
    <div className="looks-actions"><Button variant="primary">Teach the agent</Button><Button variant="quiet">What the agent did</Button></div>
  </section>;
}

function Conversations({ look }: { look: Look }) {
  const [open, setOpen] = useState(1);
  if (look === 'c') return <div className="looks-conv looks-conv--c"><Numbers /><div className="looks-split"><Inbox look={look} open={open} onOpen={setOpen} /><Detail /></div></div>;
  return <div className={`looks-conv looks-conv--${look}`}><Numbers /><Inbox look={look} open={open} onOpen={setOpen} />{look === 'a' && <Detail />}</div>;
}
