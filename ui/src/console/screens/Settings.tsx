import { useState, type FormEvent } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { LogOut } from 'lucide-react';
import { LanguageSetting, useText } from '../../i18n';
import { Button, Field, SegmentedControl } from '../../components/ui/primitives';
import { useTheme, type Theme } from '../../components/ui/theme';
import { ApiError, owner } from '../api';
import { PageHeader, Panel } from '../parts';

const MIN_PASSPHRASE = 12;

export function SettingsScreen() {
  const t = useText();
  const queries = useQueryClient();
  const [theme, setTheme] = useTheme('dark');
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [message, setMessage] = useState('');
  const change = useMutation({
    mutationFn: () => owner.change(current, next),
    onSuccess: () => { setCurrent(''); setNext(''); setMessage(t('owner.settings.changed')); },
    onError: error => setMessage(t(error instanceof ApiError && error.status === 401 ? 'owner.signin.wrong'
      : error instanceof ApiError && error.status === 403 ? 'owner.access.crossSite'
      : error instanceof ApiError && error.status === 429 ? 'owner.access.tooMany' : 'owner.access.failed')),
  });
  const leave = useMutation({
    mutationFn: owner.logout,
    onSettled: () => { void queries.invalidateQueries({ queryKey: ['owner-state'] }); },
  });
  return <>
    <PageHeader title={t('owner.nav.settings')} subtitle={t('owner.settings.subtitle')} />
    <div className="oc-stack oc-narrow">
      <Panel title={t('owner.settings.look')}>
        <div className="oc-form-grid">
          <Field label={t('owner.settings.theme')}>{() => <SegmentedControl<Theme> value={theme} onChange={setTheme} options={[
            { value: 'dark', label: t('owner.settings.dark') }, { value: 'light', label: t('owner.settings.light') },
            { value: 'system', label: t('owner.settings.system') }]} />}</Field>
          <LanguageSetting />
        </div>
      </Panel>
      <Panel title={t('owner.settings.passphrase')}>
        <form className="oc-form-grid" onSubmit={(event: FormEvent) => {
          event.preventDefault();
          if (next.length < MIN_PASSPHRASE) { setMessage(t('owner.access.short', { count: MIN_PASSPHRASE })); return; }
          change.mutate();
        }}>
          <Field label={t('owner.settings.current')}>{id => <input id={id} type="password" autoComplete="current-password" className="oc-input"
            value={current} onChange={event => setCurrent(event.target.value)} required />}</Field>
          <Field label={t('owner.settings.new')} hint={t('owner.access.short', { count: MIN_PASSPHRASE })}>{(id, hint) =>
            <input id={id} aria-describedby={hint} type="password" autoComplete="new-password" className="oc-input" value={next}
              onChange={event => setNext(event.target.value)} required />}</Field>
          {message && <p role="status" className="oc-note oc-span">{message}</p>}
          <div className="oc-row-actions oc-span"><Button type="submit" variant="primary" disabled={!current || !next || change.isPending}
            aria-busy={change.isPending || undefined}>{t('owner.settings.changePassphrase')}</Button></div>
        </form>
        <p className="oc-note">{t('owner.settings.passphraseNote')}</p>
      </Panel>
      <Panel title={t('owner.settings.session')}>
        <p className="oc-text">{t('owner.settings.sessionBody')}</p>
        <Button className="oc-fit" onClick={() => leave.mutate()} disabled={leave.isPending}><LogOut aria-hidden="true" strokeWidth={1.75} />{t('owner.settings.signOut')}</Button>
      </Panel>
      <Panel title={t('owner.settings.privacy')}><p className="oc-text">{t('owner.settings.privacyBody')}</p></Panel>
    </div>
  </>;
}
