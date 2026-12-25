import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiFixError, getApiAuthRevision, subscribe } from '../api/client';
import { readAgain } from '../api/readAgain';
import { confirmPurpose, readPurpose } from '../api/purposeClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Badge, Button, Card } from './ui/primitives';
import { useText } from '../i18n';
import './PurposeQuestion.css';
import '../chat/bidi.css';

/** 05.37 / . Ported with changes from hermes-agent@0a374d167 tools/clarify_tool.py:_normalize_questions
 * (one bounded question, the human answers) and reference-app UserInputRequest (choices as native buttons).
 * The card shows the exact stored understanding; only the human's Yes reaches the host.
 * Correcting returns to the existing Design conversation and writes nothing. */
export function PurposeQuestion({ workspaceId, onCorrect }: { workspaceId: string; onCorrect: () => void }) {
  const t = useText();
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const queryKey = ['purpose', revision, workspaceId] as const;
  const query = useQuery({ queryKey, retry: false, queryFn: ({ signal }) => readPurpose(workspaceId, signal) });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const alive = useRef(true);
  const inFlight = useRef(false);
  useEffect(() => {
    alive.current = true;
    const refresh = () => { void readAgain(cache, queryKey); };
    const close = subscribe(`/api/workspaces/${encodeURIComponent(workspaceId)}/events`,
      ['file_changed', 'proposal', 'stale', 'gate_update', 'dirty_cascade', 'agent_built'], refresh, { newOnly: true });
    return () => { alive.current = false; close(); };
  }, [cache, workspaceId, revision]);

  const data = query.data;
  if (query.isError) return <Card className="purpose-question" aria-label="Understanding your agent">
    <p role="alert">{t('review.purpose.unreadable')}</p>
    <Button onClick={() => void query.refetch()}>{t('review.retry')}</Button></Card>;
  if (!data || data.understanding === null || data.subject_ref === null) return null;
  const { understanding, subject_ref: subjectRef } = data;

  async function confirm() {
    if (inFlight.current) return;
    const started = getApiAuthRevision();
    inFlight.current = true; setBusy(true); setError('');
    try {
      await confirmPurpose(workspaceId, subjectRef!);
      if (alive.current && started === getApiAuthRevision()) await cache.invalidateQueries({ queryKey });
    } catch (reason) {
      if (!alive.current || started !== getApiAuthRevision()) return;
      if (reason instanceof ApiFixError && reason.status === 409) {
        setError(t('review.purpose.changed'));
        void cache.invalidateQueries({ queryKey });
      } else setError(t('review.error.confirm'));
    } finally { inFlight.current = false; if (alive.current) setBusy(false); }
  }

  return <Card className="purpose-question" aria-label="Understanding your agent" aria-busy={busy}>
    <h2>{t('review.purpose.title')}</h2>
    <p className="purpose-understanding" translate="no" dir="auto">{understanding}</p>
    {data.confirmed ? <p role="status"><Badge mark tone="success">{t('review.purpose.confirmed')}</Badge></p> : <>
      <p>{t('review.purpose.question')}</p>
      <div className="purpose-choices">
        <Button variant="primary" disabled={busy} onClick={() => void confirm()}>{t('review.purpose.yes')}</Button>
        <Button disabled={busy} onClick={onCorrect}>{t('review.purpose.correct')}</Button>
      </div>
    </>}
    {error && <p role="alert" dir="auto" className="bidi-auto">{error}</p>}
  </Card>;
}
