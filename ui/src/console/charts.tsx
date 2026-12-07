import { useId, useState, type ReactNode } from 'react';

// The console's charts, drawn in SVG with the design kit's chart tokens (components.md "Charts"): the first series in
// chart-1 (teal), grid lines in the border colour, labels in the subtle text colour. They move only when the owner points
// at them (the kit's motion rule). Each has a text alternative; the numbers are also written out on the page. A
// right-to-left page mirrors the drawing (console.css), so time reads from the right like the axis labels.

const W = 600;

/** The top of the axis: a round number at or above `value`. Counts get whole numbers, so the middle line is whole too. */
export function niceMax(value: number, integer = false): number {
  if (value <= 0) return integer ? 2 : 1;
  const power = 10 ** Math.floor(Math.log10(value));
  if (integer && power >= 1) return Math.max(2, ([2, 4, 6, 8, 10].find(step => step * power >= value) ?? 10) * power);
  return ([1, 2, 2.5, 5, 10].find(step => step * power >= value) ?? 10) * power;
}

type Tip = { index: number } | null;

function useTip(count: number): [Tip, (event: React.PointerEvent<SVGSVGElement>) => void, () => void] {
  const [tip, setTip] = useState<Tip>(null);
  const move = (event: React.PointerEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    const ltr = getComputedStyle(event.currentTarget).direction !== 'rtl';
    const share = (event.clientX - box.left) / Math.max(box.width, 1);
    const index = Math.round((ltr ? share : 1 - share) * (count - 1));
    setTip({ index: Math.max(0, Math.min(count - 1, index)) });
  };
  return [tip, move, () => setTip(null)];
}

/** The frame every chart shares: the value axis (when `tick` names its numbers), the drawing, the time axis below it. */
function Frame({ top, tick, labels, children, after }: {
  top: number; tick?: (value: number) => string; labels: string[]; children: ReactNode; after?: ReactNode;
}) {
  return <figure className="oc-chart">
    <div className={tick ? 'oc-chart-plot' : 'oc-chart-plot oc-chart-plot--bare'}>
      {tick && <span className="oc-chart-y" aria-hidden="true"><span>{tick(top)}</span><span>{tick(top / 2)}</span><span>{tick(0)}</span></span>}
      <div className="oc-chart-area">{children}</div>
      {tick && <span aria-hidden="true" />}
      <div className="oc-chart-x" aria-hidden="true">
        {labels.length > 0 && <><span>{labels[0]}</span>{labels.length > 2 && <span>{labels[Math.floor(labels.length / 2)]}</span>}
          {labels.length > 1 && <span>{labels[labels.length - 1]}</span>}</>}
      </div>
    </div>
    {after}
  </figure>;
}

/** An area under a line, for a count over time (turns, calls). */
export function AreaChart({ values, labels, label, describe, tick, integer = false, height = 180 }: {
  values: number[]; labels: string[]; label: string; describe: (value: number, label: string) => string;
  tick?: (value: number) => string; integer?: boolean; height?: number;
}) {
  const id = useId();
  const [tip, move, leave] = useTip(values.length);
  const top = niceMax(Math.max(...values, 0), integer);
  const H = height, pad = 8;
  const x = (i: number) => values.length < 2 ? W / 2 : (W * i) / (values.length - 1);
  const y = (v: number) => H - pad - ((H - 2 * pad) * v) / top;
  const line = values.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join('');
  const area = values.length ? `${line}L${x(values.length - 1).toFixed(1)},${H - pad}L${x(0).toFixed(1)},${H - pad}Z` : '';
  return <Frame top={top} tick={tick} labels={labels}>
    <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label} className="oc-chart-svg oc-chart-svg--area"
      onPointerMove={move} onPointerLeave={leave}>
      <defs><linearGradient id={`${id}-fill`} x1="0" y1="0" x2="0" y2="1">
        <stop offset="0" className="oc-stop-strong" /><stop offset="1" className="oc-stop-faint" /></linearGradient></defs>
      {[0, 0.5, 1].map(f => <line key={f} x1="0" x2={W} y1={y(top * f)} y2={y(top * f)} className="oc-grid" vectorEffect="non-scaling-stroke" />)}
      <path d={area} fill={`url(#${id}-fill)`} />
      <path d={line} className="oc-line" vectorEffect="non-scaling-stroke" />
      {tip && <line x1={x(tip.index)} x2={x(tip.index)} y1={pad} y2={H - pad} className="oc-guide" vectorEffect="non-scaling-stroke" />}
    </svg>
    {tip && <span className="oc-tip" role="status">{describe(values[tip.index], labels[tip.index])}</span>}
  </Frame>;
}

