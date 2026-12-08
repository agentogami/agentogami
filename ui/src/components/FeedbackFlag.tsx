import { useState } from 'react';
import { feedbackClient } from '../api/feedbackClient';
import { Button } from './ui/primitives';
import { useText } from '../i18n';
import './Feedback.css';

type Phase = 'idle' | 'writing' | 'sending' | 'flagged' | 'already' | 'off' | 'not_staff' | 'failed';

/** 05.55 / the client's own Flag on one finished answer in Try & runs. A flag joins the review set (down ratings and
 * flags); the client confirms what the answer should have been before it becomes a test case. Staff only: the host refuses
 * anyone else, and this says so in plain words. Mount it beside a finished answer: `<FeedbackFlag runId={runId} />`. */
export function FeedbackFlag({ runId }: { runId: string }) {
  const t = useText();
  const [phase, setPhase] = useState<Phase>('idle');
  const [note, setNote] = useState('');
  async function send() {
    setPhase('sending');
    try {
      const result = await feedbackClient.flag(runId, note.trim() || undefined);
      setPhase(result === 'flagged' ? 'flagged' : result);
    } catch { setPhase('failed'); }
  }
  if (phase === 'flagged') return <p className="feedback-flag-done" role="status">{t('try.flag.done')}</p>;
  if (phase === 'already') return <p className="feedback-flag-done" role="status">{t('try.flag.already')}</p>;
  if (phase === 'off') return <p className="feedback-flag-done" role="status">{t('try.flag.off')}</p>;
  if (phase === 'not_staff') return <p className="feedback-flag-done" role="status">{t('try.flag.staffOnly')}</p>;
  if (phase === 'idle') return <div className="feedback-flag"><Button variant="quiet" onClick={() => setPhase('writing')}>{t('try.flag.button')}</Button></div>;
  return <form className="feedback-flag" aria-label="Flag this answer" onSubmit={event => { event.preventDefault(); void send(); }}>
    <label className="ui-field">{t('try.flag.wrong')}
      <textarea dir="auto" rows={2} maxLength={2000} value={note} disabled={phase === 'sending'} onChange={event => setNote(event.target.value)} />
    </label>
    {phase === 'failed' && <p role="alert">{t('try.flag.failed')}</p>}
    <div className="ui-actions">
      <Button variant="quiet" disabled={phase === 'sending'} onClick={() => { setPhase('idle'); setNote(''); }}>{t('try.flag.cancel')}</Button>
      <Button type="submit" variant="primary" disabled={phase === 'sending'}>{phase === 'sending' ? t('try.flag.saving') : t('try.flag.send')}</Button>
    </div>
  </form>;
}
