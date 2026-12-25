import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import { withParts } from './ui/withParts';
import '../chat/bidi.css';
import './ClientRequestLines.css';

/** a request in the client's own words that a self-test case did not pass. Review 1 (M2): the quote is where the case came
 * from and the question is our reading of it, so both are shown and the reading is named as ours; what happened is said per case
 * (did not pass, could not tell, could not run, not graded), never "your words are not met" for a case that was not judged. */
export type ClientRequestItem = {
  readonly id: string;
  readonly quote?: string | null;
  readonly question: string;
  readonly outcome?: 'failed' | 'undecided' | 'untested' | 'not_graded';
  /** the check that held it back, and whether it is the check of the request itself (a test from before  is decided
   * by every check it has, so its failing one may be another). */
  readonly criterion?: string | null;
  readonly requestOwn?: boolean;
};

/** A check's own text often quotes the client's words already: it is then shown as written, without a second pair of quote marks. */
const hasQuoteMarks = /["“”«»「」『』]/;

/** What leads to the check: the one of the request itself says it was checked, and "not met" only for an answer that did not pass it
 * (never "The check of your request itself: The answer does …", which read as if it had). */
const criterionKey = (item: ClientRequestItem): MessageKey => !item.requestOwn ? 'request.criterion.other'
  : (item.outcome ?? 'failed') === 'failed' ? 'request.criterion.own' : 'request.criterion.ownOpen';

const outcomeKey: Record<NonNullable<ClientRequestItem['outcome']>, MessageKey> = {
  failed: 'request.outcome.failed', undecided: 'request.outcome.undecided', untested: 'request.outcome.untested',
  not_graded: 'request.outcome.notGraded',
};

/** `couldNotRun`: how many questions of the test could not run in all; the ones that are no request of the client stand on the Tests page. */
export function ClientRequestLines({ items, accepted, className, couldNotRun = 0 }: { items: readonly ClientRequestItem[]; accepted: boolean; className: string; couldNotRun?: number }) {
  const t = useText();
  const number = useNumber();
  if (items.length === 0) return null;
  // a request the test world could not run is nothing the agent did wrong: never in the list of what to improve, but under the Tests page's own heading and sentence for it
  const open = items.filter(item => item.outcome !== 'untested');
  const untested = items.filter(item => item.outcome === 'untested');
  // The quote marks belong to the sentence's own direction; the client's words are set apart inside them, so a Latin quote in a Persian
  // sentence (or the other way round) keeps its marks on the right sides.
  const said = (text: string) => <q><bdi>{text}</bdi></q>;
  const read = (item: ClientRequestItem) => item.quote ? withParts(t('request.read'), { quote: said(item.quote), question: said(item.question) })
    : withParts(t('request.readNoQuote'), { question: said(item.question) });
  return <>{open.length > 0 && <ul className={className} aria-label="Your own requests not shown to work">{open.map(item =>
    <li key={item.id}>
      {read(item)}{' '}
      {t(outcomeKey[item.outcome ?? 'failed'])}
      {/* the check is the platform's or the writer's sentence, often in another language than the page: its own line, its own direction */}
      {item.criterion && <>{' '}{withParts(t(criterionKey(item)), { criterion: hasQuoteMarks.test(item.criterion)
        ? <span className="request-check bidi-auto" dir="auto">{item.criterion}</span>
        : <q className="request-check bidi-auto" dir="auto">{item.criterion}</q> })}</>}{accepted && <>{' '}{t('request.accepted')}</>}
    </li>)}</ul>}
    {untested.length > 0 && <div className={className}>
      <p><strong>{t('quality.untested.title')}</strong></p>
      <p>{t('quality.untested.say')}</p>
      <ul aria-label="Your own requests the test could not run">{untested.map(item => <li key={item.id}>{read(item)}</li>)}</ul>
      {couldNotRun > untested.length && <p>{t('quality.untested.more', { n: number(couldNotRun - untested.length) })}</p>}</div>}</>;
}
