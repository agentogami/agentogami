import type { ReactNode } from "react";
import "./ops.css";

/** Shared operate-screen primitives: a card with a title row, status badges, quoted-untrusted blocks and verbatim error boxes.
 * They are built from the foundation's `ui-card` and `ui-badge` (REVIEW.md Phase A, A3), not the earlier mono-capitals plate. */

export function Group({
  title,
  right,
  children,
  id,
}: {
  title: string;
  right?: ReactNode;
  children: ReactNode;
  id?: string;
}) {
  return (
    <section id={id} className="ui-card ops-group">
      <div className="ops-group-head">
        <div className="ops-group-title">{title}</div>
        {right != null && <div className="ops-group-right">{right}</div>}
      </div>
      <div className="ops-group-body">{children}</div>
    </section>
  );
}

export type ChipTone = "ok" | "warn" | "bad" | "acc" | "dim";

const BADGE: Record<ChipTone, string> = {
  ok: "success",
  warn: "warning",
  bad: "danger",
  acc: "brand",
  dim: "neutral",
};

/** A status badge. The ok, warn and bad tones carry a mark (check, exclamation, cross), so colour is never the only signal. */
export function Chip({ tone, children }: { tone: ChipTone; children: ReactNode }) {
  return <span className={`ui-badge ui-badge--${BADGE[tone]}${tone === "ok" || tone === "warn" || tone === "bad" ? " ui-badge--mark" : ""}`}>{children}</span>;
}

/** Server error strings contain the fix — ALWAYS verbatim (PLATFORM-CONTRACTS
 * §5.4 rule 3). */
export function ErrBox({ text }: { text: string }) {
  if (!text) return null;
  return (
    <p dir="auto" className="ops-err">
      {text}
    </p>
  );
}

/** Untrusted third-party text — quoted, cited, never obeyed (EVAL-CONTRACT §7
 * / BRAIN-SPEC §3.5). Plain text only; React escaping is the whole point. */
export function Quote({ src, children }: { src: string; children: ReactNode }) {
  return (
    <div className="ops-quote">
      <span className="ops-quote-src">{src}</span>
      {children}
    </div>
  );
}

export function Pre({ text, label }: { text: string; label?: string }) {
  return (
    <div>
      {label && <div className="ops-pre-label">{label}</div>}
      <pre dir="ltr" className="mono ops-pre">
        {text}
      </pre>
    </div>
  );
}
