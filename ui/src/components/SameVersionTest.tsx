import type { QualitySameVersion, QualityTotals } from '../api/generated';
import { useText } from '../i18n';
import { gradedLine } from './gradedCounts';
import { useNumber } from './hostPhrases';

/** The test before of the SAME version beside this one: which questions got another result, and whether the agent's answer changed or only
 * its grade (nothing is said when one of the two answers cannot be read). Only questions graded in both tests are compared; how many is
 * always said. */
export function SameVersionTest({ before, now }: { before: QualitySameVersion; now: QualityTotals }) {
  const t = useText();
  const num = useNumber();
  // where the questions went that only one of the two tests graded, so that "13 of 13" and then "11 of 12" is no riddle
  const once = ([['quality.again.couldNotRun', before.could_not_run], ['quality.again.noGrade', before.no_grade], ['quality.again.newlyGraded', before.newly_graded],
    ['quality.again.added', before.added], ['quality.again.dropped', before.dropped]] as const).filter(([, n]) => (n ?? 0) > 0);
  return <div className="quality-compare quality-again">
    <ul><li><span>{t('quality.again.before')}</span><span>{gradedLine(t, num, before.totals)}</span></li>
      <li><span>{t('quality.again.now')}</span><span>{gradedLine(t, num, now)}</span></li></ul>
    {before.graded === 0 ? <p>{t('quality.net.ranNone')}</p> : <>
      <p>{t('quality.again.ran', { n: num(before.graded) })}</p>
      {before.changed.length === 0 ? <p>{t('quality.again.none')}</p>
        : <ol aria-label="Questions with another result">{before.changed.map(item => <li key={item.id}>
          <strong><span dir="auto" className="bidi-auto">{item.name}</span></strong>
          <span>{t(item.after === 'passed' ? 'quality.again.fixed' : 'quality.again.broke')}
            {item.same_answer != null && <>{' '}{t(item.same_answer ? 'quality.again.sameAnswer' : 'quality.again.otherAnswer')}</>}</span></li>)}</ol>}</>}
    {once.map(([key, n]) => <p key={key}>{t(key, { n: num(n ?? 0) })}</p>)}
  </div>;
}
