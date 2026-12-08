// the answers the owner flagged and the ones visitors rated down, as they will leave in the file for Agentogami (names,
// emails and phone numbers already removed by the host). The owner reads them here, then takes the file and uploads it in
// Studio; nothing is sent from this agent anywhere.
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { Download, ShieldCheck } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { ErrorState } from '../../components/ui/primitives';
import { consoleApi, type FlagItem } from '../api';
import { Nothing, PageHeader, Panel, Skeleton, channelKey, useCount, useFormat } from '../parts';

function Item({ item }: { item: FlagItem }) {
  const t = useText();
  const f = useFormat();
  return <li className="oc-review oc-flag-item">
    <div className="oc-review-head"><span className={item.rating === 'down' ? 'oc-tone-danger' : 'oc-tone-warning'}>
      {t(item.rating === 'flag' ? 'owner.rating.flagByYou' : 'owner.rating.down')}</span>
      <span className="oc-note">{t(channelKey(item.channel))}{item.at ? ` · ${f.when(item.at)}` : ''}</span></div>
    <div className="oc-bubble oc-bubble--person" dir="auto">{item.question}</div>
    <div className="oc-bubble oc-bubble--agent" dir="auto">{item.answer || t('owner.flags.noAnswer')}</div>
    {item.right_answer ? <blockquote className="oc-quote oc-quote--right"><span className="oc-quote-label">{t('owner.flags.right')}</span>
      <span dir="auto">{item.right_answer}</span></blockquote>
      : <p className="oc-note">{t('owner.flags.noRight')}</p>}
    {item.comment && <blockquote className="oc-quote"><span className="oc-quote-label">{t('owner.conv.comment')}</span>
      <span dir="auto">{item.comment}</span></blockquote>}
    {item.conversation && <Link to={`/conversations/${item.conversation}`} className="oc-panel-link">
      {t(item.right_answer ? 'owner.quality.open' : 'owner.flags.addRight' as MessageKey)}</Link>}
  </li>;
}

export function FlagsScreen() {
  const t = useText();
  const count = useCount();
  const flags = useQuery({ queryKey: ['flags'], queryFn: consoleApi.flags, refetchInterval: 60_000 });
  const items = flags.data?.items ?? [];
  const raised = items.filter(item => item.right_answer).length;
  return <>
    <PageHeader title={t('owner.nav.flags')} subtitle={t('owner.flags.subtitle')}>
      {items.length > 0 && <a href={consoleApi.flagsFile()} download className="ui-button ui-button--primary">
        <Download aria-hidden="true" strokeWidth={1.75} />{t('owner.flags.export')}</a>}
    </PageHeader>
    {flags.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {flags.isPending && <Skeleton rows={4} />}
    {flags.data && <div className="oc-stack">
      <p className="oc-calm"><ShieldCheck aria-hidden="true" strokeWidth={1.75} />{t('owner.flags.removed')}</p>
      <Panel title={count('owner.flags.count', items.length)}
        aside={items.length > 0 ? <span className="oc-panel-note">{count('owner.flags.raised', raised)}</span> : undefined}>
        {items.length === 0 ? <Nothing>{t('owner.flags.none')}</Nothing>
          : <ul className="oc-reviews">{items.map(item => <Item key={item.id} item={item} />)}</ul>}
      </Panel>
      <p className="oc-note">{t('owner.flags.how')}</p>
    </div>}
  </>;
}
