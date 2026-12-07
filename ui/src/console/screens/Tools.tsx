import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Hourglass, KeyRound, ShieldCheck, TriangleAlert } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { Badge, Button, ErrorState } from '../../components/ui/primitives';
import { ApiError, consoleApi, staff, type ConnectionKey, type PendingApproval, type WaitingApproval } from '../api';
import { Nothing, PageHeader, Panel, RangePicker, Skeleton, ranges, useFormat, useRange } from '../parts';

const LIST_LIMIT = 50;  // hosts/console.py LIST_LIMIT: the console's read lists this many waiting approvals

/** One approval still waiting. `decidable` is the matching row of `/api/approvals`, which leaves out the ones this
 * role may not decide and carries the description and the revision; `decisions` says whether that list is in yet. */
function Approval({ waiting, decidable, decisions }: {
  waiting: WaitingApproval; decidable: PendingApproval | undefined; decisions: 'pending' | 'ready' | 'failed';
}) {
  const t = useText();
  const f = useFormat();
  const queries = useQueryClient();
  const [result, setResult] = useState('');
  const decide = useMutation({
    mutationFn: (decision: 'approve' | 'deny') => staff.decide(waiting.approval_id, decision, decidable!.revision),
    onSuccess: (_, decision) => { setResult(t(decision === 'approve' ? 'owner.tools.approved' : 'owner.tools.denied'));
      void queries.invalidateQueries({ queryKey: ['approvals'] }); void queries.invalidateQueries({ queryKey: ['tools'] });
      void queries.invalidateQueries({ queryKey: ['overview'] }); },
    onError: error => setResult(t(error instanceof ApiError && error.status === 403 ? 'owner.tools.notYours'
      : error instanceof ApiError && error.status === 409 ? 'owner.tools.changed' : 'owner.tools.failed')),
  });
  return <li className="oc-approval">
    <div className="oc-approval-head"><Hourglass aria-hidden="true" strokeWidth={1.75} />
      <span className="oc-mono">{waiting.tool}</span><Badge tone="warning">{t('owner.tools.waiting')}</Badge></div>
    {decidable && <p className="oc-approval-text" dir="auto">{decidable.description}</p>}
    <p className="oc-note">{t('owner.tools.asked', { when: f.ago(waiting.created_at), until: f.when(waiting.expires_at) })}
      {decidable && <> · {t('owner.tools.exact')}</>}</p>
    {decisions === 'pending' ? <Skeleton rows={1} />
      : decisions === 'failed' ? <p className="oc-note">{t('owner.tools.approvalsUnavailable')}</p>
      : !decidable ? <p className="oc-note">{t('owner.tools.notDecidable')}</p>
      : result ? <p role="status" className="oc-note">{result}</p> : <div className="oc-row-actions">
        <Button variant="primary" disabled={decide.isPending} onClick={() => decide.mutate('approve')}>{t('owner.tools.approve')}</Button>
        <Button disabled={decide.isPending} onClick={() => decide.mutate('deny')}>{t('owner.tools.deny')}</Button>
      </div>}
  </li>;
}

/** One approval nobody answered in time. The run went on without the change; there is nothing left to decide. */
function RanOut({ approval }: { approval: WaitingApproval }) {
  const t = useText();
  const f = useFormat();
  return <li className="oc-approval is-expired">
    <div className="oc-approval-head"><Hourglass aria-hidden="true" strokeWidth={1.75} />
      <span className="oc-mono">{approval.tool}</span><Badge>{t('owner.tools.expired')}</Badge></div>
    <p className="oc-note">{t('owner.tools.ranOutAt', { when: f.when(approval.expires_at) })} · {t('owner.tools.expiredNote')}</p>
  </li>;
}

/** the keys the agent reaches the owner's systems with, which the owner enters on the agent itself. */
function ConnectionKeys({ keys }: { keys: ConnectionKey[] }) {
  const t = useText();
  return <Panel title={t('owner.tools.keysTitle')} aside={<span className="oc-panel-note">{t('owner.tools.keysNote')}</span>}>
    <ul className="oc-needs">{keys.map(key => <li key={key.ref} className="oc-need">
      <KeyRound aria-hidden="true" strokeWidth={1.75} />
      <div><span className="oc-need-title">{t(`owner.tools.key.${key.purpose}` as MessageKey, { name: key.name ?? '' })}</span>
        <span className="oc-need-meta"><span className="oc-mono">{key.ref}</span> · {key.kind}</span>
        <Badge tone={key.entered === true ? 'success' : key.entered === false ? 'warning' : undefined}>
          {t(key.entered === true ? 'owner.tools.keyEntered' : key.entered === false ? 'owner.tools.keyMissing' : 'owner.tools.keyUnknown')}</Badge></div>
    </li>)}</ul>
    <p className="oc-note">{t('owner.tools.keysHow')} <code className="oc-mono" dir="ltr">PUT /api/credentials/&lt;ref&gt;</code></p>
    <p className="oc-note">{t('owner.tools.keysMore')}</p>
  </Panel>;
}

