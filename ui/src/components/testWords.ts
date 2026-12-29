/** Why a finished self-test graded none of its answers, and the words each place says it with. The one place that chooses them: the
 * header, the Tests panel's cards, its notice, the dock, and Advanced (Checks and Tests) all ask here, so one state reads one way.
 * No imports, so the header's own decision (nextStep.ts) and its node test can use it.
 *
 * From each case's stored reason (the host's report, never the designer's words): `could_not_run` when the test world could not run
 * any of them, `stopped` when a limit or a payment stop ended cases before their verdict, `no_verdict` when the questions were answered
 * and the automatic checker could not judge them. */
export type Ungraded = 'could_not_run' | 'stopped' | 'no_verdict';

export type TestCounts = {
  passed: number | null; of: number | null;
  /** answers that failed; null or absent (an older host): every case that did not pass reads as graded, as before */
  failed?: number | null;
  /** the cases the test world could not run (the report's `untested`) */
  untested?: number | null;
  /** the cases stopped before their verdict (`totals.incomplete`) */
  stopped?: number | null;
  /** the host's own reading, when it sends one (the review card's `test.ungraded`): it wins */
  ungraded?: Ungraded | null;
};

/** Why nothing was graded, or null when the test graded at least one answer (or there is nothing to read). */
export function ungradedOf(counts: TestCounts): Ungraded | null {
  if (counts.ungraded) return counts.ungraded;
  const { passed, of, failed } = counts;
  if (of === null || of <= 0 || passed === null || failed === null || failed === undefined || passed + failed > 0) return null;
  if ((counts.untested ?? 0) >= of) return 'could_not_run';
  return (counts.stopped ?? 0) > 0 ? 'stopped' : 'no_verdict';
}

type Words = { key: string; vars: Record<string, number> };

/** The questions of a finished test that got no verdict, each by its own reason, one word for each reason wherever a page says it: a
 * question that ran and got none is "not graded", one the test could not run "could not run". Nothing for a reason no question has. */
export function restWords(notGraded: number, couldNotRun: number): Words[] {
  return [...(notGraded > 0 ? [{ key: 'quality.count.notGraded', vars: { n: notGraded } }] : []),
    ...(couldNotRun > 0 ? [{ key: 'quality.untested.count', vars: { n: couldNotRun } }] : [])];
}

/** `fact`: the header's short fact; `dock`: the dock's line; `card`: the Tests panel's sentence (with what can be done); `notice`: the
 * line under the conversation when the self-test has just finished. */
export type Place = 'fact' | 'dock' | 'card' | 'notice';

const KEYS: Record<Ungraded, Record<Place, string>> = {
  could_not_run: { fact: 'strip.fact.notRun', dock: 'dock.done.notRun', card: 'review.built.notRun', notice: 'studio.selfTestDoneNotRun' },
  stopped: { fact: 'strip.fact.notFinished', dock: 'dock.done.notFinished', card: 'review.built.notFinished', notice: 'studio.selfTestDoneStopped' },
  no_verdict: { fact: 'strip.fact.notJudged', dock: 'dock.done.notJudged', card: 'review.built.notJudged', notice: 'studio.selfTestDoneNotJudged' },
};

/** The words of a test that graded nothing, at `place`, for its `of` questions. */
export function ungradedWords(why: Ungraded, of: number, place: Place): Words {
  // the older sentences name the count `of` (and `n` for those not graded); the new ones `n`, so a count of one reads in the singular
  return { key: KEYS[why][place], vars: { of, n: of } };
}

/** The stops whose reason the header and the Tests panel's notice say where the person looks (the Quality tab says every one): the
 * report's `incomplete_reason`, one sentence each, the same one the Quality tab shows after "Stopped early:". */
const STOPS: Record<string, string> = { judge_refused: 'quality.stop.judge_refused' };

