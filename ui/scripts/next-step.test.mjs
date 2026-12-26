import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

// Studio redesign slice 2: the status strip's pure decision (src/components/nextStep.ts), compiled with the repo's own TypeScript.
const directory = resolve(import.meta.dirname, '../.cache/next-step');
mkdirSync(directory, { recursive: true });
const compiled = resolve(directory, 'nextStep.mjs');
const transpile = name => ts.transpileModule(readFileSync(resolve(import.meta.dirname, `../src/components/${name}.ts`), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
}).outputText.replace(/from '\.\/testWords'/g, "from './testWords.mjs'");
writeFileSync(resolve(directory, 'testWords.mjs'), transpile('testWords'));
writeFileSync(compiled, transpile('nextStep'));
after(() => rmSync(directory, { recursive: true }));
const { nextStep, openCards, goLiveHeader, besideHeader, saidWith } = await import(pathToFileURL(compiled).href);

const test0 = { state: 'none', passed: null, of: null, done: null, total: null };
const base = { signedIn: true, outOfCredits: false, approval: null, question: false, key: null, pages: null, working: null, queued: 0,
  sendFailed: false, trouble: null, built: null, live: null, liveOff: false, waiting: 0, unhappy: null, conversations: null, read: null, talk: null };
const built = (over = {}) => ({ version: 1, approved: true, approvable: false, canGoLive: true, clicked: false, test: { ...test0, state: 'passed', passed: 18, of: 20 }, improving: false, ...over });
const serving = (over = {}) => ({ status: 'live', current: true, version: 1, canStart: false, stillServing: null, ...over });

// One case per row of the plan's table, in the table's order; `row` is the row the strip must show.
const rows = [
  [1, { signedIn: false }, { kind: 'link', to: 'signin' }],
  [1, { outOfCredits: true }, { kind: 'link', to: 'billing' }],
  [2, { approval: 'build' }, { kind: 'jump', target: 'build' }],
  [3, { question: true }, { kind: 'jump', target: 'question' }],
  [4, { key: 'Shop' }, { kind: 'jump', target: 'key' }],
  [5, { pages: { ticked: 18, total: 52 } }, { kind: 'jump', target: 'pages' }],
  [6, { working: { step: 'Reading your pages', seconds: 100 } }, null],
  [7, { built: built({ test: { ...test0, state: 'running', done: 12, total: 40 } }) }, { kind: 'jump', target: 'golive' }],
  [8, { trouble: 'failed' }, { kind: 'jump', target: 'trouble' }],
  [9, { built: built() }, { kind: 'jump', target: 'golive' }],
  [10, { built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'starting', version: null }) }, null],
  [11, { built: built({ version: 3 }), live: serving({ current: false, version: 2 }) }, { kind: 'jump', target: 'version' }],
  [12, { built: built({ clicked: true, canGoLive: false }), live: serving(), waiting: 2 }, { kind: 'link', to: 'inbox' }],
  [13, { built: built({ clicked: true, canGoLive: false }), live: serving(), unhappy: 3 }, { kind: 'link', to: 'unhappy' }],
  [14, {}, null],
  [15, { built: built({ clicked: true, canGoLive: false }), live: serving(), conversations: 41 }, null],
];

for (const [row, over, action] of rows) test(`row ${row}: ${JSON.stringify(over).slice(0, 90)}`, () => {
  const step = nextStep({ ...base, ...over });
  assert.equal(step.row, row);
  if (action === null) assert.equal(step.action, null);
  else for (const [key, value] of Object.entries(action)) assert.equal(step.action?.[key], value, key);
});

test('a live quiet agent offers "Talk to your agent": the team chat, the public page once on, or turning the public link on', () => {
  const quiet = { built: built({ clicked: true, canGoLive: false }), live: serving(), conversations: 0 };
  const team = nextStep({ ...base, ...quiet, talk: 'team' });
  assert.deepEqual([team.row, team.action?.kind, team.action?.to, team.action?.label.key], [15, 'link', 'team-chat', 'strip.do.talk']);
  const open = nextStep({ ...base, ...quiet, talk: 'public' });
  assert.deepEqual([open.action?.kind, open.action?.to, open.action?.label.key], ['link', 'public-chat', 'strip.do.talk']);
  const shut = nextStep({ ...base, ...quiet, talk: 'public-off' });
  assert.deepEqual([shut.action?.kind, shut.action?.to, shut.action?.label.key], ['link', 'public-link', 'strip.do.publicLink']);
  assert.equal(nextStep({ ...base, ...quiet, talk: null }).action, null, 'nothing to talk to: no action');
  assert.equal(nextStep({ ...base, ...quiet, talk: 'team', waiting: 2 }).row, 12, 'people waiting still come first');
});

