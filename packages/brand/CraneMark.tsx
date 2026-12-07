import type { SVGProps } from "react";
import type { MarkState } from "./BrandMark";

export type CraneMarkProps = {
  size?: number;
  state?: MarkState;
  mono?: boolean;
  title?: string;
} & Omit<SVGProps<SVGSVGElement>, "children" | "title">;

/**
 * Agentogami secondary illustration: the folded paper crane (8 facets; its head is the live agent).
 * Used as complementary hero/empty-state art alongside the primary folded-a BrandMark.
 */
export function CraneMark({ size = 48, state = "static", mono = false, title, className, ...rest }: CraneMarkProps) {
  return (
    <svg
      viewBox="0 0 64 64"
      width={size}
      height={size}
      className={`bm bm-crane${className ? ` ${className}` : ""}`}
      data-state={state}
      data-mono={mono ? "" : undefined}
      role={title ? "img" : undefined}
      aria-label={title || undefined}
      aria-hidden={title ? undefined : true}
      focusable="false"
      {...rest}
    >
      <circle className="bm-halo" cx="59" cy="19.5" r="4.5" />
      <polygon className="bm-burst" points="59,12.5 66,19.5 59,26.5 52,19.5" />
      <g className="bm-wingb">
        <polygon className="bm-pd" points="33,37 47,9 42,37" />
      </g>
      <g className="bm-tail">
        <polygon className="bm-pl" points="16,41 2,27 23,43" />
      </g>
      <g className="bm-crane-body">
        <polygon className="bm-pl" points="16,41 34,31 47,41" />
        <polygon className="bm-pd" points="16,41 47,41 31,51" />
      </g>
      <g className="bm-neck">
        <polygon className="bm-pl" points="42,43 57,15 48,41" />
      </g>
      <g className="bm-wingf">
        <polygon className="bm-pl" points="25,39 17,5 33,38" />
        <polygon className="bm-pd" points="17,5 40,39 33,38" />
      </g>
      <g className="bm-agent">
        <polygon className="bm-al" points="57,15 63.5,22 57.5,20.5" />
        <polygon className="bm-ad" points="57,15 57.5,20.5 55,20" />
      </g>
    </svg>
  );
}
