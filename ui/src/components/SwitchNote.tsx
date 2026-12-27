import { answeringVersion, versionNumber, type LiveView } from '../api/goLiveClient';
import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import '../chat/bidi.css';

const GOING = new Set(['starting', 'waiting']);

/** The number of the version a switch is about: the live view's own, else the current build's when the view is about it. */
export const switchingTo = (view: LiveView, built: number | null) => versionNumber(view.version) ?? (view.current ? built : null);

/** Beside a newer version that is on its way or did not go live: which version answers, in the same words on every page. Nothing when no
 * earlier version does. The live version being started again (`again`) is said the same way. `failure` says first that the newer version did not go live, for a place whose own heading does not. */
export function SwitchNote({ view, built, failure = false, className }: { view: LiveView | undefined | null; built: number | null; failure?: boolean; className?: string }) {
  const t = useText();
  const num = useNumber();
  const failed = view?.status === 'failed';
  if ((!view?.still_serving && !view?.again) || (!failed && !GOING.has(view.status))) return null;
  // a version that takes the live one's place is not said to leave it answering
  if (!failed && view.replacing) return null;
  const say = (key: string, n: number | null) => n !== null ? t(`${key}N` as MessageKey, { n: num(n) }) : t(key as MessageKey);
  const answering = versionNumber(answeringVersion(view)) ?? (view.again ? built : null);
  return <p role={failed ? 'alert' : 'status'} data-switch={failed ? 'failed' : 'going'} dir="auto" className={className ? `bidi-auto ${className}` : 'bidi-auto'}>
    {failed && failure && <>{view.again ? t(view.refresh ? 'strip.refreshFailed' : 'strip.restartFailed') : say('strip.switchFailed', switchingTo(view, built))}. </>}
    {say(failed || view.again ? 'switch.answers' : 'switch.kept', answering)}
    {failed && view.documents_mixed && <> {t('switch.mixed')}</>}</p>;
}
