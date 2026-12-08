import { BrandMark, type MarkState } from "./BrandMark";

export type LogoProps = {
  /** Height of the mark in px. The name is sized from it (0.8x) with a 0.32x gap. */
  height?: number;
  /** Product name shown as the wordmark. */
  name?: string;
  /** Motion state of the mark, e.g. "reveal" once on the sign-in screen. */
  state?: MarkState;
  /** Show only the mark, for tight spaces such as a collapsed sidebar. */
  markOnly?: boolean;
  className?: string;
};

/** Mark + wordmark lockup. The wordmark is live text in Mona Sans, so it stays crisp and translatable. */
export function Logo({ height = 28, name = "agentogami", state = "static", markOnly = false, className }: LogoProps) {
  return (
    <span className={`bm-logo${className ? ` ${className}` : ""}`} style={{ gap: Math.round(height * 0.32) }}>
      <BrandMark size={height} state={state} title={markOnly ? name : undefined} />
      {!markOnly && (
        <span className="bm-wordmark" style={{ fontSize: Math.round(height * 0.8) }}>
          {name}
        </span>
      )}
    </span>
  );
}