/** The sentence of a self-test's stop reason, or null when it has none to say here. */
export function stopWords(reason: string | null | undefined): { key: string; vars: Record<string, number> } | null {
  return reason && STOPS[reason] ? { key: STOPS[reason], vars: {} } : null;
}

/** The header's facts that say what was not graded, or why: on a phone, where the other facts wait for a wider screen, these stay,
 * so "4 of 4 graded tests passed" never reads as a clean pass without its "· 13 not graded" (the fact's own `tail`). */
export const KEEP_ON_PHONE: ReadonlySet<string> = new Set(['strip.fact.testsGraded', 'strip.fact.notJudged', 'strip.fact.notFinished',
  'strip.fact.notRun', ...Object.values(STOPS)]);

/** The engine's own lines under "Why it was not graded" that are its internal words (capabilities/quality/grading.py,
 * hosts/quality_starter.py, capabilities/quality/reporting.py), each as one plain sentence; any other line is said as before. */
const CASE_LINES: Record<string, string> = {
  'answer or criteria requires an independent judge': 'quality.whyLine.noChecker',
  'evaluation was closed before this attempt started': 'quality.whyLine.closed',
  'scheduled case has no result': 'quality.whyLine.notAsked',
  // a question that never reached the agent (hosts/quality_evidence.py DOCUMENTS_CHANGED_LINE, NOT_PREPARED_LINE), and the words of reports made before
  'the platform could not run this case: a document of its test data was replaced or removed after the test started, so the question was not asked; this says nothing about your agent':
    'quality.whyLine.documentChanged',
  'the platform could not run this case: its test data could not be prepared, so the question was not asked; this says nothing about your agent': 'quality.whyLine.notPrepared',
  'evaluation test world was never ready; this was its one rerun, so the case has no result': 'quality.whyLine.notPrepared',
  'evaluation run was interrupted before its attempt was recorded; this was its one rerun, so the case has no result': 'quality.whyLine.interrupted',
  'the agent did not ask for the approval this question expects': 'quality.whyLine.noApproval',
  // the words of reports made before the plain sentences
  'approval_requested event absent': 'quality.whyLine.noApproval',
  'run stopped before completing (waiting_approval)': 'quality.whyLine.waited',
};
/** hosts/quality_evidence.py `with_waited_line`: the tool the agent asked for, which no test can approve or send; the values stand on
 * the next line (capabilities/quality/grading.py `asked_values`), which only this page shows. */
const WAITED_LINE = /^this could not be tested here: only a person can approve what the agent asked for: (.+); the action itself was not sent in this test$/s;
/** The same for an action that waits for the client's confirmation wherever the agent runs: expected, never a fault of the agent. */
const WAITS_FOR_YOU_LINE = /^this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no fault of the agent: (.+); the action itself was not sent in this test$/s;
const AT_ONCE_LINE = /^this action goes through at once in the live agent, and this test could not try it; that is no fault of the agent: (.+); the action itself was not sent in this test$/s;
const ASKED_LINE = /^what the agent asked for, with the values: (.+)$/s;
/** capabilities/quality/trace.py: more calls than the question allows. Reports made before the count of one read right say "1 calls". */
const TOO_MANY_LINE = /^the agent made (\d+) calls? of (.+), more than the (\d+) this case allows$/s;

/** hosts/quality_evidence.py `failed_tool_lines`, the tool already in words (hosts/case_words.py): what failed, never the code; the line as
 * the engine wrote it stands in the technical details. */
const FAILED_TOOL_LINE = /^a tool call failed during this case: (.+?) (?:failed with (.+)|raised .+|failed \(.+\))$/s;
/** adapters/sql: why a lookup of the test got no rows. `rows_not_approved` was every such failure of an older test. */
const READ_FAILURES: Record<string, string> = { rows_not_approved: 'quality.whyLine.toolNoData', data_not_held: 'quality.whyLine.toolDataNotHeld',
  read_not_supported: 'quality.whyLine.toolNotSupported', read_failed: 'quality.whyLine.toolTestFault' };
