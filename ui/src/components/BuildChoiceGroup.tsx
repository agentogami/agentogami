import { useId } from 'react';
import { useText, type MessageKey } from '../i18n';
import type { BuildChoice } from './buildCardFields';
import './BuildCard.css';

/** one choice of the build, in plain words: who the agent serves (`audience`) or what it does on its own (`profile`).
 * The build card and the Advanced Checks tab show the same words. `offered` makes it a usable radio group; otherwise the value is
 * only shown. A value nobody chose says "(default)", or "(Needed by this design)" when the design set it; pressing the shown value
 * chooses it on purpose. It changes nothing by itself:
 * the owner of the screen sends the choice through the existing build-choice routes. */
export type ChoiceKind = 'audience' | 'profile';
const values: Record<ChoiceKind, readonly string[]> = { audience: ['customer', 'internal'], profile: ['assist', 'act', 'operator'] };

export function BuildChoiceGroup({ kind, current, offered, busy, pressed, onChoose, translate }: {
  kind: ChoiceKind; current: BuildChoice<string>; offered: boolean; busy: boolean;
  /** The option just pressed, shown while the host answers; the host's answer is what stays. */
  pressed?: string | null; onChoose: (value: string) => void;
  /** Advanced screens stay English: they pass their own translator. */
  translate?: (key: MessageKey, vars?: Record<string, string | number>) => string;
}) {
  const own = useText();
  const t = translate ?? own;
  const id = useId();
  const sentence = (key: string) => t(key as MessageKey);
  const title = t(`buildcard.${kind}` as MessageKey);
  // What the shown value is, when the client has not chosen it: set by the design, or only the host's default. Never both.
  const note = current.neededByDesign ? t('buildcard.needed') : current.isDefault ? t('buildcard.default') : '';
  const word = (value: string) => sentence(`buildcard.${kind}.${value}`) + (note && value === current.value ? ` (${note})` : '');
  if (!offered) return <div className="build-part" role="group" aria-label={title}>
    <h4>{title}</h4>
    <p><strong>{word(current.value)}</strong></p>
    <p className="build-help">{current.words ?? sentence(`buildcard.${kind}.${current.value}.help`)}</p></div>;
  return <fieldset className="build-part" disabled={busy}>
    <legend>{title}</legend>
    {values[kind].filter(value => current.allowed.includes(value)).map(value => <label key={value} className="build-option">
      <input type="radio" name={`${id}-${kind}`} checked={(pressed ?? current.value) === value}
        onChange={() => { if (current.value !== value) onChoose(value); }}
        // Always usable: while the shown value is only the default or what the design set, pressing it is the client's own choice.
        onClick={() => { if (current.value === value && (current.isDefault || current.neededByDesign)) onChoose(value); }} />
      <span><strong>{word(value)}</strong>
        <span className="build-help">{sentence(`buildcard.${kind}.${value}.help`)}</span></span></label>)}
  </fieldset>;
}
