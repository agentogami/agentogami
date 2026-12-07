import { useState, type FormEvent, type ReactNode } from 'react';
import { KeyRound, ShieldCheck } from 'lucide-react';
import { Logo, useRevealOnce } from '@agentogami/brand';
import { useText } from '../../i18n';
import { Button, Field } from '../../components/ui/primitives';
import { ApiError, owner } from '../api';
import { ThemeButton } from '../parts';

const MIN_PASSPHRASE = 12;  // owner_access.py MIN_PASSPHRASE

function useProblem() {
  const t = useText();
  return (error: unknown, wrong: string) => {
    if (error instanceof ApiError && error.status === 429) return t('owner.access.tooMany');
    if (error instanceof ApiError && error.status === 403) return t('owner.access.crossSite');  // the Origin is not the Host
    if (error instanceof ApiError && error.status === 401) return wrong;
    if (error instanceof ApiError && error.status === 422) return t('owner.access.short', { count: MIN_PASSPHRASE });
    return t('owner.access.failed');
  };
}

function Frame({ title, intro, product, children }: { title: string; intro: string; product?: string; children: ReactNode }) {
  const reveal = useRevealOnce('login');
  return <main className="oc-access">
    <div className="oc-access-top"><ThemeButton /></div>
    <div className="oc-access-card">
      <Logo height={40} state={reveal} name={product} />
      <h1>{title}</h1>
      <p>{intro}</p>
      {children}
    </div>
  </main>;
}

/** First run (the design doc's "First run"): the one-time setup code from the container's log, then a passphrase. */
export function Setup({ onDone, product }: { onDone: () => void; product?: string }) {
  const t = useText();
  const problem = useProblem();
  const [code, setCode] = useState('');
  const [pass, setPass] = useState('');
  const [again, setAgain] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const mismatch = again.length > 0 && again !== pass;
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pass.length < MIN_PASSPHRASE) { setError(t('owner.access.short', { count: MIN_PASSPHRASE })); return; }
    if (pass !== again) { setError(t('owner.access.mismatch')); return; }
    setBusy(true); setError('');
    try { await owner.setup(code.trim(), pass); onDone(); }
    catch (reason) { setError(problem(reason, t('owner.setup.wrongCode'))); }
    finally { setBusy(false); }
  }
  return <Frame title={t('owner.setup.title')} intro={t('owner.setup.intro')} product={product}>
    <div className="oc-access-hint"><KeyRound aria-hidden="true" strokeWidth={1.75} />
      <span>{t('owner.setup.where')} <code>docker logs</code></span></div>
    <form className="oc-access-form" onSubmit={event => void submit(event)} noValidate>
      <Field label={t('owner.setup.code')} hint={t('owner.setup.codeHint')}>{(id, hint) =>
        <input id={id} aria-describedby={hint} className="oc-input oc-input--mono" autoComplete="one-time-code" spellCheck={false}
          value={code} onChange={event => setCode(event.target.value)} required />}</Field>
      <Field label={t('owner.setup.passphrase')} hint={t('owner.access.short', { count: MIN_PASSPHRASE })}>{(id, hint) =>
        <input id={id} aria-describedby={hint} type="password" className="oc-input" autoComplete="new-password"
          value={pass} onChange={event => setPass(event.target.value)} required minLength={MIN_PASSPHRASE} />}</Field>
      <Field label={t('owner.setup.again')}>{id =>
        <input id={id} type="password" className="oc-input" autoComplete="new-password" aria-invalid={mismatch || undefined}
          value={again} onChange={event => setAgain(event.target.value)} required />}</Field>
      {error && <p role="alert" className="oc-form-error">{error}</p>}
      <Button type="submit" variant="primary" disabled={busy || !code.trim()} aria-busy={busy || undefined}>
        {busy ? t('owner.setup.busy') : t('owner.setup.submit')}</Button>
    </form>
    <p className="oc-access-note"><ShieldCheck aria-hidden="true" strokeWidth={1.75} />{t('owner.setup.note')}</p>
  </Frame>;
}

export function SignIn({ onDone, product }: { onDone: () => void; product?: string }) {
  const t = useText();
  const problem = useProblem();
  const [pass, setPass] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true); setError('');
    try { await owner.login(pass); onDone(); }
    catch (reason) { setError(problem(reason, t('owner.signin.wrong'))); }
    finally { setBusy(false); }
  }
  return <Frame title={t('owner.signin.title')} intro={t('owner.signin.intro')} product={product}>
    <form className="oc-access-form" onSubmit={event => void submit(event)} noValidate>
      <Field label={t('owner.setup.passphrase')}>{id =>
        <input id={id} type="password" className="oc-input" autoComplete="current-password" autoFocus
          value={pass} onChange={event => setPass(event.target.value)} required />}</Field>
      {error && <p role="alert" className="oc-form-error">{error}</p>}
      <Button type="submit" variant="primary" disabled={busy || !pass} aria-busy={busy || undefined}>
        {busy ? t('owner.signin.busy') : t('owner.signin.submit')}</Button>
    </form>
    <p className="oc-access-note">{t('owner.signin.forgot')}</p>
  </Frame>;
}
