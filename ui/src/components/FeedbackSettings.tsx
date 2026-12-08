import { useEffect, useId, useRef, useState } from 'react';
import { ApiFixError } from '../api/client';
import { feedbackClient, type FeedbackSwitch } from '../api/feedbackClient';
import { Button, ErrorState, Loader } from './ui/primitives';
import { useText } from '../i18n';
import { useBreakpoint } from '../hooks/useBreakpoint';
import './Feedback.css';

/** 05.55 /  (4): the per-agent switch. Feedback is on unless the client turns it off. Staff only (the host answers 403
 * to anyone else). Mount it in the agent's settings: `<FeedbackSettings workspaceId={workspaceId} />`; without a workspace id
 * it is the whole deployment's switch. */
export function FeedbackSettings({ workspaceId }: { workspaceId?: string }) {
  const t = useText();
  const [state, setState] = useState<FeedbackSwitch | null>(null);
  const [problem, setProblem] = useState<'' | 'load' | 'staff' | 'save'>('');
  const [saving, setSaving] = useState(false);
  const alive = useRef(true);
  // REVIEW.md Phase B, B6: on a phone this settings block starts folded (its title is the fold's label) so the message box comes first;
  // on a larger screen it starts open. What the person chose then stays.
  const phone = useBreakpoint() === 'phone';
  const bodyId = useId();
  const [chosen, setChosen] = useState<boolean | null>(null);
  async function load() {
    setProblem('');
    try { const value = await feedbackClient.settings(workspaceId); if (alive.current) setState(value); }
    catch (reason) { if (alive.current) setProblem(reason instanceof ApiFixError && reason.status === 403 ? 'staff' : 'load'); }
  }
  useEffect(() => { alive.current = true; void load(); return () => { alive.current = false; }; }, [workspaceId]);
  async function toggle(enabled: boolean) {
    setSaving(true); setProblem('');
    try { await feedbackClient.setEnabled(enabled, workspaceId); await load(); }
    catch { if (alive.current) setProblem('save'); }
    finally { if (alive.current) setSaving(false); }
  }
  if (problem === 'staff') return <p className="feedback-settings-note" role="status">{t('try.feedback.staffOnly')}</p>;
  if (problem === 'load' && !state) return <ErrorState title={t('try.feedback.unavailable')} description={t('try.feedback.unavailableText')}>
    <Button onClick={() => void load()}>{t('try.feedback.retry')}</Button></ErrorState>;
  if (!state) return <Loader label={t('try.feedback.loading')} />;
  const on = state.effective;
  return <section className="feedback-settings" aria-label="Customer feedback">
    {/* A heading with a button inside it is the pattern for a fold: the heading stays a heading and the button holds plain words. */}
    <h3 className="feedback-fold"><button type="button" aria-expanded={chosen ?? !phone} aria-controls={bodyId} onClick={() => setChosen(!(chosen ?? !phone))}>
      {t('try.feedback.title')}</button></h3>
    <div id={bodyId} className="feedback-fold-body" hidden={!(chosen ?? !phone)}>
    <label className="feedback-switch">
      <input type="checkbox" role="switch" checked={on} disabled={saving} aria-describedby="feedback-settings-help"
        onChange={event => void toggle(event.target.checked)} />
      <span>{t('try.feedback.rate')}</span>
    </label>
    <p id="feedback-settings-help" className="feedback-settings-note">
      {on ? t('try.feedback.onHelp') : t('try.feedback.offHelp')}
    </p>
    {!state.deployment && workspaceId && <p className="feedback-settings-note">{t('try.feedback.deploymentOff')}</p>}
    {problem === 'save' && <p role="alert">{t('try.feedback.saveFailed')}</p>}
    </div>
  </section>;
}