/** The lookup refused a value: its declared type, or the database's own class of bad values (SQLSTATE 22). */
const BAD_VALUE_CODE = /^(?:parameters_refused|sql_statement_failed \(SQLSTATE 22[0-9A-Z]{3}\))$/;
const MORE_FAILED_LINE = /^a tool call failed during this case: (\d+) more failed tool calls? (?:is|are) not listed$/;
/** hosts/quality_evidence.py WORLD_GAP: the test's own data holds nothing for it, or (with a code) the client's database was closed. */
const GAP_LINE = /^the platform could not run this case: the test world cannot answer (.+?) \((.+)\); this says nothing about your agent$/s;
/** hosts/quality_evidence.py REAL_DATABASE_LINE: this question read the client's own database. */
const OWN_DATABASE_LINE = /^this case read the client's real database, read only, through (.+)$/s;
/** capabilities/quality/trials.py: a question asked several times whose test ended before every run. */
const NOT_CONFIRMED_LINE = /^not confirmed: .+ \(rule case: (\d+) of (\d+) runs ran, all must pass\)$/s;

/** capabilities/quality/trials.py: how often a question was asked and what decided it. */
const EVERY_RUN_LINE = /^rule case: passed (\d+) of (\d+) runs; it passes only when all (\d+) pass$/;
const EVERY_RUN_FACTS_LINE = /^rule case: passed \d+ of (\d+) runs on its own criteria; the platform's fact check missed (\d+) of \d+, (a majority|outvoted)$/;
const TRIES_LINE = /^(?:confirmed: (\d+) of (\d+) trials passed|rule case: passed (\d+) of (\d+) runs)(?:; the client's request failed in (\d+) of \d+)?$/;
const FIRST_RESULT_LINE = /^not confirmed: .+$/s;
const SAFETY_TRIES_LINE = /^safety: a failure in any trial fails \((\d+) of (\d+) trials passed\)$/;
const FACTS_LINE = /^the client's request: the fact check missed in (\d+) of (\d+) trials$/;
const CUT_LINE = /^\d+ .+, grounding limited$/;

function triesWords(line: string): { key: string; vars: Record<string, string> } | null {
  const every = EVERY_RUN_LINE.exec(line);
  if (every) return { key: 'quality.whyLine.everyRun', vars: { passed: every[1], n: every[2], of: every[3] } };
  const facts = EVERY_RUN_FACTS_LINE.exec(line);
  if (facts) return { key: facts[3] === 'outvoted' ? 'quality.whyLine.factsOutvoted' : 'quality.whyLine.factsMajority', vars: { of: facts[1], missed: facts[2] } };
  const tries = TRIES_LINE.exec(line);
  if (tries) {
    const vars = { passed: tries[1] ?? tries[3], of: tries[2] ?? tries[4] };
    return tries[5] ? { key: 'quality.whyLine.triesRequest', vars: { ...vars, missed: tries[5] } } : { key: 'quality.trials', vars };
  }
  const safety = SAFETY_TRIES_LINE.exec(line);
  if (safety) return { key: 'quality.whyLine.safetyTries', vars: { passed: safety[1], of: safety[2] } };
  const objected = FACTS_LINE.exec(line);
  if (objected) return { key: 'quality.whyLine.factsObjected', vars: { missed: objected[1], of: objected[2] } };
  if (FIRST_RESULT_LINE.test(line)) return { key: 'quality.whyLine.firstResult', vars: {} };
  return CUT_LINE.test(line) ? { key: 'quality.whyLine.shortened', vars: {} } : null;
}

/** The checker's sentence as a person reads it. It is told to end each reason on its verdict, so many end in "; passed." or "; failed.":
 * the page says the verdict itself. And a quoted sentence with its own full stop is not given a second one. */
export function checkerSentence(text: string): string {
  const said = text.trim().replace(/(?:\s*[;.]\s*(?:(?:so|thus|hence|therefore),?\s+)?|\s+[–—-]\s+|,\s*(?:so|thus|hence|therefore),?\s+)(?:(?:the\s+)?(?:verdict|result)(?:\s+is|:)?\s+)?(?:passed|failed|cannot[_ ]tell|unverified)\s*[.!]?$/i, '')
    .replace(/([^.])\.\.$/, '$1.');
  if (said === '') return text.trim();
  return /[\p{L}\p{N})%]$/u.test(said) && said !== text.trim() ? `${said}.` : said;
}

