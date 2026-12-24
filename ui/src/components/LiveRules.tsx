/** approval by rule in the Inbox's "Live agents" view. `RuleForm` makes a rule from one card ("Always approve actions like
 * this…"): the staff member picks which arguments must match and sets the daily limits themselves, then confirms. `LiveRulesDetail`
 * lists a live agent's rules with today's use against their limits and their last automatic approvals, and switches them off, on
 * or deletes them. The platform's code checks every call against a rule; the agent's model never does. */
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { DeskApproval, DeskRule, RuleCondition } from '../api/generated';
import { liveInboxClient, type LiveRuleResult } from '../api/liveInboxClient';
import { Badge, Button, ConfirmDialog, ErrorState, Field, Loader } from './ui/primitives';
import { useLanguage, useText } from '../i18n';
import { fieldWords } from './actionWords';
import { LiveNotices } from './LiveNotices';

type Text = ReturnType<typeof useText>;
type Choice = 'any' | 'equals' | 'at_most';
const shown = (value: unknown) => typeof value === 'string' ? value : JSON.stringify(value);
const isNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

function refusalText(result: LiveRuleResult, t: Text): string | null {
  if (result.kind === 'refused') {
    const known = { not_eligible: 'inbox.rules.refused.not_eligible', unknown_argument: 'inbox.rules.refused.unknown_argument',
      amount_not_a_number: 'inbox.rules.refused.amount_not_a_number', expired: 'inbox.rules.refused.expired',
      too_many: 'inbox.rules.refused.too_many' } as const;
    const code = result.code ?? '';
    return t(code in known ? known[code as keyof typeof known] : 'inbox.rules.refused');
  }
  if (result.kind === 'conflict') return t('inbox.rules.conflict');
  if (result.kind === 'gone') return t('inbox.rules.gone');
  if (result.kind === 'unavailable') return result.state.message ?? t('inbox.live.unreachable');
  return null;
}

/** One condition in the staff's words. */
function conditionText(condition: RuleCondition, t: Text): string {
  if (condition.op === 'absent') return t('inbox.rules.condition.absent', { arg: condition.arg });
  if (condition.op === 'at_most') return t('inbox.rules.condition.atMost', { arg: condition.arg, value: shown(condition.value) });
  if (condition.op === 'one_of') return t('inbox.rules.condition.oneOf', { arg: condition.arg,
    value: (Array.isArray(condition.value) ? condition.value : []).map(shown).join(', ') });
  return t('inbox.rules.condition.equals', { arg: condition.arg, value: shown(condition.value) });
}