export function ToolsScreen() {
  const t = useText();
  const f = useFormat();
  const [range, setRange] = useRange();
  const days = ranges[range].days;
  const tools = useQuery({ queryKey: ['tools', days], queryFn: () => consoleApi.tools(days), refetchInterval: 20_000 });
  const approvals = useQuery({ queryKey: ['approvals'], queryFn: staff.approvals, refetchInterval: 20_000 });
  const data = tools.data;
  // The console's own read lists every pending approval, expired ones too; `/api/approvals` leaves out the expired and
  // the ones this role may not decide, and carries the description and the revision each decision needs.
  const decidable = new Map((approvals.data ?? []).map(item => [item.approval_id, item]));
  const decisions = approvals.isError ? 'failed' : approvals.isSuccess ? 'ready' : 'pending';
  const waiting = data?.approvals_waiting ?? [];
  const ranOut = data?.approvals_expired ?? [];
  return <>
    <PageHeader title={t('owner.nav.tools')} subtitle={t('owner.tools.subtitle')}><RangePicker value={range} onChange={setRange} /></PageHeader>
    {tools.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {tools.isPending && <Skeleton rows={4} />}
    {data && <div className="oc-stack">
      <Panel title={t('owner.tools.waitingTitle')} aside={<span className="oc-panel-note">{t('owner.tools.waitingNote')}</span>}>
        {waiting.length === 0 ? <p className="oc-calm"><ShieldCheck aria-hidden="true" strokeWidth={1.75} />{t('owner.tools.noneWaiting')}</p>
          : <><ul className="oc-approvals">{waiting.map(item => <Approval key={item.approval_id} waiting={item}
            decidable={decidable.get(item.approval_id)} decisions={decisions} />)}</ul>
            {waiting.length >= LIST_LIMIT && <p className="oc-note">{t('owner.tools.waitingMore', { count: f.number(waiting.length) })}</p>}</>}
      </Panel>
      {(data.connections ?? []).length > 0 && <ConnectionKeys keys={data.connections ?? []} />}
      {ranOut.length > 0 && <Panel title={t(`owner.tools.ranOut.${range}` as MessageKey)} aside={<span className="oc-panel-note">{t('owner.tools.ranOutNote')}</span>}>
        <ul className="oc-approvals">{ranOut.map(item => <RanOut key={item.approval_id} approval={item} />)}</ul>
        {ranOut.length >= LIST_LIMIT && <p className="oc-note">{t('owner.tools.waitingMore', { count: f.number(ranOut.length) })}</p>}
      </Panel>}
      {data.unknown_writes.length > 0 && <Panel title={t('owner.tools.unknownTitle')} aside={<span className="oc-panel-note">{t('owner.tools.unknownNote')}</span>}>
        <ul className="oc-needs">{data.unknown_writes.map(item => <li key={item.op_id} className="oc-need oc-need--bad">
          <TriangleAlert aria-hidden="true" strokeWidth={1.75} />
          <div><span className="oc-need-title">{t('owner.tools.unknownItem', { tool: item.tool })}</span>
            <span className="oc-need-meta">{f.when(item.admitted_at ?? item.created_at)} · <span className="oc-mono">{item.op_id}</span></span></div>
        </li>)}</ul>
        <p className="oc-note">{t('owner.tools.unknownHow')}</p>
      </Panel>}
      <Panel title={t(`owner.tools.table.${range}` as MessageKey)} aside={<span className="oc-panel-note">{t('owner.tools.tableNote')}</span>}>
        {data.tools.length === 0 ? <Nothing>{t('owner.tools.none')}</Nothing> : <div className="oc-table-wrap"><table className="oc-table">
          <thead><tr><th scope="col">{t('owner.tools.tool')}</th><th scope="col" className="oc-end">{t('owner.tools.calls')}</th>
            <th scope="col">{t('owner.tools.reads')}</th><th scope="col">{t('owner.tools.writes')}</th><th scope="col" className="oc-end">{t('owner.tools.refused')}</th>
            <th scope="col" className="oc-end">{t('owner.tools.time')}</th></tr></thead>
          <tbody>{data.tools.map(row => <tr key={row.tool}>
            <td><span className="oc-mono">{row.tool}</span>{row.effect && <span className="oc-cell-note">{t(`owner.effect.${row.effect}` as MessageKey)}</span>}</td>
            <td className="oc-end oc-num">{f.number(row.calls)}</td>
            <td>{Object.entries(row.reads).map(([outcome, count]) => <span key={outcome} className="oc-pill">
              {t(`owner.outcome.${outcome}` as MessageKey)} <span className="oc-num">{f.number(count)}</span></span>)}</td>
            <td>{Object.entries(row.writes).map(([status, count]) => <span key={status} className={`oc-pill${status === 'unknown' || status === 'failed' ? ' oc-pill--bad' : ''}`}>
              {t(`owner.write.${status}` as MessageKey)} <span className="oc-num">{f.number(count)}</span></span>)}</td>
            <td className="oc-end oc-num">{row.refused ? f.number(row.refused) : ''}</td>
            <td className="oc-end oc-num">{f.seconds(row.write_avg_ms)}</td>
          </tr>)}</tbody></table></div>}
        <p className="oc-note">{t('owner.tools.readTime')} <Link to="/conversations" className="oc-panel-link">{t('owner.tools.seeConversations')}</Link></p>
      </Panel>
    </div>}
  </>;
}