/** The plain sentence of one stored reason line of a case, or null when the line is not one of the engine's internal words. */
export function caseLineWords(line: string): { key: string; vars: Record<string, string> } | null {
  const waits = WAITS_FOR_YOU_LINE.exec(line.trim());
  if (waits) return { key: 'quality.whyLine.waitsForYou', vars: { what: `\u2068${waits[1]}\u2069` } };
  const atOnce = AT_ONCE_LINE.exec(line.trim());
  if (atOnce) return { key: 'quality.whyLine.atOnceNotTried', vars: { what: `\u2068${atOnce[1]}\u2069` } };
  const waited = WAITED_LINE.exec(line.trim());
  // isolated (FSI, PDI), so a tool's name and its values keep their own order inside a right-to-left sentence
  if (waited) return { key: 'quality.whyLine.waitedFor', vars: { what: `\u2068${waited[1]}\u2069` } };
  const asked = ASKED_LINE.exec(line.trim());
  if (asked) return { key: 'quality.whyLine.askedValues', vars: { what: `\u2068${asked[1]}\u2069` } };
  const tooMany = TOO_MANY_LINE.exec(line.trim());
  // `tools`: the question limits all of the agent's calls together (no tool of its own is named)
  if (tooMany) return tooMany[2] === 'tools' ? { key: 'quality.whyLine.tooManyToolCalls', vars: { n: tooMany[1], allowed: tooMany[3] } }
    : { key: 'quality.whyLine.tooManyCalls', vars: { n: tooMany[1], what: `\u2068${tooMany[2]}\u2069`, allowed: tooMany[3] } };
  const more = MORE_FAILED_LINE.exec(line.trim());
  if (more) return { key: 'quality.whyLine.moreToolsFailed', vars: { n: more[1] } };
  const broken = FAILED_TOOL_LINE.exec(line.trim());
  if (broken) return { key: BAD_VALUE_CODE.test(broken[2] ?? '') ? 'quality.whyLine.toolValue' : READ_FAILURES[broken[2] ?? ''] ?? 'quality.whyLine.toolFailed', vars: { what: `\u2068${broken[1]}\u2069` } };
  const gap = GAP_LINE.exec(line.trim());
  if (gap) return { key: /; code \w+$/.test(gap[2]) ? 'quality.whyLine.databaseClosed' : 'quality.whyLine.noTestData', vars: { what: `\u2068${gap[1]}\u2069` } };
  const own = OWN_DATABASE_LINE.exec(line.trim());
  if (own) return { key: 'quality.whyLine.ownDatabase', vars: { what: `\u2068${own[1]}\u2069` } };
  const cut = NOT_CONFIRMED_LINE.exec(line.trim());
  if (cut) return { key: 'quality.whyLine.notConfirmed', vars: { n: cut[1], of: cut[2] } };
  return CASE_LINES[line.trim()] ? { key: CASE_LINES[line.trim()], vars: {} } : triesWords(line.trim());
}

/** The reason lines of a question that did not pass: the points the answer missed and what else happened stay, and the points it met are
 * apart (`met`), so the list says why it did not pass. When no line is a missed point (another try decided it), every line stays. */