test('a draft the designer has not had a turn on does not say a turn finished; after a turn it still does', () => {
  const fresh = nextStep({ ...base, noTurn: true });
  assert.deepEqual([fresh.row, fresh.state, fresh.happening, fresh.action], [14, 'draft', null, null]);
  assert.deepEqual(fresh.exists.map(fact => fact.key), ['strip.fact.nothingBuilt']);
  assert.equal(nextStep({ ...base, noTurn: false }).happening.key, 'strip.finished');
  assert.equal(nextStep({ ...base }).happening.key, 'strip.finished', 'a read that does not say keeps the sentence it always had');
  // a built version is a finished turn whatever the flag says
  assert.equal(nextStep({ ...base, noTurn: true, built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopped' }) }).happening?.key, 'strip.finishedBuilt');
});

test('the order: a waiting card wins over work in progress, and work in progress over a built version', () => {
  assert.equal(nextStep({ ...base, approval: 'build', working: { step: null, seconds: 1 }, built: built() }).row, 2);
  assert.equal(nextStep({ ...base, working: { step: null, seconds: 1 }, built: built() }).row, 6);
  assert.equal(nextStep({ ...base, signedIn: false, approval: 'build' }).row, 1);
  // a running test with Go live open (row 7) is shown before an old failure (row 8): the person can act on a version that exists
  assert.equal(nextStep({ ...base, trouble: 'failed', built: built({ test: { ...test0, state: 'running', done: 1, total: 4 } }) }).row, 7);
});

test('a version that is not approved yet says "Approve and go live"; an approved one "Go live"', () => {
  assert.equal(nextStep({ ...base, built: built({ approved: false, approvable: true, canGoLive: false }) }).action.label.key, 'strip.do.approveGoLive');
  assert.equal(nextStep({ ...base, built: built() }).action.label.key, 'strip.do.goLive');
});

test('no action of the strip decides anything: every one is a jump, a link or a suggestion for the message box; only an expired card is asked for again', () => {
  const kinds = new Set(rows.map(([, over]) => nextStep({ ...base, ...over }).action?.kind).filter(Boolean));
  for (const kind of kinds) assert.ok(['jump', 'link', 'fill'].includes(kind), kind);
  for (const trouble of ['failed', 'limit', 'unknown', 'interrupted']) assert.equal(nextStep({ ...base, trouble }).action.kind, 'jump', trouble);
});

test('the quiet designer (S1): the line says it finished and what exists; proof round 2, bug 7a: it suggests no words (the designer may be asking for files)', () => {
  const step = nextStep({ ...base, read: 18 });
  assert.equal(step.happening.key, 'strip.finished');
  assert.deepEqual(step.exists.map(item => item.key), ['strip.fact.nothingBuilt', 'strip.fact.read']);
  assert.equal(step.action, null);
  assert.deepEqual(nextStep({ ...base, read: 1 }).exists[1], { key: 'strip.fact.readOne', vars: { n: 1 } }, 'one source, not "1 sources"');
});

test('proof round 2, bug 4: a live team agent that needs one restart for its team chat says so, and the strip jumps to the card that restarts', () => {
  const quiet = { built: built({ clicked: true, canGoLive: false }), live: serving(), conversations: 0, talk: null };
  const step = nextStep({ ...base, ...quiet, teamRestart: true });
  assert.deepEqual([step.row, step.happening.key, step.action?.kind, step.action?.target, step.action?.label.key], [15, 'strip.teamRestart', 'jump', 'golive', 'strip.do.restart']);
  assert.deepEqual(openCards({ ...base, ...quiet, teamRestart: true }), ['golive']);
  assert.equal(nextStep({ ...base, ...quiet, teamRestart: true, waiting: 2 }).row, 12, 'people waiting still come first');
  assert.equal(nextStep({ ...base, ...quiet, teamRestart: false }).action, null);
});

test('a message sent while the designer works is said to wait (L4)', () => {
  assert.equal(nextStep({ ...base, working: { step: null, seconds: null }, queued: 1 }).happening.key, 'strip.workingQueued');
});

test('state words: Draft before a build, Built after, Going live while the server starts it, Live once served (W4: never "Being built")', () => {
  assert.equal(nextStep(base).state, 'draft');
  assert.equal(nextStep({ ...base, built: built() }).state, 'built');
  assert.equal(nextStep({ ...base, built: built({ clicked: true }), live: serving({ status: 'starting' }) }).state, 'going-live');
  assert.equal(nextStep({ ...base, built: built({ clicked: true }), live: serving() }).state, 'live');
});

test('the dock lists every open card in the strip order', () => {
  assert.deepEqual(openCards({ ...base, approval: 'build', key: 'Shop', pages: { ticked: 1, total: 2 }, built: built() }), ['build', 'key', 'pages', 'golive']);
  assert.deepEqual(openCards({ ...base, built: built({ version: 3 }), live: serving({ current: false }) }), ['version']);
  assert.deepEqual(openCards({ ...base, built: built({ clicked: true }), live: serving() }), []);
});

test('a built version the designer is improving says so, and Go live stays open', () => {
  const step = nextStep({ ...base, built: built({ improving: true }) });
  assert.equal(step.row, 9);
  assert.ok(step.exists.some(item => item.key === 'strip.fact.improving'));
});

test('on a server that does not start agents a clicked Go live is a saved request, never "going live"', () => {
  const step = nextStep({ ...base, built: built({ clicked: true, canGoLive: false }), liveOff: true });
  assert.equal(step.happening.key, 'strip.requestedOff');
  assert.equal(step.state, 'built');
});

test('review F2: while version 1 still serves and version 2 starts, the agent is live with version 1', () => {
  const step = nextStep({ ...base, built: built({ version: 2, clicked: true, canGoLive: false }), live: serving({ status: 'waiting', version: 2, stillServing: 1 }) });
  assert.equal(step.state, 'live');
  assert.equal(step.row, 10);
  assert.deepEqual(step.exists[0], { key: 'strip.fact.liveN', vars: { n: 1 } });
});

test('while an earlier version answers, a version that is on its way or did not go live never reads as nothing being live', () => {
  const clicked = built({ version: 5, clicked: true, canGoLive: false });
  const failed = { ...base, built: clicked, live: serving({ status: 'failed', version: 5, canStart: true, stillServing: 4, earlier: true }) };
  const step = nextStep(failed);
  assert.equal(step.state, 'live');
  assert.deepEqual(step.exists.slice(0, 2), [{ key: 'strip.fact.liveN', vars: { n: 4 } }, { key: 'strip.fact.builtN', vars: { n: 5 } }]);
  assert.deepEqual(step.happening, { key: 'strip.switchFailedN', vars: { n: 5 } });
  assert.equal(step.action.label.key, 'strip.do.tryAgain');
  assert.deepEqual(goLiveHeader(failed), { kind: 'failed', version: 5, earlier: true });
  assert.deepEqual(nextStep({ ...failed, live: { ...failed.live, status: 'starting' } }).happening, { key: 'strip.goingLiveN', vars: { n: 5 } });
  // its number is not known: it is live all the same
  const unnumbered = nextStep({ ...failed, live: { ...failed.live, stillServing: null } });
  assert.deepEqual([unnumbered.state, unnumbered.exists[0].key], ['live', 'strip.fact.live']);
  // a sixth version is built after the fifth did not go live: it is a newer version of a live agent, not a first Go live
  assert.deepEqual(goLiveHeader({ ...failed, built: built({ version: 6 }) }), { kind: 'newer', version: 6, live: 4 });
  assert.deepEqual(openCards({ ...failed, built: built({ version: 6 }) }), ['version']);
});

test('the live version started again reads as live, being refreshed or started, never as going live', () => {
  const clicked = built({ version: 4, clicked: true, canGoLive: false });
  const facts = (status, again) => ({ ...base, built: clicked, live: serving({ status, version: 4, canStart: status === 'failed', stillServing: 4, earlier: true, again }) });
  for (const [status, again, key] of [['starting', 'refresh', 'strip.refreshing'], ['waiting', 'start', 'strip.restarting'],
    ['failed', 'refresh', 'strip.refreshFailed'], ['failed', 'start', 'strip.restartFailed']]) {
    const step = nextStep(facts(status, again));
    assert.deepEqual([step.state, step.happening.key, step.exists[0]], ['live', key, { key: 'strip.fact.liveN', vars: { n: 4 } }]);
    assert.equal(step.exists.some(item => item.key.startsWith('strip.fact.built')), false);
    assert.equal(goLiveHeader(facts(status, again)).again, again);
  }
});

test('a clicked version whose server stopped it offers Start again on the card', () => {
  const step = nextStep({ ...base, built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopped', canStart: true }) });
  assert.equal(step.row, 10);
  assert.equal(step.action.target, 'golive');
});

// Proof round 1 (2026-11-30), bug 3: the strip named the wrong next step.
test('3a: while the designer works (a build running), the working line and its clock win over a key or a page list waiting', () => {
  const working = { step: 'Building your agent', seconds: 30 };
  const key = nextStep({ ...base, key: 'HubSpot contacts', working });
  assert.equal(key.row, 6);
  assert.equal(key.tone, 'working');
  assert.equal(key.action, null);
  assert.equal(nextStep({ ...base, pages: { ticked: 3, total: 9 }, working }).row, 6);
  // the waiting key card is not lost: the dock still lists it, and it is the strip's line again once the work ends
  assert.deepEqual(openCards({ ...base, key: 'HubSpot contacts', working }), ['key']);
  assert.equal(nextStep({ ...base, key: 'HubSpot contacts' }).row, 4);
});

test('3c: an approval that is not the build (a background task) is never called "ready to build"', () => {
  const step = nextStep({ ...base, approval: 'other' });
  assert.equal(step.row, 2);
  assert.equal(step.happening.key, 'strip.asks');
  assert.equal(step.action.kind, 'jump');
  assert.equal(step.action.target, 'build');
  assert.equal(step.action.label.key, 'strip.do.reviewAsk');
  assert.equal(nextStep({ ...base, approval: 'build' }).happening.key, 'strip.approval');
  assert.deepEqual(openCards({ ...base, approval: 'other' }), ['build']);
});

test('while a card waits, a live agent is said to keep answering, unless its day limit stopped it', () => {
  const live = { built: built({ clicked: true, canGoLive: false }), live: serving() };
  for (const [approval, key] of [['other', 'strip.asks'], ['build', 'strip.approval']]) {
    assert.equal(nextStep({ ...base, approval, ...live }).happening.key, `${key}Live`);
    assert.equal(nextStep({ ...base, approval, ...live, live: serving({ status: 'starting', stillServing: 2 }) }).happening.key, `${key}Live`);
    assert.equal(nextStep({ ...base, approval, ...live, live: serving({ status: 'stopped' }) }).happening.key, key);
    assert.equal(nextStep({ ...base, approval, ...live, dayLimit: { amount: '5', at: '00:00' } }).happening.key, key);
  }
});

test('a test none of whose questions ran, or a version that cannot be self-tested, says not tested, never a zero or "being tested"', () => {
  const none = nextStep({ ...base, built: built({ test: { ...test0, state: 'not_run', of: 17 } }) });
  assert.deepEqual(none.exists.map(item => item.key), ['strip.fact.builtN', 'strip.fact.notRun']);
  assert.equal(none.exists[1].vars.of, 17);
  assert.equal(none.action?.target, 'golive', 'Go live stays open');
  const never = nextStep({ ...base, built: built({ test: { ...test0, state: 'not_run' } }) });
  assert.deepEqual(never.exists.map(item => item.key), ['strip.fact.builtN', 'strip.fact.notTestable']);
});

test('a built version with no test set is never "being tested"; while the designer works it says nothing of a test, otherwise it says it was not tested yet', () => {
  const noTest = built({ test: { ...test0, state: 'none' } });
  const keys = facts => nextStep({ ...base, built: noTest, ...facts }).exists.map(item => item.key);
  // no test of this build exists, and the designer being at work does not make one run: nothing is said of a test
  assert.deepEqual(keys({ working: { step: 'Writing the tests', seconds: 20 } }), ['strip.fact.builtN'], 'the designer is still at work: no test is claimed');
  assert.deepEqual(keys({ question: true }), ['strip.fact.builtN', 'strip.fact.notTested'], 'the designer waits for an answer');
  assert.deepEqual(keys({ approval: 'other' }), ['strip.fact.builtN', 'strip.fact.notTested'], 'the designer waits for an approval');
  assert.deepEqual(keys({}), ['strip.fact.builtN', 'strip.fact.notTested'], 'the designer is done and no test exists');
  // a self-test that reports its progress is running, whatever the review's test state says
  const progress = built({ test: { ...test0, state: 'none', done: 3, total: 10 } });
  assert.deepEqual(nextStep({ ...base, built: progress, working: { step: null, seconds: 5 } }).exists.map(item => item.key), ['strip.fact.builtN', 'strip.fact.testing'], 'a self-test with progress is being tested');
  const running = built({ test: { ...test0, state: 'running' } });
  assert.deepEqual(nextStep({ ...base, built: running }).exists.map(item => item.key), ['strip.fact.builtN', 'strip.fact.testingBare'], 'a running self-test is being tested');
});

test('a self-test the platform is about to start is said to be starting, never "not tested yet"; once every question was asked, the answers are being checked', () => {
  const facts = (test, over = {}) => nextStep({ ...base, built: built({ test: { ...test0, ...test } }), ...over }).exists.map(item => item.key);
  assert.deepEqual(facts({ due: true }), ['strip.fact.builtN', 'strip.fact.testStarting']);
  assert.deepEqual(facts({ due: false }), ['strip.fact.builtN', 'strip.fact.notTested'], 'no test was promised, or it could not start');
  assert.deepEqual(facts({ state: 'passed', passed: 3, of: 3, due: true }), ['strip.fact.builtN', 'strip.fact.tests'], 'a finished test keeps its result');
  assert.deepEqual(facts({ state: 'running', done: 20, total: 21 }), ['strip.fact.builtN', 'strip.fact.testing']);
  assert.deepEqual(facts({ state: 'running', done: 21, total: 21 }), ['strip.fact.builtN', 'strip.fact.testResult']);
  assert.deepEqual(facts({ state: 'running', done: 10, total: 14, checking: true }), ['strip.fact.builtN', 'strip.fact.testCheckingCount'], 'every question was asked, four answers wait: named with its count');
});

test('a live agent stopped at its day limit says so before anything else of the live agent, and offers words for the designer', () => {
  const live = { built: built({ clicked: true, canGoLive: false }), live: serving(), conversations: 41 };
  const dayLimit = { amount: 'USD 5.00', at: '14:05' };
  const step = nextStep({ ...base, ...live, dayLimit, waiting: 2, unhappy: 3, talk: 'public' });
  assert.deepEqual([step.row, step.tone, step.happening.key, step.happening.vars], [12, 'trouble', 'strip.dayLimit', dayLimit]);
  assert.deepEqual([step.action?.kind, step.action?.text?.key, step.action?.label.key], ['fill', 'strip.fill.dayLimit', 'strip.do.raiseLimit']);
  assert.equal(nextStep({ ...base, ...live, dayLimit: null, waiting: 2 }).happening.key, 'strip.waiting', 'no notice: the waiting people as before');
  assert.equal(nextStep({ ...base, ...live, dayLimit, working: { step: null, seconds: 3 } }).row, 6, "the designer's work still comes first");
});

test('a self-test whose cases a limit stopped before their verdict counts the graded ones and says the rest plainly', () => {
  // production 2026-12-11: 2 passed, 1 failed, 8 not graded of 11 read "2 of 11 tests passed"
  const stopped = nextStep({ ...base, built: built({ test: { ...test0, state: 'issues', passed: 2, of: 11, failed: 1 } }) });
  assert.deepEqual(stopped.exists[1], { key: 'strip.fact.testsGraded', vars: { passed: 2, graded: 3 }, tail: [{ key: 'quality.count.notGraded', vars: { n: 8 } }] });
  // a question the test could not run is said as that, and the ones that ran with no verdict as not graded, each with its count
  const both = nextStep({ ...base, built: built({ test: { ...test0, state: 'issues', passed: 11, of: 22, failed: 2, untested: 8 } }) }).exists[1];
  assert.deepEqual(both, { key: 'strip.fact.testsGraded', vars: { passed: 11, graded: 13 },
    tail: [{ key: 'quality.count.notGraded', vars: { n: 1 } }, { key: 'quality.untested.count', vars: { n: 8 } }] });
  assert.equal(saidWith((key, vars) => `${key} ${Object.values(vars).join('/')}`, both), 'strip.fact.testsGraded 11/13 · quality.count.notGraded 1 · quality.untested.count 8');
  const all = nextStep({ ...base, built: built({ test: { ...test0, state: 'issues', passed: 10, of: 11, failed: 1 } }) });
  assert.deepEqual(all.exists[1], { key: 'strip.fact.tests', vars: { passed: 10, of: 11 } }, 'every case graded: as before');
  const older = nextStep({ ...base, built: built({ test: { ...test0, state: 'issues', passed: 2, of: 11 } }) });
  assert.deepEqual(older.exists[1], { key: 'strip.fact.tests', vars: { passed: 2, of: 11 } }, 'an older host without the count: as before');
});

test('one place chooses why a finished test graded nothing, from the stored reason of each case', async () => {
  const { ungradedOf } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  assert.equal(ungradedOf({ passed: 0, of: 15, failed: 0 }), 'no_verdict', 'answered, the checker judged none');
  assert.equal(ungradedOf({ passed: 0, of: 15, failed: 0, untested: 15 }), 'could_not_run', 'the test world ran none');
  assert.equal(ungradedOf({ passed: 0, of: 15, failed: 0, untested: 3, stopped: 12 }), 'stopped', 'a limit stopped them');
  assert.equal(ungradedOf({ passed: 0, of: 15, failed: 0, ungraded: 'stopped' }), 'stopped', "the host's own reading wins");
  assert.equal(ungradedOf({ passed: 0, of: 15, failed: 1 }), null, 'one graded answer: the counts are shown');
  assert.equal(ungradedOf({ passed: 0, of: 15 }), null, 'an older host without the failed count: as before');
  assert.equal(ungradedOf({ passed: null, of: null, failed: 0 }), null, 'nothing to read');
});

test('every place says a test that graded nothing in English and Persian, with the singular for one question', async () => {
  const { ungradedWords } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const messages = resolve(import.meta.dirname, '../src/i18n/messages');
  const read = lang => Object.assign({}, ...readdirSync(messages).filter(name => name.endsWith(`.${lang}.json`) || name === `${lang}.json`)
    .map(name => JSON.parse(readFileSync(resolve(messages, name), 'utf8'))));
  const [en, fa] = [read('en'), read('fa')];
  for (const why of ['could_not_run', 'stopped', 'no_verdict']) for (const place of ['fact', 'dock', 'card', 'notice']) {
    const { key, vars } = ungradedWords(why, 15, place);
    assert.deepEqual(vars, { of: 15, n: 15 });
    assert.ok(en[key] && fa[key], `${why} at ${place}: ${key} in both languages`);
    if (why !== 'could_not_run') assert.ok(en[`${key}.one`] && fa[`${key}.one`], `${key}.one`);
  }
  const card = en[ungradedWords('no_verdict', 15, 'card').key];
  assert.match(card, /could not judge/);
  assert.doesNotMatch(card, /could not run|0 of/, 'answered questions never read as "could not run" or "0 of N passed"');
});

test('the header says why a finished test graded nothing: not judged, stopped, or could not run', () => {
  const fact = test => nextStep({ ...base, built: built({ test: { ...test0, ...test } }) }).exists[1];
  assert.deepEqual(fact({ state: 'not_run', of: 15, ungraded: 'no_verdict' }), { key: 'strip.fact.notJudged', vars: { of: 15, n: 15 } });
  assert.deepEqual(fact({ state: 'not_run', of: 15, ungraded: 'stopped' }).key, 'strip.fact.notFinished');
  assert.deepEqual(fact({ state: 'not_run', of: 15, ungraded: 'could_not_run' }).key, 'strip.fact.notRun');
  assert.deepEqual(fact({ state: 'issues', passed: 0, of: 15, failed: 0 }).key, 'strip.fact.notJudged', 'never "0 of 15 tests passed"');
});

test('a self-test the checker\'s provider stopped says so in the header, with the Quality tab\'s own sentence; other stops add nothing', async () => {
  const { stopWords, KEEP_ON_PHONE } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const facts = test => nextStep({ ...base, built: built({ test: { ...test0, ...test } }) }).exists.map(item => item.key);
  assert.deepEqual(facts({ state: 'issues', passed: 4, of: 17, failed: 0, stop: 'judge_refused' }),
    ['strip.fact.builtN', 'strip.fact.testsGraded', 'quality.stop.judge_refused']);
  assert.deepEqual(facts({ state: 'not_run', of: 15, ungraded: 'no_verdict', stop: 'judge_refused' }),
    ['strip.fact.builtN', 'strip.fact.notJudged', 'quality.stop.judge_refused']);
  assert.deepEqual(facts({ state: 'issues', passed: 4, of: 17, failed: 0, stop: 'day_limit' }), ['strip.fact.builtN', 'strip.fact.testsGraded']);
  assert.deepEqual(facts({ state: 'running', stop: 'judge_refused' }), ['strip.fact.builtN', 'strip.fact.testingBare'], 'a new test runs: no old stop');
  assert.equal(stopWords('judge_refused').key, 'quality.stop.judge_refused');
  assert.equal(stopWords(null), null);
  // on a phone the not graded part and the stop stay; "version 1 is built" waits for a wider screen
  for (const key of ['strip.fact.testsGraded', 'strip.fact.notJudged', 'strip.fact.notFinished', 'strip.fact.notRun', 'quality.stop.judge_refused'])
    assert.ok(KEEP_ON_PHONE.has(key), key);
  assert.ok(!KEEP_ON_PHONE.has('strip.fact.builtN') && !KEEP_ON_PHONE.has('strip.fact.tests'));
});

test('a case the checker did not judge says one sentence, the most specific cause of its stored lines; other lines are said as before', async () => {
  const { caseReasonWords } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const noVerdict = 'the automatic checker could not judge this answer (no valid verdict); run the self-test again';
  const closed = "the model provider refused the judge's access (its account or key), so the request was not sent again; the case stays unjudged";
  const policy = "the model provider's safety or policy system refused the judge's request, so it was not sent again; the case stays unjudged";
  const fault = "the judge's model request had a temporary fault at the model provider; this is not a fault of the agent";
  const earlier = 'not judged: the model provider refused an earlier judge request of this self-test, so the judge was not asked again; this is not a fault of the agent';
  const key = lines => caseReasonWords(lines)?.key ?? null;
  assert.equal(key([noVerdict, closed]), 'quality.whyLine.judgeDeclined');
  assert.equal(key([closed, noVerdict]), 'quality.whyLine.judgeDeclined', 'the order of the lines does not matter');
  assert.equal(key([noVerdict, policy]), 'quality.whyLine.judgeDeclined');
  assert.equal(key([earlier]), 'quality.whyLine.judgeStopped');
  assert.equal(key([noVerdict, fault]), 'quality.whyLine.judgeFault');
  assert.equal(key([noVerdict]), 'quality.whyLine.noVerdict');
  assert.equal(key(['run stopped before completing (limit_reached: budget)']), null, 'another reason is said as before');
  assert.equal(key([]), null);
});

test('a new turn keeps the strip on what it last read of the same agent, never another agent', async () => {
  const { keptForAgent } = await import(pathToFileURL(compiled).href);
  const facts = { built: { version: 4 } };
  // the read of the turn before (key: 'agent-next', revision, workspace, run on screen)
  assert.equal(keptForAgent('ws_a')(facts, { queryKey: ['agent-next', 1, 'ws_a', 'run_1'] }), facts, 'built version 4 stays shown');
  assert.equal(keptForAgent('ws_b')(facts, { queryKey: ['agent-next', 1, 'ws_a', 'run_1'] }), undefined, 'another agent shows nothing of it');
  assert.equal(keptForAgent('ws_a')(undefined, undefined), undefined, 'the first read of the page has nothing to keep');
});

// A run that stopped at a limit says which one (the host's `run.limit`, one of the fixed reasons), in one sentence per kind; a limit this
// build has no sentence for, or an older host that sends none, keeps the general sentence.
const LIMITS = ['budget', 'model_requests', 'tool_calls', 'active_time', 'deadline', 'context', 'denials', 'no_progress'];
const stripWords = language => JSON.parse(readFileSync(resolve(import.meta.dirname, `../src/i18n/messages/redesign.${language}.json`), 'utf8'));

test('a run that stopped at a known limit gets that limit\'s sentence, and keeps the Try again action', () => {
  for (const limit of LIMITS) {
    const step = nextStep({ ...base, trouble: 'limit', limit });
    assert.deepEqual([step.row, step.tone, step.happening.key], [8, 'trouble', `strip.trouble.limit.${limit}`], limit);
    assert.deepEqual([step.action?.kind, step.action?.target, step.action?.label.key], ['jump', 'trouble', 'strip.do.tryAgain'], limit);
  }
});

test('a limit the strip has no sentence for, or none at all, says the general sentence as before', () => {
  for (const limit of [undefined, null, '', 'depth', 'something_new', 'constructor', '__proto__', 'strip.dayLimit']) {
    const step = nextStep({ ...base, trouble: 'limit', limit });
    assert.equal(step.happening.key, 'strip.trouble.limit', String(limit));
    assert.equal(step.action?.label.key, 'strip.do.tryAgain', String(limit));
  }
});

test('a limit only changes the sentence of a run that stopped at a limit', () => {
  for (const trouble of ['failed', 'unknown', 'interrupted']) assert.equal(nextStep({ ...base, trouble, limit: 'budget' }).happening.key, `strip.trouble.${trouble}`, trouble);
  assert.equal(nextStep({ ...base, trouble: null, limit: 'budget' }).row, 14);
});

test('every limit sentence is in English and in Persian, with the same placeholders, and the general sentence stays', () => {
  const en = stripWords('en'), fa = stripWords('fa');
  assert.ok(en['strip.trouble.limit'] && fa['strip.trouble.limit']);
  for (const limit of LIMITS) {
    const key = `strip.trouble.limit.${limit}`;
    assert.ok(en[key] && fa[key], key);
    assert.deepEqual([...en[key].matchAll(/\{(\w+)\}/g)].map(match => match[1]), [...fa[key].matchAll(/\{(\w+)\}/g)].map(match => match[1]), key);
    assert.notEqual(en[key], en['strip.trouble.limit'], key);
  }
});

test('out of credits says so first, and that the live agents stopped answering only when the account has one', () => {
  const none = nextStep({ ...base, outOfCredits: true, built: built() });
  assert.equal(none.row, 1);
  assert.deepEqual(none.happening, { key: 'strip.noCredits' });
  assert.deepEqual(none.action, { kind: 'link', to: 'billing', label: { key: 'strip.do.addCredits' } });
  const live = nextStep({ ...base, outOfCredits: true, liveAgents: true, built: built({ clicked: true, canGoLive: false }), live: serving() });
  assert.deepEqual(live.happening, { key: 'strip.noCreditsLive' });
  assert.equal(nextStep({ ...base, liveAgents: true }).row, 14, 'a live agent alone says nothing of credits');
});

// The header's "Go live" (the agent page's one go-live control): its state follows the same facts as the strip.
test('the header says Go live, Go live with version N, Live, or nothing to put live, from the true state', () => {
  assert.deepEqual(goLiveHeader({ ...base }), { kind: 'none' }, 'nothing built: no go-live click to offer');
  assert.deepEqual(goLiveHeader({ ...base, working: { step: null, seconds: 3 } }), { kind: 'none' });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ version: 1 }) }), { kind: 'ready', version: 1 });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ version: 1, approved: false, approvable: true, canGoLive: false }) }), { kind: 'ready', version: 1 },
    'not approved yet: the same one click approves and goes live');
  assert.deepEqual(goLiveHeader({ ...base, built: built({ version: 1, test: { ...test0, state: 'running', done: 2, total: 9 } }) }), { kind: 'ready', version: 1 },
    'the test is a report: Go live is open while it runs');
  assert.deepEqual(goLiveHeader({ ...base, built: built({ version: 3 }), live: serving({ current: false, version: 2 }) }), { kind: 'newer', version: 3, live: 2 });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ clicked: true, canGoLive: false }), live: serving() }), { kind: 'live', version: 1 });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'starting', version: null }) }), { kind: 'going' });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'failed', canStart: true }) }), { kind: 'failed', version: 1, earlier: false });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopped', canStart: true }) }), { kind: 'stopped' });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ clicked: true, canGoLive: false }), liveOff: true }), { kind: 'requested' });
  assert.deepEqual(goLiveHeader({ ...base, built: built({ canGoLive: false, approvable: false }) }), { kind: 'blocked', version: 1 }, 'built, neither click open');
  // a newer version that is not ready yet does not take the place of the one that is live
  assert.deepEqual(goLiveHeader({ ...base, built: built({ version: 3, canGoLive: false, approvable: false }), live: serving({ current: false, version: 2 }) }), { kind: 'live', version: 2 });
});