/** Bars, for an amount per bucket, with a limit (the day budget). The limit is drawn across when it is near the bars; far
 * above them it would flatten every bar, so then only its label shows. `floor` is the smallest top of the axis. */
export function BarChart({ values, labels, label, describe, tick, limit, limitLabel, floor = 0, height = 160 }: {
  values: number[]; labels: string[]; label: string; describe: (value: number, label: string) => string;
  tick?: (value: number) => string; limit?: number | null; limitLabel?: string; floor?: number; height?: number;
}) {
  const [tip, move, leave] = useTip(values.length);
  const most = Math.max(...values, 0);
  const drawn = !!limit && limit <= 2 * most;
  const top = niceMax(Math.max(most, drawn ? limit : 0, floor));
  const H = height, pad = 6;
  const slot = W / Math.max(values.length, 1);
  const width = Math.max(2, slot * 0.62);
  const y = (v: number) => H - pad - ((H - 2 * pad) * v) / top;
  return <Frame top={top} tick={tick} labels={labels}>
    <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label} className="oc-chart-svg"
      onPointerMove={move} onPointerLeave={leave}>
      {[0, 0.5, 1].map(f => <line key={f} x1="0" x2={W} y1={y(top * f)} y2={y(top * f)} className="oc-grid" vectorEffect="non-scaling-stroke" />)}
      {values.map((v, i) => <rect key={i} x={i * slot + (slot - width) / 2} width={width} y={y(v)} height={Math.max(0, H - pad - y(v))} rx="2"
        className={`oc-bar${tip?.index === i ? ' is-active' : ''}`} />)}
      {drawn ? <line x1="0" x2={W} y1={y(limit)} y2={y(limit)} className="oc-limit" vectorEffect="non-scaling-stroke" /> : null}
    </svg>
    {limit && limitLabel ? <span className="oc-limit-label" aria-hidden="true">{limitLabel}</span> : null}
    {tip && <span className="oc-tip" role="status">{describe(values[tip.index], labels[tip.index])}</span>}
  </Frame>;
}

export type Stack = { key: string; label: string; values: number[]; tone: 1 | 2 | 3 | 4 | 5 };

/** Stacked bars, for the token kinds per day or the ratings per day. */
export function StackedBars({ stacks, labels, label, describe, tick, integer = false, height = 180 }: {
  stacks: Stack[]; labels: string[]; label: string; describe: (index: number) => string;
  tick?: (value: number) => string; integer?: boolean; height?: number;
}) {
  const count = labels.length;
  const [tip, move, leave] = useTip(count);
  const totals = labels.map((_, i) => stacks.reduce((sum, stack) => sum + (stack.values[i] ?? 0), 0));
  const top = niceMax(Math.max(...totals, 0), integer);
  const H = height, pad = 6;
  const slot = W / Math.max(count, 1);
  const width = Math.max(2, slot * 0.62);
  const h = (v: number) => ((H - 2 * pad) * v) / top;
  return <Frame top={top} tick={tick} labels={labels}
    after={<Legend items={stacks.map(stack => ({ label: stack.label, tone: stack.tone }))} />}>
    <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label} className="oc-chart-svg"
      onPointerMove={move} onPointerLeave={leave}>
      {[0, 0.5, 1].map(f => <line key={f} x1="0" x2={W} y1={H - pad - h(top * f)} y2={H - pad - h(top * f)} className="oc-grid" vectorEffect="non-scaling-stroke" />)}
      {labels.map((_, i) => {
        let base = H - pad;
        return <g key={i} className={tip?.index === i ? 'is-active' : undefined}>
          {stacks.map(stack => {
            const size = h(stack.values[i] ?? 0);
            base -= size;
            return <rect key={stack.key} x={i * slot + (slot - width) / 2} width={width} y={base} height={size} className={`oc-seg oc-c${stack.tone}`} />;
          })}
        </g>;
      })}
    </svg>
    {tip && <span className="oc-tip" role="status">{describe(tip.index)}</span>}
  </Frame>;
}

