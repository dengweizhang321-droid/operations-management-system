import { useEffect, useRef, useState } from "react";

const IMMEDIATE_THRESHOLD = 24;
const INITIAL_BURST_SLICE = 16;
const MIN_STEP = 6;
const MAX_STEP = 36;

export function adjustCodePointBoundary(text: string, index: number): number {
  if (index <= 0) return 0;
  if (index >= text.length) return text.length;
  const code = text.charCodeAt(index - 1);
  if (code >= 0xd800 && code <= 0xdbff && index < text.length) {
    return index + 1;
  }
  return index;
}

/**
 * Compute the next visible slice length when streaming AI text.
 * - Small incremental deltas (<= 24 chars) render immediately with 0ms delay.
 * - Large proxy/batch bursts show the first visible words immediately on Frame 0,
 *   then glide smoothly via requestAnimationFrame without falling behind.
 */
export function nextStreamRevealLength(
  shown: number,
  target: number,
  immediateThreshold = IMMEDIATE_THRESHOLD,
): number {
  if (target <= 0) return 0;
  if (target <= shown) return target;
  const remaining = target - shown;
  if (remaining <= immediateThreshold) return target;
  if (shown === 0) return Math.min(target, INITIAL_BURST_SLICE);
  const step = Math.max(MIN_STEP, Math.min(MAX_STEP, Math.ceil(remaining / 6)));
  return Math.min(target, shown + step);
}

function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return true;
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}

export function useProgressiveStreamText(target: string, active: boolean): string {
  const [shownLength, setShownLength] = useState<number>(() =>
    active ? adjustCodePointBoundary(target, nextStreamRevealLength(0, target.length)) : target.length,
  );
  const shownRef = useRef(shownLength);
  shownRef.current = shownLength;

  useEffect(() => {
    if (!active || prefersReducedMotion() || typeof requestAnimationFrame !== "function") {
      setShownLength(target.length);
      return;
    }
    const current = shownRef.current;
    if (target.length <= current || target.length - current <= IMMEDIATE_THRESHOLD) {
      if (current !== target.length) setShownLength(target.length);
      return;
    }
    let rafId = 0;
    const tick = () => {
      const nextRaw = nextStreamRevealLength(shownRef.current, target.length);
      const next = adjustCodePointBoundary(target, nextRaw);
      shownRef.current = next;
      setShownLength(next);
      if (next < target.length) {
        rafId = requestAnimationFrame(tick);
      }
    };
    if (current === 0) {
      const initial = adjustCodePointBoundary(target, nextStreamRevealLength(0, target.length));
      shownRef.current = initial;
      setShownLength(initial);
      if (initial < target.length) {
        rafId = requestAnimationFrame(tick);
      }
    } else {
      rafId = requestAnimationFrame(tick);
    }
    return () => {
      if (rafId) cancelAnimationFrame(rafId);
    };
  }, [target, active]);

  if (!active || shownLength >= target.length) return target;
  if (target.length - shownLength <= IMMEDIATE_THRESHOLD) return target;
  const effective = shownLength === 0
    ? adjustCodePointBoundary(target, nextStreamRevealLength(0, target.length))
    : adjustCodePointBoundary(target, shownLength);
  return target.slice(0, effective);
}