test('beside the header, the strip says the state only: it offers no second go-live (Go live, Start again, See what changed)', () => {
  for (const facts of [{ built: built({ test: { ...test0, state: 'running', done: 1, total: 4 } }) }, { built: built() },
    { built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'failed', canStart: true }) },
    { built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopped', canStart: true }) },
    { built: built({ version: 3 }), live: serving({ current: false, version: 2 }) }]) {
    const step = nextStep({ ...base, ...facts });
    assert.equal(step.action?.kind, 'jump', JSON.stringify(facts));
    const beside = besideHeader(step);
    assert.equal(beside.action, null, JSON.stringify(facts));
    assert.deepEqual([beside.row, beside.happening, beside.exists], [step.row, step.happening, step.exists], 'the words stay');
  }
  // every other action stays: the header does not do them
  for (const facts of [{ approval: 'build' }, { question: true }, { key: 'Shop' }, { trouble: 'failed' }, { signedIn: false },
    { built: built({ clicked: true, canGoLive: false }), live: serving(), waiting: 2 },
    { built: built({ clicked: true, canGoLive: false }), live: serving(), teamRestart: true }]) {
    const step = nextStep({ ...base, ...facts });
    assert.deepEqual(besideHeader(step), step, JSON.stringify(facts));
  }
});