export function RuleForm({ workspaceId, approval, onDone, onCancel }: {
  workspaceId: string; approval: DeskApproval; onDone: () => void; onCancel: () => void;
}) {
  const t = useText();
  //  / a rule for an email matches its recipient, exactly; its subject and message are the model's words each time
  const email = approval.tool === 'send_email';
  const args = Object.entries(approval.args).filter(([name, value]) => value !== null && typeof value !== 'object'
    && (!email || name === 'to'));
  const field = fieldWords(args.map(([name]) => name));
  const numeric = args.filter(([, value]) => isNumber(value)).map(([name]) => name);
  const [choices, setChoices] = useState<Record<string, Choice>>(email ? { to: 'equals' } : {});
  const [values, setValues] = useState<Record<string, string>>(() => Object.fromEntries(args.map(([name, value]) => [name, shown(value)])));
  const [count, setCount] = useState('');
  const [amountArg, setAmountArg] = useState('');
  const [amount, setAmount] = useState('');
  const [until, setUntil] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const countValue = Number(count);
  const countOk = /^\d+$/.test(count) && countValue >= 1 && countValue <= 200;
  const amountOk = amountArg === '' || (Number(amount) > 0 && Number.isFinite(Number(amount)));
  const valueOf = (name: string, original: unknown): string | number | boolean | null => {
    const raw = values[name] ?? '';
    if (isNumber(original)) return Number.isFinite(Number(raw)) && raw.trim() !== '' ? Number(raw) : null;
    if (typeof original === 'boolean') return raw === 'true';
    return raw;
  };
  const conditions: RuleCondition[] = [];
  let valuesOk = true;
  for (const [name, original] of args) {
    const choice = choices[name] ?? 'any';
    if (choice === 'any') continue;
    const value = valueOf(name, original);
    if (value === null || value === '') valuesOk = false;
    conditions.push({ arg: name, op: choice, value });
  }
  const ready = countOk && amountOk && valuesOk && !busy;
  const submit = async () => {
    setBusy(true); setFailed(false); setMessage(null);
    try {
      const result = await liveInboxClient.addRule(workspaceId, {
        from_approval: approval.approval_id, conditions, max_per_day: countValue,
        amount_arg: amountArg || null, max_amount_per_day: amountArg ? Number(amount) : null,
        expires_at: until ? new Date(`${until}T23:59:59`).toISOString() : null,
      });
      if (result.kind === 'set') { onDone(); return; }
      setMessage(refusalText(result, t));
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  };
  return <form className="live-rule-form" onSubmit={event => { event.preventDefault(); if (ready) void submit(); }}>
    <p>{t('inbox.rules.formIntro', { tool: approval.tool })}</p>
    <p className="ui-secondary">{t(email ? 'inbox.rules.emailHelp' : 'inbox.rules.help')}</p>
    {args.length > 0 && <fieldset className="live-rule-args">
      <legend>{t('inbox.rules.which')}</legend>
      {args.map(([name, original]) => {
        const choice = choices[name] ?? 'any';
        return <div key={name} className="live-rule-arg">
          <Field label={field(name)}>{id => <select id={id} value={choice}
            onChange={event => setChoices({ ...choices, [name]: event.target.value as Choice })}>
            <option value="any">{t('inbox.rules.any')}</option>
            <option value="equals">{t('inbox.rules.equals')}</option>
            {isNumber(original) && <option value="at_most">{t('inbox.rules.atMost')}</option>}
          </select>}</Field>
          {choice !== 'any' && <Field label={t('inbox.rules.value', { arg: field(name) })}>{id => <input id={id} className="bidi-auto" dir="auto"
            inputMode={isNumber(original) ? 'decimal' : undefined} maxLength={200} value={values[name] ?? ''}
            onChange={event => setValues({ ...values, [name]: event.target.value })} />}</Field>}
        </div>;
      })}
    </fieldset>}
    <Field label={t('inbox.rules.count')} hint={t('inbox.rules.countHint')}>{(id, hint) => <input id={id} aria-describedby={hint}
      inputMode="numeric" required value={count} onChange={event => setCount(event.target.value)} />}</Field>
    {numeric.length > 0 && <div className="live-rule-arg">
      <Field label={t('inbox.rules.amountArg')}>{id => <select id={id} value={amountArg} onChange={event => setAmountArg(event.target.value)}>
        <option value="">{t('inbox.rules.noAmount')}</option>
        {numeric.map(name => <option key={name} value={name}>{field(name)}</option>)}
      </select>}</Field>
      {amountArg && <Field label={t('inbox.rules.amount', { arg: field(amountArg) })}>{id => <input id={id} inputMode="decimal" required
        value={amount} onChange={event => setAmount(event.target.value)} />}</Field>}
    </div>}
    <Field label={t('inbox.rules.until')} hint={t('inbox.rules.untilHint')}>{(id, hint) => <input id={id} type="date" aria-describedby={hint}
      value={until} onChange={event => setUntil(event.target.value)} />}</Field>
    {message && <p role="alert" className="live-desk-error">{message}</p>}
    {failed && <p role="alert" className="live-desk-error">{t('inbox.rules.failed')}</p>}
    <div className="ui-actions">
      <Button onClick={onCancel} disabled={busy}>{t('ui.cancel')}</Button>
      <Button type="submit" variant="primary" disabled={!ready} aria-busy={busy || undefined}>{t('inbox.rules.confirm')}</Button>
    </div>
  </form>;
}

function RuleItem({ workspaceId, rule, onChanged }: { workspaceId: string; rule: DeskRule; onChanged: () => void }) {
  const t = useText();
  const { language } = useLanguage();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const when = (iso: string) => new Date(iso).toLocaleString(language);
  const change = async (state: 'on' | 'off' | 'deleted') => {
    setBusy(true); setMessage(null);
    try {
      const result = await liveInboxClient.changeRule(workspaceId, rule, state);
      if (result.kind === 'changed') onChanged(); else setMessage(refusalText(result, t));
    } catch {
      setMessage(t('inbox.rules.failed'));
    } finally {
      setBusy(false);
    }
  };
  const on = rule.state === 'on' && !rule.expired;
  return <li className="live-rule">
    <div className="live-rule-head"><span className="live-desk-name">{rule.tool}</span>
      <Badge tone={on ? 'brand' : 'neutral'}>{t(rule.expired ? 'inbox.rules.expired' : on ? 'inbox.rules.on' : 'inbox.rules.off')}</Badge></div>
    <ul className="live-rule-conditions">
      {rule.conditions.length === 0 ? <li>{t('inbox.rules.everyCall')}</li>
        : rule.conditions.map(condition => <li key={`${condition.arg}:${condition.op}`} className="bidi-auto" dir="auto">{conditionText(condition, t)}</li>)}
    </ul>
    <p className="nums">{t('inbox.rules.usedToday', { n: rule.used_today ?? 0, max: rule.max_per_day })}
      {rule.amount_arg && <> · {t('inbox.rules.amountToday', { arg: rule.amount_arg, n: rule.amount_today ?? 0, max: rule.max_amount_per_day ?? 0 })}</>}</p>
    <p className="ui-secondary">{t('inbox.rules.setBy', { who: rule.set_by, when: when(rule.created_at) })}
      {rule.expires_at && <> · {t('inbox.rules.untilDate', { when: when(rule.expires_at) })}</>}</p>
    {(rule.recent ?? []).length > 0 && <details className="live-rule-recent">
      <summary>{t('inbox.rules.recent', { n: (rule.recent ?? []).length })}</summary>
      <ol>{(rule.recent ?? []).map(use => <li key={use.approval_id}>
        <span className="ui-secondary nums">{when(use.decided_at)}</span>
        <span className="live-desk-name bidi-auto" dir="auto">{Object.entries(use.args).map(([name, value]) => `${name} = ${shown(value)}`).join(', ')}</span>
      </li>)}</ol>
    </details>}
    {message && <p role="alert" className="live-desk-error">{message}</p>}
    <div className="ui-actions">
      {rule.state === 'on'
        ? <Button disabled={busy} aria-busy={busy || undefined} onClick={() => void change('off')}>{t('inbox.rules.switchOff')}</Button>
        : <Button disabled={busy} aria-busy={busy || undefined} onClick={() => void change('on')}>{t('inbox.rules.switchOn')}</Button>}
      <Button variant="quiet" disabled={busy} onClick={() => setDeleting(true)}>{t('inbox.rules.delete')}</Button>
    </div>
    <ConfirmDialog open={deleting} title={t('inbox.rules.deleteTitle')} description={t('inbox.rules.deleteText')}
      confirmLabel={t('inbox.rules.delete')} confirmVariant="danger" onClose={() => setDeleting(false)}
      onConfirm={async () => { await change('deleted'); }} />
  </li>;
}

export function LiveRulesDetail({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const read = useQuery({ queryKey: ['live-rules', workspaceId], queryFn: ({ signal }) => liveInboxClient.readRules(workspaceId, signal),
    retry: false });
  if (read.isLoading) return <Loader label={t('inbox.rules.loading')} />;
  if (read.isError || !read.data) return <ErrorState title={t('inbox.rules.unavailable')} description={t('inbox.live.unreachable')}>
    <Button onClick={() => void read.refetch()}>{t('inbox.retry')}</Button></ErrorState>;
  if (read.data.state && read.data.state.state !== 'ok') return <p className="ui-secondary">{read.data.state.message ?? t('inbox.live.unreachable')}</p>;
  const rules = read.data.rules ?? [];
  return <div className="live-desk">
    <LiveNotices workspaceId={workspaceId} />
    <p className="ui-secondary">{t('inbox.rules.intro')}</p>
    {rules.length === 0 ? <p className="ui-secondary">{t('inbox.rules.none')}</p>
      : <ul className="live-rules" aria-label={t('inbox.rules.title')}>
        {rules.map(rule => <RuleItem key={`${rule.rule_id}:${rule.revision}`} workspaceId={workspaceId} rule={rule} onChanged={() => void read.refetch()} />)}
      </ul>}
  </div>;
}
