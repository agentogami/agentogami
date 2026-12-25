import type { QualitySameVersion, QualityTotals } from '../api/generated';
import { useText } from '../i18n';
import { gradedLine } from './gradedCounts';
import { useNumber } from './hostPhrases';

/** The test before of the SAME version beside this one: which questions got another result, and whether the agent's answer changed or only
 * its grade (nothing is said when one of the two answers cannot be read). Only questions graded in both tests are compared. */
export function SameVersionTest({ before, now }: { before: QualitySameVersion; now: QualityTotals }) {
  const t = useText();
  const num = useNumber();
  const every = before.graded === before.totals.of && before.graded === now.of;
  return <div className="quality-compare quality-again">
    <ul><li><span>{t('quality.again.before')}</span><span>{gradedLine(t, num, before.totals)}</span></li>
      <li><span>{t('quality.again.now')}</span><span>{gradedLine(t, num, now)}</span></li></ul>
    {before.graded === 0 ? <p>{t('quality.net.ranNone')}</p> : <>
      {!every && <p>{t('quality.net.ran', { n: num(before.graded) })}</p>}
      {before.changed.length === 0 ? <p>{t('quality.again.none')}</p>
        : <ol aria-label="Questions with another result">{before.changed.map(item => <li key={item.id}>
          <strong><span dir="auto" className="bidi-auto">{item.name}</span></strong>
          <span>{t(item.after === 'passed' ? 'quality.again.fixed' : 'quality.again.broke')}
            {item.same_answer != null && <>{' '}{t(item.same_answer ? 'quality.again.sameAnswer' : 'quality.again.otherAnswer')}</>}</span></li>)}</ol>}</>}
  </div>;
}
