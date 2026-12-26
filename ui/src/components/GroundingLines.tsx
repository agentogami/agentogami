import { useText } from '../i18n';
import { checkerSentence } from './testWords';
import { withParts } from './ui/withParts';

/** an answer that met every one of the client's own criteria and that only the platform's fact check (a judge-graded
 * criterion every judged case also takes) held back. Each shows the test question, the sentence the check quoted (absent in a
 * report stored before ) and the check's reason, so a person can see in seconds whether the objection is real. */
export type GroundingItem = {
  readonly id: string;
  readonly question: string;
  readonly quote?: string | null;
  readonly reason?: string | null;
  /** `undecided` when passages were left out for size, so the check could not settle it */
  readonly outcome?: 'missed' | 'undecided';
};

export function GroundingLines({ items, accepted, className }: { items: readonly GroundingItem[]; accepted: boolean; className: string }) {
  const t = useText();
  if (items.length === 0) return null;
  const said = (text: string) => <q dir="auto" className="bidi-auto">{text}</q>;
  return <div className={className}>
    <p>{t('grounding.intro')}</p>
    <ul aria-label="Answers the fact check objected to">{items.map(item =>
      <li key={item.id}>
        {withParts(t('grounding.question'), { question: said(item.question) })}
        {item.outcome === 'undecided' ? <>{' '}{t('grounding.undecided')}</>
          : item.quote && <>{' '}{withParts(t('grounding.quote'), { quote: said(item.quote.replace(/([^.])\.$/, '$1')) })}</>}
        {item.reason && <>{' '}{withParts(t('grounding.reason'), { reason: <span dir="auto" className="bidi-auto">{checkerSentence(item.reason)}</span> })}</>}
        {accepted && <>{' '}{t('grounding.accepted')}</>}
      </li>)}</ul>
  </div>;
}
