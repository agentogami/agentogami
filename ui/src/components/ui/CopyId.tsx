import { useEffect, useState } from 'react';
import { Button } from './primitives';
import './CopyId.css';

/** 05.27: Advanced's Copy ID action. The id is copied, never shown; the page text stays free of raw ids. */
export function CopyId({ value, what }: { value: string; what: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 2000);
    return () => window.clearTimeout(timer);
  }, [copied]);
  async function copy() {
    try { await navigator.clipboard.writeText(value); }
    catch {
      // No clipboard permission: fall back to the selection copy command.
      const box = document.createElement('textarea');
      box.value = value; box.setAttribute('readonly', ''); box.style.position = 'fixed'; box.style.opacity = '0';
      document.body.appendChild(box); box.select();
      try { document.execCommand('copy'); } catch { /* Nothing more to try. */ }
      box.remove();
    }
    setCopied(true);
  }
  return <>
    <Button variant="quiet" aria-label={`Copy ID of ${what}`} onClick={() => void copy()}>{copied ? 'Copied' : 'Copy ID'}</Button>
    <span role="status" className="ui-sr-only">{copied ? `Copied the ID of ${what}` : ''}</span>
  </>;
}
