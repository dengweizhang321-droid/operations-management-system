"use client";

type Listener = (activeCount: number) => void;

let activeCount = 0;
const listeners = new Set<Listener>();

function emit(): void {
  for (const listener of listeners) {
    try {
      listener(activeCount);
    } catch {
      // A UI listener failure must never interrupt network transport.
    }
  }
}

export function beginNetworkActivity(): void {
  activeCount += 1;
  emit();
}

export function endNetworkActivity(): void {
  activeCount = Math.max(0, activeCount - 1);
  emit();
}

export function getActiveNetworkCount(): number {
  return activeCount;
}

export function subscribeNetworkActivity(listener: Listener): () => void {
  listeners.add(listener);
  listener(activeCount);
  return () => {
    listeners.delete(listener);
  };
}