export function Legend({ items }: { items: { label: string; tone: 1 | 2 | 3 | 4 | 5; value?: ReactNode }[] }) {
  return <ul className="oc-legend">{items.map(item => <li key={item.label}><span className={`oc-swatch oc-c${item.tone}`} aria-hidden="true" />
    <span>{item.label}</span>{item.value !== undefined && <span className="oc-legend-value">{item.value}</span>}</li>)}</ul>;
}

/** How long the calls took: one bar per second, the median and the 95th percentile marked. */
export function Histogram({ bins, p50, p95, label, marks }: {
  bins: number[]; p50: number | null; p95: number | null; label: string; marks: { p50: string; p95: string; axis: string[] };
}) {
  const top = Math.max(...bins, 1);
  const H = 72, slot = W / Math.max(bins.length, 1);
  const at = (ms: number | null) => ms === null ? null : Math.min(W, (ms / 1000) * slot);
  return <figure className="oc-chart oc-chart--small">
    <div className="oc-chart-plot oc-chart-plot--bare">
      <div className="oc-chart-area">
        <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label} className="oc-chart-svg oc-chart-svg--small">
          {bins.map((count, i) => <rect key={i} x={i * slot + 2} width={slot - 4} y={H - (H * count) / top} height={(H * count) / top} rx="2"
            className="oc-bar" />)}
          {[p50, p95].map((ms, i) => at(ms) === null ? null
            : <line key={i} x1={at(ms)!} x2={at(ms)!} y1="0" y2={H} className={i ? 'oc-mark oc-mark--far' : 'oc-mark'} vectorEffect="non-scaling-stroke" />)}
        </svg>
      </div>
      <div className="oc-chart-x" aria-hidden="true">{marks.axis.map(text => <span key={text}>{text}</span>)}</div>
    </div>
    <div className="oc-marks">{p50 !== null && <span><span className="oc-mark-key" aria-hidden="true" />{marks.p50}</span>}
      {p95 !== null && <span><span className="oc-mark-key oc-mark-key--far" aria-hidden="true" />{marks.p95}</span>}</div>
  </figure>;
}

/** A share of a whole on one track (the day budget used). */
export function Meter({ value, max, label, tone = 'primary' }: { value: number; max: number; label: string; tone?: 'primary' | 'warning' | 'danger' }) {
  const share = max > 0 ? Math.min(1, value / max) : 0;
  return <svg viewBox="0 0 100 8" preserveAspectRatio="none" role="img" aria-label={label} className="oc-meter">
    <rect x="0" y="0" width="100" height="8" rx="4" className="oc-meter-track" />
    <rect x="0" y="0" width={Math.max(share * 100, share > 0 ? 1.5 : 0)} height="8" rx="4" className={`oc-meter-fill oc-meter-fill--${tone}`} />
  </svg>;
}

/** Parts of a whole on one track (tokens by kind). */
export function ShareBar({ parts, label }: { parts: { key: string; value: number; tone: 1 | 2 | 3 | 4 | 5 }[]; label: string }) {
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  let start = 0;
  return <svg viewBox="0 0 100 10" preserveAspectRatio="none" role="img" aria-label={label} className="oc-share">
    <rect x="0" y="0" width="100" height="10" rx="5" className="oc-meter-track" />
    {total > 0 && parts.map(part => {
      const width = (part.value / total) * 100;
      const rect = <rect key={part.key} x={start} y="0" width={width} height="10" className={`oc-seg oc-c${part.tone}`} />;
      start += width;
      return rect;
    })}
  </svg>;
}
