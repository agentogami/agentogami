import { useId, useLayoutEffect, useRef, useState } from 'react';
import { useText } from '../i18n';
import { Button } from './ui/primitives';
import './ClampedText.css';

/** P78: a long value in a table cell is held to four lines and then offered as Show more / Show less. The button is drawn only when
 * the text is taller than the four lines, so nothing is clipped without a way to read it; it is a real button, so the keyboard
 * reaches it, and `aria-expanded` says whether the text is open. P99: the Versions tab's "You asked" and "From new material" lines
 * use the same clamp, so a long line is never cut mid-word. */
export function ClampedText({ lead, text }: { lead?: string; text: string }) {
  const t = useText();
  const id = useId();
  const [open, setOpen] = useState(false);
  const [clipped, setClipped] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = box.current;
    // Measured while it is held to four lines. The open text keeps the last answer, so its Show less stays put.
    if (!el || open) return undefined;
    const measure = () => setClipped(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [open, lead, text]);
  return <>
    <div id={id} ref={box} dir="auto" className={`spec-clamp bidi-auto${open ? '' : ' spec-clamp--shut'}`}>{lead ? `${lead} ` : null}<span dir="auto" className="bidi-auto">{text}</span></div>
    {clipped && <Button variant="quiet" className="spec-clamp-toggle" aria-controls={id} aria-expanded={open} onClick={() => setOpen(value => !value)}>
      {open ? t('review.showLess') : t('review.showMore')}</Button>}
  </>;
}
