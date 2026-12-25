import { useText } from '../i18n';
import { withParts } from './ui/withParts';

/** every self-test case written from the client's own words, met or not, with the client's sentence its request check tests,
 * so a person sees what was tested; when none was written the card says so instead of "every one passed". `null`: not read. */
/** `graded` false: no verdict (not graded, could not tell, could not run); the line says "not graded", or "could not run" (`could_not_run`), never "not met". */
export type RequestTestItem = { readonly id: string; readonly question: string; readonly sentence?: string | null; readonly met: boolean;
  readonly graded?: boolean;
  readonly could_not_run?: boolean;
  /** the question this check belongs to did not pass, or was not graded, for another reason: "met" alone would read as passed */
  readonly open?: boolean };

export function RequestTestLines({ tests, className }: { tests: readonly RequestTestItem[] | null | undefined; className: string }) {
  const t = useText();
  if (tests == null) return null;
  if (tests.length === 0) return <p className={className}>{t('request.tests.none')}</p>;
  const said = (text: string) => <q><bdi>{text}</bdi></q>;
  return <div className={className}>
    <p>{t('request.tests.title', { count: tests.length })}</p>
    <ul aria-label="Tests written from your own words">{tests.map(item =>
      <li key={item.id}>{withParts(t(item.met ? (item.open ? 'request.tests.metOther' : 'request.tests.met') : item.could_not_run ? 'request.tests.couldNotRun' : item.graded === false ? 'request.tests.notGraded' : 'request.tests.notMet'),
        { sentence: said(item.sentence ?? item.question) })}</li>)}</ul>
  </div>;
}