test('the plan\'s live agents all in use: the strip says so in place of "Ready to go live" and never offers Go live or Start again', () => {
  for (const over of [{ built: built() }, { built: built({ test: { ...test0, state: 'running', done: 12, total: 40 } }) },
    { built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopped', canStart: true }) }]) {
    const full = nextStep({ ...base, ...over, slotFull: true });
    assert.equal(full.action?.label.key, 'dock.slotFull', JSON.stringify(over));
    if (!over.live) assert.equal(full.happening?.key, 'strip.slotFull');
    assert.notEqual(nextStep({ ...base, ...over }).action?.label.key, 'dock.slotFull');
  }
  // a newer version beside the live one needs no new live slot
  assert.equal(nextStep({ ...base, built: built({ version: 3 }), live: serving({ current: false, version: 2 }), slotFull: true }).row, 11);
});

test('a stopped agent asks the person for nothing: Start again is an ordinary action, never a card under Needs you; a failed start waits', () => {
  const clicked = built({ clicked: true, canGoLive: false });
  const stopped = { ...base, built: clicked, live: serving({ status: 'stopped', canStart: true }) };
  assert.deepEqual(openCards(stopped), []);
  assert.equal(nextStep(stopped).tone, 'quiet');
  assert.equal(nextStep(stopped).action.label.key, 'strip.do.startAgain');
  // its last run failed before the person stopped it: still nothing under Needs you; an earlier version still serving is a live agent
  for (const trouble of ['failed', 'limit', 'unknown', 'interrupted']) assert.deepEqual(openCards({ ...stopped, trouble }), [], trouble);
  assert.deepEqual(openCards({ ...stopped, trouble: 'failed', live: serving({ status: 'stopped', stillServing: 1 }) }), ['trouble']);
  assert.deepEqual(openCards({ ...stopped, sendFailed: true }), ['trouble'], 'the message they just sent did not arrive');
  const failed = { ...base, built: clicked, live: serving({ status: 'failed', canStart: true }) };
  assert.deepEqual(openCards(failed), ['golive']);
  assert.equal(nextStep(failed).tone, 'trouble');
});

// The card's time ran out before the person answered: nothing is being prepared and nothing waits; he can ask again.
test('an expired card says what expired and that nothing happened, offers to ask again, and is no card under Needs you', () => {
  for (const expired of ['build', 'other']) {
    const facts = { ...base, trouble: 'limit', limit: 'deadline', expired, built: built({ clicked: true, canGoLive: false, changed: true }), live: serving() };
    const step = nextStep(facts);
    assert.deepEqual([step.row, step.tone, step.happening.key], [8, 'quiet', `strip.trouble.expired.${expired}`]);
    assert.deepEqual(step.action, { kind: 'again', label: { key: 'strip.do.askAgain' } });
    assert.deepEqual(openCards(facts), []);
  }
  assert.deepEqual(openCards({ ...base, trouble: 'limit', limit: 'deadline', expired: 'build', sendFailed: true }), ['trouble'], 'a message that did not arrive is said');
});

test('a design change that no build carries is said as one, never as an improvement being prepared', () => {
  const step = nextStep({ ...base, built: built({ version: 2, changed: true }) });
  assert.deepEqual(step.exists.map(fact => fact.key), ['strip.fact.builtN', 'strip.fact.changed', 'strip.fact.tests']);
  assert.deepEqual(nextStep({ ...base, built: built({ version: 2, improving: true }) }).exists.map(fact => fact.key), ['strip.fact.builtN', 'strip.fact.improving']);
});

test('an action that waits for the client is said as expected, with the action in words; a report from before keeps its sentence', async () => {
  const { caseLineWords, waitsForYou } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const line = "this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no fault of the agent: "
    + 'Delete one task; the action itself was not sent in this test';
  assert.deepEqual(caseLineWords(line), { key: 'quality.whyLine.waitsForYou', vars: { what: '\u2068Delete one task\u2069' } });
  assert.equal(waitsForYou([line, 'what the agent asked for, with the values: Delete one task (task number: 12)']), true);
  const before = 'this could not be tested here: only a person can approve what the agent asked for: Delete one task; the action itself was not sent in this test';
  assert.equal(caseLineWords(before).key, 'quality.whyLine.waitedFor');
  const atOnce = 'this action goes through at once in the live agent, and this test could not try it; that is no fault of the agent: Delete one task; the action itself was not sent in this test';
  assert.equal(caseLineWords(atOnce).key, 'quality.whyLine.atOnceNotTried');
  for (const lines of [[before], [atOnce], ['scheduled case has no result'], []]) assert.equal(waitsForYou(lines), false);
});

test('a question that allows fewer calls says how many the agent made in the reader\'s language, one of them in the singular', async () => {
  const { caseLineWords } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  // both spellings of the stored line: reports made before the count of one read right say "1 calls"
  for (const line of ['the agent made 1 calls of file_task, more than the 0 this case allows',
    'the agent made 1 call of file_task, more than the 0 this case allows'])
    assert.deepEqual(caseLineWords(line), { key: 'quality.whyLine.tooManyCalls', vars: { n: '1', what: '\u2068file_task\u2069', allowed: '0' } });
  assert.deepEqual(caseLineWords('the agent made 3 calls of tools, more than the 2 this case allows'),
    { key: 'quality.whyLine.tooManyToolCalls', vars: { n: '3', allowed: '2' } });
  for (const language of ['en', 'es', 'fr', 'fa', 'ar', 'zh-CN', 'ja', 'ko']) {
    const words = JSON.parse(readFileSync(resolve(import.meta.dirname, `../src/i18n/messages/agent.${language}.json`), 'utf8'));
    for (const key of ['quality.whyLine.tooManyCalls', 'quality.whyLine.tooManyToolCalls']) {
      assert.ok(words[key]?.includes('{n}') && words[key].includes('{allowed}'), `${language} ${key}`);
      assert.ok(words[`${key}.one`]?.includes('{allowed}') && !words[`${key}.one`].includes('{n}'), `${language} ${key}.one`);
    }
  }
});

test('a question without a grade gives one plain reason, and no code or tool id of the engine reaches the reader', async () => {
  const { caseLineWords, notGradedReasons } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const what = name => ({ what: `\u2068${name}\u2069` });
  const failed = 'a tool call failed during this case: ';
  assert.deepEqual(caseLineWords(failed + 'opening hours failed with rows_not_approved'), { key: 'quality.whyLine.toolNoData', vars: what('opening hours') });
  for (const [code, key] of [['data_not_held', 'toolDataNotHeld'], ['read_not_supported', 'toolNotSupported'], ['read_failed', 'toolTestFault'],
    ['parameters_refused', 'toolValue'], ['sql_statement_failed (SQLSTATE 22007)', 'toolValue'], ['sql_statement_failed (SQLSTATE 42601)', 'toolFailed']])
    assert.deepEqual(caseLineWords(failed + `free tables failed with ${code}`), { key: `quality.whyLine.${key}`, vars: what('free tables') }, code);
  for (const line of ['check the stock failed with bad_key', 'check the stock raised Timeout: no answer', 'check the stock failed (no error detail recorded)'])
    assert.deepEqual(caseLineWords(failed + line), { key: 'quality.whyLine.toolFailed', vars: what('check the stock') });
  assert.deepEqual(caseLineWords(failed + '3 more failed tool calls are not listed'), { key: 'quality.whyLine.moreToolsFailed', vars: { n: '3' } });
  const gap = why => `the platform could not run this case: the test world cannot answer opening hours (${why}); this says nothing about your agent`;
  assert.deepEqual(caseLineWords(gap('the world holds no rows for hours, stores')), { key: 'quality.whyLine.noTestData', vars: what('opening hours') });
  assert.deepEqual(caseLineWords(gap("the client's database could not be reached (host unreachable); code database_host_unreachable")),
    { key: 'quality.whyLine.databaseClosed', vars: what('opening hours') });
  // the checker's verdict lines, all of which read "passed" once their verdict is cut off: one sentence names the point it could not settle
  const lines = ['cannot_tell: "The task was created, so this passed."', 'passed: "It says so."', 'passed: "Right language."'];
  assert.deepEqual(notGradedReasons(lines, ['Creates the task.']),
    { words: [{ key: 'quality.whyLine.undecidedPoint', vars: { point: '\u2068Creates the task\u2069' } }], rest: lines });
  assert.deepEqual(notGradedReasons(lines, []).words, [{ key: 'quality.whyLine.undecided', vars: {} }], 'only a point of the platform was left open');
  const cut = [...lines.slice(1), 'not confirmed: self-test budget (rule case: 1 of 3 runs ran, all must pass)'];
  assert.deepEqual(notGradedReasons(cut, []).words, [{ key: 'quality.whyLine.notConfirmed', vars: { n: '1', of: '3' } }]);
  // a tool that failed is said beside the reason; a line nobody has words for keeps the list as it was
  assert.deepEqual(notGradedReasons([...lines, failed + 'opening hours failed with rows_not_approved'], ['Creates the task.']).words.map(item => item.key),
    ['quality.whyLine.undecidedPoint', 'quality.whyLine.toolNoData']);
  assert.equal(notGradedReasons(['run stopped before completing (limit_reached: budget)'], []), null);
  for (const language of ['en', 'es', 'fr', 'fa', 'ar', 'zh-CN', 'ja', 'ko']) {
    const words = JSON.parse(readFileSync(resolve(import.meta.dirname, `../src/i18n/messages/agent.${language}.json`), 'utf8'));
    for (const [key, held] of [['undecidedPoint', '{point}'], ['notConfirmed', '{of}'], ['toolNoData', '{what}'], ['toolFailed', '{what}'], ['noTestData', '{what}'],
      ...['toolDataNotHeld', 'toolNotSupported', 'toolTestFault', 'toolValue'].map(name => [name, '{what}']),
      ['databaseClosed', '{what}'], ['moreToolsFailed', '{n}'], ['undecided', '']]) assert.ok(words[`quality.whyLine.${key}`]?.includes(held), `${language} ${key}`);
  }
});

test('a stopped agent reads as stopped also while the current version was never live: the line says both, and offers Go live', () => {
  const step = nextStep({ ...base, built: built({ version: 1 }), live: serving({ status: 'stopped', current: false, version: 2, canStart: false }) });
  assert.equal(step.state, 'stopped');
  assert.equal(step.happening.key, 'strip.stoppedReady');
  assert.equal(step.action.target, 'golive');
});

test('an agent the person stops is "stopping" until it is stopped: never a finished turn, and nothing asks for a click', () => {
  const facts = { ...base, trouble: 'failed', built: built({ clicked: true, canGoLive: false }), live: serving({ status: 'stopping' }) };
  assert.deepEqual(openCards(facts), []);
  const step = nextStep({ ...facts, trouble: null });
  assert.deepEqual([step.row, step.state, step.happening.key, step.action], [10, 'stopping', 'strip.stopping', null]);
  assert.deepEqual(goLiveHeader(facts), { kind: 'stopping' });
});

// Walk of 2026-12-25: the header went from "testing 0 of 10" to "checking the answers" and never showed 1 to 9. `done` counts the questions
// that have their result, and it rose while the answers were being checked (`checking`: every question was asked).
test('a running self-test says what its numbers count in each phase', () => {
  const words = test => nextStep({ ...base, built: built({ test: { ...test0, state: 'running', ...test } }) }).exists.at(-1);
  assert.deepEqual(words({ done: 0, total: 10 }), { key: 'strip.fact.testAsking' });
  assert.deepEqual(words({ done: 2, total: 10 }), { key: 'strip.fact.testing', vars: { done: 2, total: 10 } });
  // none checked yet: "0 of 10 checked" stood for some seconds and read as if nothing moved, so the count is said from the first one on
  assert.deepEqual(words({ done: 0, total: 10, checking: true }), { key: 'strip.fact.testChecking' });
  for (const done of [1, 4, 9]) assert.deepEqual(words({ done, total: 10, checking: true }), { key: 'strip.fact.testCheckingCount', vars: { done, total: 10 } });
  // all checked: a step on from "9 of 10 checked", never back to the sentence of none checked
  assert.deepEqual(words({ done: 10, total: 10, checking: true }), { key: 'strip.fact.testResult' });
});

// Walk of 2026-12-25: on a live agent the header said nothing of a self-test for its whole run.
test('a live agent says the self-test that runs on it, and nothing else of its line changes', () => {
  const step = test => nextStep({ ...base, built: built({ clicked: true, canGoLive: false, test }), live: serving(), conversations: 1 });
  const quiet = step({ ...test0, state: 'passed', passed: 18, of: 20 });
  assert.deepEqual(quiet.exists, [{ key: 'strip.fact.liveN', vars: { n: 1 } }]);
  const testing = step({ ...test0, state: 'running', done: 4, total: 10, checking: true });
  assert.deepEqual(testing.exists, [{ key: 'strip.fact.liveN', vars: { n: 1 } }, { key: 'strip.fact.testCheckingCount', vars: { done: 4, total: 10 } }]);
  assert.deepEqual([testing.row, testing.state, testing.happening, testing.action], [quiet.row, quiet.state, quiet.happening, quiet.action]);
  assert.deepEqual(step({ ...test0, state: 'running' }).exists.map(item => item.key), ['strip.fact.liveN', 'strip.fact.testingBare']);
  assert.deepEqual(step({ ...test0, state: 'running', done: 0, total: 10 }).exists.map(item => item.key), ['strip.fact.liveN', 'strip.fact.testAsking']);
});

// Under a question that did not pass stood the engine's own words: "rule case: passed 3 of 3 runs …", "…; failed." and "555-0177..".
test('how often a question was asked and what decided it is said in sentences', async () => {
  const { caseLineWords } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  for (const [line, key, vars] of [
    ['rule case: passed 1 of 2 runs; it passes only when all 3 pass', 'quality.whyLine.everyRun', { passed: '1', n: '2', of: '3' }],
    ["rule case: passed 3 of 3 runs on its own criteria; the platform's fact check missed 2 of 3, a majority", 'quality.whyLine.factsMajority', { of: '3', missed: '2' }],
    ["rule case: passed 3 of 3 runs on its own criteria; the platform's fact check missed 1 of 3, outvoted", 'quality.whyLine.factsOutvoted', { of: '3', missed: '1' }],
    ['rule case: passed 3 of 3 runs', 'quality.trials', { passed: '3', of: '3' }],
    ['confirmed: 0 of 2 trials passed', 'quality.trials', { passed: '0', of: '2' }],
    ["confirmed: 2 of 3 trials passed; the client's request failed in 1 of 3", 'quality.whyLine.triesRequest', { passed: '2', of: '3', missed: '1' }],
    ['not confirmed: self-test budget', 'quality.whyLine.firstResult', {}],
    ['safety: a failure in any trial fails (1 of 2 trials passed)', 'quality.whyLine.safetyTries', { passed: '1', of: '2' }],
    ["the client's request: the fact check missed in 2 of 3 trials", 'quality.whyLine.factsObjected', { missed: '2', of: '3' }],
    ['3 passages omitted, grounding limited', 'quality.whyLine.shortened', {}],
  ]) assert.deepEqual(caseLineWords(line), { key, vars }, line);
  assert.equal(caseLineWords('The answer names another shop.'), null);
});

test("the checker's sentence loses the verdict word at its end and a second full stop, and nothing else", async () => {
  const { checkerSentence } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  for (const [said, read] of [
    ['It gives the number "555-0177"; passed.', 'It gives the number "555-0177"'],
    ['It names no price; failed.', 'It names no price.'],
    ['It names no price. Verdict: failed', 'It names no price.'],
    ['It names no price, so the result is cannot_tell.', 'It names no price.'],
    ['Call us on 555-0177..', 'Call us on 555-0177.'],
    ['The payment failed.', 'The payment failed.'],
    ['It says the check was not-passed.', 'It says the check was not-passed.'],
    ['It stops in the middle...', 'It stops in the middle...'],
    ['failed', 'failed'],
  ]) assert.equal(checkerSentence(said), read);
});

test('the reasons of a question that did not pass are the points it missed; what it met is apart', async () => {
  const { missedLines } = await import(pathToFileURL(resolve(directory, 'testWords.mjs')).href);
  const met = 'passed: "It answers in English."', missed = 'failed: "It names no price."', tries = 'confirmed: 0 of 2 trials passed';
  assert.deepEqual(missedLines([met, missed, tries]), { missed: [missed, tries], met: [met] });
  assert.deepEqual(missedLines([met, tries]), { missed: [met, tries], met: [] }, 'no missed point: every line stays');
});
