import { useEffect, useId, useRef, type MutableRefObject, type ReactNode } from "react";

/**
 * SpeakingRing
 * The round avatar disc plus its ring. It replaces the design kit's `ring-light` on the agent's
 * avatar: the ring is always lit with a soft glow, like ring-light. While `speaking` is true, the
 * ring's edge turns into a sound wave that travels around the circle: two sine waves moving in
 * opposite directions. The waves get taller and faster as the voice gets louder, and the glow
 * brightens with them.
 *
 * Give it the voice level (0 = silent, 1 = loud) in one of two ways:
 *   levelRef  a ref you update many times a second (useAudioLevel or useTextLevel do this)
 *   level     a plain number prop (fine for demos and tests)
 *
 * Colors come from CSS variables set in brand-motion.css, which point at the design kit's tokens:
 *   --bm-ring-from, --bm-ring-to   gradient along the ring (the design kit's aura colors)
 *   --bm-disc, --bm-disc-edge      the avatar disc
 * It also writes --bm-level (0..1) on its wrapper every frame, which BrandMark uses to make the
 * agent part of the mark beat with the voice.
 */
export type SpeakingRingProps = {
  /** Outer size in px. Under 64 px the ring is drawn heavier so it stays visible. */
  size?: number;
  /** True while the agent is talking or streaming an answer. */
  speaking?: boolean;
  /** Voice level 0..1 as a plain prop. Ignored when levelRef is given. */
  level?: number;
  /** Voice level 0..1 read every frame. Preferred: no re-render per frame. */
  levelRef?: MutableRefObject<number>;
  children?: ReactNode;
  className?: string;
};

const POINTS = 96; // points around the ring
const RADIUS = 50; // ring radius in the 120 x 120 viewBox
const CENTER = 60;

/** One frame of the wave as an SVG path. `amp` is the wave height in viewBox units. */
export function wavePath(t: number, amp: number, phase: number, k1: number, k2: number, speed: number): string {
  let d = "";
  for (let i = 0; i <= POINTS; i++) {
    const a = (i / POINTS) * Math.PI * 2;
    const r =
      RADIUS +
      amp * (0.62 * Math.sin(k1 * a - speed * t + phase) + 0.38 * Math.sin(k2 * a + 1.35 * speed * t + phase * 1.7));
    d += `${i === 0 ? "M" : "L"}${(CENTER + r * Math.cos(a)).toFixed(2)} ${(CENTER + r * Math.sin(a)).toFixed(2)}`;
  }
  return d + "Z";
}

const STILL = wavePath(0, 0, 0, 3, 5, 0);

/** Tuning, in one place. Heights are in viewBox units (ring radius = 50). */
export const WAVE = {
  minHeight: 0.8, // quiet: about 1.6% of the radius
  maxExtraHeight: 5.2, // loud adds this much: about 12% of the radius in total
  baseSpeed: 2.6, // radians per second when quiet
  extraSpeed: 2.2, // added at full volume
  attack: 0.35, // how fast the wave follows a louder voice (0..1 per frame)
  release: 0.08, // how fast it settles when the voice drops
  idleGlow: 0.3, // the lit ring's glow while not speaking (like ring-light)
  glowMin: 0.25, // glow while speaking: glowMin + glowExtra * level
  glowExtra: 0.55,
};

export function SpeakingRing({ size = 36, speaking = false, level, levelRef, children, className }: SpeakingRingProps) {
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const wrap = useRef<HTMLSpanElement>(null);
  const front = useRef<SVGPathElement>(null);
  const back = useRef<SVGPathElement>(null);
  const glow = useRef<SVGPathElement>(null);
  const levelProp = useRef(level ?? 0);
  levelProp.current = level ?? 0;

  useEffect(() => {
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const setStill = () => {
      front.current?.setAttribute("d", STILL);
      back.current?.setAttribute("d", STILL);
      glow.current?.setAttribute("d", STILL);
    };

    if (!speaking || reduce) {
      setStill();
      if (glow.current) glow.current.style.opacity = String(speaking ? 0.45 : WAVE.idleGlow);
      wrap.current?.style.setProperty("--bm-level", speaking ? "0.4" : "0");
      return;
    }

    let raf = 0;
    let smooth = 0;
    const start = performance.now();
    const tick = (now: number) => {
      raf = requestAnimationFrame(tick);
      const t = (now - start) / 1000;
      const raw = levelRef ? levelRef.current : levelProp.current;
      const target = Math.max(0, Math.min(1, raw || 0));
      smooth += (target - smooth) * (target > smooth ? WAVE.attack : WAVE.release);

      const amp = WAVE.minHeight + WAVE.maxExtraHeight * smooth;
      const speed = WAVE.baseSpeed + WAVE.extraSpeed * smooth;
      const d = wavePath(t, amp, 0, 3, 5, speed);
      front.current?.setAttribute("d", d);
      glow.current?.setAttribute("d", d);
      back.current?.setAttribute("d", wavePath(t, amp * 0.7, 2.1, 4, 7, speed));
      if (glow.current) glow.current.style.opacity = String(WAVE.glowMin + WAVE.glowExtra * smooth);
      wrap.current?.style.setProperty("--bm-level", smooth.toFixed(3));
    };
    raf = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(raf);
      setStill();
    };
  }, [speaking, levelRef]);

  const small = size < 64;
  return (
    <span
      ref={wrap}
      className={`bm-ring${className ? ` ${className}` : ""}`}
      data-speaking={speaking ? "true" : undefined}
      style={{ width: size, height: size }}
    >
      <svg className="bm-ring-svg" viewBox="0 0 120 120" width={size} height={size} aria-hidden="true">
        <defs>
          <linearGradient id={`bmg${uid}`} x1="10" y1="110" x2="110" y2="10" gradientUnits="userSpaceOnUse">
            <stop offset="0" style={{ stopColor: "var(--bm-ring-from)" }} />
            <stop offset="1" style={{ stopColor: "var(--bm-ring-to)" }} />
          </linearGradient>
          <filter id={`bmb${uid}`} x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation={small ? 5 : 3.5} />
          </filter>
        </defs>
        <circle className="bm-ring-disc" cx="60" cy="60" r="45" />
        <path
          ref={glow}
          className="bm-ring-glow"
          d={STILL}
          fill="none"
          stroke={`url(#bmg${uid})`}
          strokeWidth={small ? 12 : 6}
          filter={`url(#bmb${uid})`}
          style={{ opacity: WAVE.idleGlow }}
        />
        <path
          ref={back}
          className="bm-ring-back"
          d={STILL}
          fill="none"
          stroke={`url(#bmg${uid})`}
          strokeWidth={small ? 3 : 1.4}
        />
        <path
          ref={front}
          className="bm-ring-front"
          d={STILL}
          fill="none"
          stroke={`url(#bmg${uid})`}
          strokeWidth={small ? 6 : 2.4}
          strokeLinejoin="round"
        />
      </svg>
      <span className="bm-ring-content">{children}</span>
    </span>
  );
}