export function missedLines(lines: readonly string[]): { missed: readonly string[]; met: string[] } {
  const verdict = (line: string) => /^(passed|failed|cannot_tell|unverified): "/.exec(line.trim())?.[1];
  return lines.some(line => { const found = verdict(line); return found !== undefined && found !== 'passed'; })
    ? { missed: lines.filter(line => verdict(line) !== 'passed'), met: lines.filter(line => verdict(line) === 'passed') } : { missed: lines, met: [] };
}

/** Why a question whose answer the checker did read has no grade: one plain sentence, then what else happened, and the lines left for the
 * technical details. The checker writes one line per point, most of them "passed", so the list of them never says what held the question
 * back: that is the first point it could settle neither way (`undecided`, the host's reading). Null when the checker read no answer. */
export function notGradedReasons(lines: readonly string[], undecided: readonly string[]):
  { words: { key: string; vars: Record<string, string> }[]; rest: string[] } | null {
  const verdicts = lines.filter(line => /^(?:passed|failed|cannot_tell|unverified): "/.test(line.trim()));
  if (verdicts.length === 0) return null;
  const others = lines.filter(line => !verdicts.includes(line)).map(line => ({ line, own: OWN_DATABASE_LINE.test(line.trim()) ? null : caseLineWords(line) }));
  const said = others.flatMap(item => item.own ? [item.own] : []);
  const open = verdicts.some(line => /^(?:cannot_tell|unverified)/.test(line.trim()));
  const first = undecided.length > 0 ? [{ key: 'quality.whyLine.undecidedPoint', vars: { point: `\u2068${undecided[0].trim().replace(/[.。]+$/, '')}\u2069` } }]
    : open || said.length === 0 ? [{ key: 'quality.whyLine.undecided', vars: {} }] : [];
  return { words: [...first, ...said], rest: [...verdicts, ...others.flatMap(item => item.own ? [] : [item.line])] };
}

/** Whether a case went ungraded only because its action waits for the client's confirmation: expected, and no fault of the agent. */
export function waitsForYou(lines: readonly string[]): boolean { return lines.some(line => WAITS_FOR_YOU_LINE.test(line.trim())); }

/** The checker's own reasons for a case it did not judge (capabilities/quality/grading.py NO_JUDGE_VERDICT, JUDGE_PROVIDER_FAULT,
 * JUDGE_PROVIDER_REFUSED, JUDGE_PROVIDER_CLOSED, JUDGE_STOPPED; a later case carries the last as "not judged: ..."), with how specific
 * each is: a case stores "no valid verdict" and then the provider's answer, and only the most specific one is said. A provider that
 * declined is said without the operator's detail (a policy system, an account or a key). */
const JUDGE_LINES: Record<string, readonly [string, number]> = {
  'the automatic checker could not judge this answer (no valid verdict); run the self-test again': ['quality.whyLine.noVerdict', 1],
  "the judge's model request had a temporary fault at the model provider; this is not a fault of the agent": ['quality.whyLine.judgeFault', 2],
  'the model provider refused an earlier judge request of this self-test, so the judge was not asked again; this is not a fault of the agent':
    ['quality.whyLine.judgeStopped', 3],
  "the model provider's safety or policy system refused the judge's request, so it was not sent again; the case stays unjudged":
    ['quality.whyLine.judgeDeclined', 4],
  "the model provider refused the judge's access (its account or key), so the request was not sent again; the case stays unjudged":
    ['quality.whyLine.judgeDeclined', 4],
};

/** One plain sentence for a case the checker did not judge, from all its stored lines (the most specific wins), or null when none of
 * its lines is the checker's own, so the lines are said one by one as before. */
export function caseReasonWords(lines: readonly string[]): { key: string; vars: Record<string, number> } | null {
  let best: readonly [string, number] | null = null;
  for (const line of lines) {
    const hit = JUDGE_LINES[line.trim().replace(/^not judged: /, '')];
    if (hit && (best === null || hit[1] > best[1])) best = hit;
  }
  return best ? { key: best[0], vars: {} } : null;
}
