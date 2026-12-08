import { useCallback, useEffect, useMemo, useRef, type MutableRefObject } from "react";

/**
 * Voice level helpers for SpeakingRing.
 * Both return a ref whose `.current` is a number from 0 (silent) to 1 (loud).
 * Pass that ref to <AgentAvatar levelRef={...}> or <SpeakingRing levelRef={...}>.
 */

let sharedContext: AudioContext | null = null;
const getContext = () => (sharedContext ??= new AudioContext());

// A media element can only be connected to Web Audio once, so the node is cached per element.
const mediaNodes = new WeakMap<HTMLMediaElement, MediaElementAudioSourceNode>();
function nodeForElement(ctx: AudioContext, el: HTMLMediaElement) {
  let node = mediaNodes.get(el);
  if (!node) {
    node = ctx.createMediaElementSource(el);
    node.connect(ctx.destination); // keep the audio audible
    mediaNodes.set(el, node);
  }
  return node;
}

/**
 * Level from real audio: the agent's voice playing in an <audio> element (text-to-speech),
 * or a MediaStream (for example a WebRTC voice call). Browsers only start audio after a user
 * gesture, so create or play the audio from a click handler.
 */
export function useAudioLevel(source: HTMLMediaElement | MediaStream | null) {
  const level = useRef(0);

  useEffect(() => {
    if (!source) return;
    const ctx = getContext();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 512;

    const isStream = typeof MediaStream !== "undefined" && source instanceof MediaStream;
    const node = isStream ? ctx.createMediaStreamSource(source as MediaStream) : nodeForElement(ctx, source as HTMLMediaElement);
    node.connect(analyser); // tap only; a stream is not sent to the speakers (no echo)

    const samples = new Float32Array(analyser.fftSize);
    let raf = 0;
    const tick = () => {
      raf = requestAnimationFrame(tick);
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
      const rms = Math.sqrt(sum / samples.length); // speech is roughly 0.02 to 0.25
      level.current = Math.min(1, rms * 4.5);
    };
    void ctx.resume();
    raf = requestAnimationFrame(tick);

    return () => {
      cancelAnimationFrame(raf);
      try {
        node.disconnect(analyser);
        if (isStream) node.disconnect();
      } catch {
        /* already disconnected */
      }
      level.current = 0;
    };
  }, [source]);

  return level;
}

/**
 * Level for text-only answers, where there is no audio. Call `bump(chunk)` every time a chunk
 * of the streamed answer arrives; the level jumps up and fades out over about 0.7 s, so a fast
 * stream looks like lively speech and a pause looks like a pause. There is no timer or loop:
 * the fade is worked out whenever the level is read (SpeakingRing reads it every frame).
 */
export function useTextLevel() {
  const store = useRef({ value: 0, at: 0 });

  const levelRef = useMemo<MutableRefObject<number>>(
    () => ({
      get current() {
        const s = store.current;
        const now = performance.now();
        s.value = Math.max(0, s.value - ((now - s.at) / 1000) * 1.4);
        s.at = now;
        return s.value;
      },
      set current(v: number) {
        store.current.value = Math.max(0, Math.min(1, v));
        store.current.at = performance.now();
      },
    }),
    [],
  );

  const bump = useCallback(
    (chunk = "") => {
      levelRef.current = levelRef.current + 0.12 + Math.min(chunk.length, 40) * 0.01;
    },
    [levelRef],
  );

  return { levelRef, bump };
}
