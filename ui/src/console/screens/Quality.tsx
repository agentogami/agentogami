import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { FlaskConical } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { ErrorState, IconTile } from '../../components/ui/primitives';
import { consoleApi } from '../api';
import { StackedBars } from '../charts';
import { zone } from '../format';
import { Fact, Figure, Nothing, PageHeader, Panel, RangePicker, Skeleton, channelKey, useCount, useFormat, useRange } from '../parts';

const qualityDays = { week: 7, month: 30 } as const;  // ratings per day: the screen starts at a week

export function QualityScreen() {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const [chosen, setRange] = useRange();
  const range = chosen === 'day' ? 'week' : chosen;
  const days = qualityDays[range];
  const tz = zone();
  const quality = useQuery({ queryKey: ['quality', days, tz], queryFn: () => consoleApi.quality(days, tz), refetchInterval: 60_000 });
  const data = quality.data;
  return <>
    <PageHeader title={t('owner.nav.quality')} subtitle={t('owner.quality.subtitle')}><RangePicker value={range} onChange={setRange} choices={['week', 'month']} /></PageHeader>
    {quality.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {quality.isPending && <Skeleton rows={4} />}
    {data && <div className="oc-stack">
      <div className="oc-two">
        <Panel title={t('owner.quality.ratings')}>
          <Figure value={data.satisfaction === null ? '—' : f.percent(data.satisfaction)}
            note={data.satisfaction === null ? t('owner.quality.noRatings') : count('owner.quality.helpful', data.ratings.up + data.ratings.down)} />
          <StackedBars labels={data.daily.map(day => f.day(day.day))} label={t('owner.quality.chart')} height={140} integer
            tick={value => f.number(value)} stacks={[
            { key: 'up', label: t('owner.quality.up'), values: data.daily.map(day => day.up), tone: 3 },
            { key: 'down', label: t('owner.quality.down'), values: data.daily.map(day => day.down), tone: 4 },
            { key: 'flag', label: t('owner.quality.flagged'), values: data.daily.map(day => day.flag), tone: 5 }]}
            describe={index => t('owner.quality.tip', { day: f.day(data.daily[index].day), up: f.number(data.daily[index].up),
              down: f.number(data.daily[index].down) })} />
        </Panel>
        <Panel title={t('owner.quality.tests')}>
          <div className="oc-tests"><IconTile icon={FlaskConical} />
            {data.tests ? <div><p className="oc-tests-line">{count('owner.quality.testsCount', data.tests.cases)}</p>
              <p className="oc-note">{t('owner.quality.testsNote')}</p></div>
              : <div><p className="oc-tests-line">{t('owner.quality.noTests')}</p><p className="oc-note">{t('owner.quality.noTestsNote')}</p></div>}
          </div>
          {data.tests && <div className="oc-facts">
            {data.tests.set_version && <Fact label={t('owner.quality.set')} value={<span className="oc-mono">{data.tests.set_version.slice(0, 12)}</span>} />}
            {data.tests.left_out > 0 && <Fact label={t('owner.quality.leftOut')} value={f.number(data.tests.left_out)} />}
          </div>}
        </Panel>
      </div>
      <Panel title={t('owner.quality.review')} aside={<span className="oc-panel-note">{t('owner.quality.reviewNote')}</span>}>
        {data.review.length === 0 ? <Nothing>{t('owner.quality.nothingToReview')}</Nothing> : <ul className="oc-reviews">{data.review.map(item => <li key={`${item.run_id}-${item.created_at}`} className="oc-review">
          <div className="oc-review-head"><span className={item.rating === 'down' ? 'oc-tone-danger' : 'oc-tone-warning'}>{t(`owner.rating.${item.rating}` as MessageKey)}</span>
            <span className="oc-note">{t(channelKey(item.channel))} · {f.when(item.created_at)}</span></div>
          {item.untrusted_comment && <blockquote className="oc-quote"><span className="oc-quote-label">{t('owner.conv.comment')}</span>
            <span dir="auto">{item.untrusted_comment}</span></blockquote>}
          {item.conversation && <Link to={`/conversations/${item.conversation}`} className="oc-panel-link">{t('owner.quality.open')}</Link>}
        </li>)}</ul>}
      </Panel>
    </div>}
  </>;
}
