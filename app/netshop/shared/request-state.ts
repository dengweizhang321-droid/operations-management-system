"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { clearViewCache, readViewSnapshot, writeViewSnapshot } from "@/lib/http/view-cache";

export type ReadStatus = "loading" | "ready" | "empty" | "error" | "version_changed";
export class InsightReadError extends Error {
  constructor(readonly code: string, message: string) { super(message); }
}

/** Generation fence remains effective even when a mock/upstream ignores abort. */
export class ScopedReadGate {
  private generation = 0;
  private controller: AbortController | null = null;
  begin(scope: string) {
    this.controller?.abort();
    const controller = new AbortController(); this.controller = controller;
    const generation = ++this.generation;
    return { scope, signal: controller.signal, current: () => generation === this.generation && !controller.signal.aborted };
  }
  cancel() { this.generation++; this.controller?.abort(); this.controller = null; }
}

export type ScopedReadOptions = {
  /** Retain previous rendered data while a new scope loads under the same authority/retainKey. */
  retainKey?: string;
  /** Optional session/memory SWR snapshot cache specification (principal-isolated). */
  cache?: { principalKey: string; namespace: string; scopeKey: string };
};

const hasContent = () => false;
export function useScopedRead<T>(
  scope: string,
  load: (signal: AbortSignal) => Promise<T>,
  isEmpty: (data: T) => boolean = hasContent,
  options?: ScopedReadOptions,
): { scope: string; status: ReadStatus; data: T | null; error: string; refreshing?: boolean; refresh: () => void } {
  const gate = useRef(new ScopedReadGate());
  const retainKey = options?.retainKey;
  const cachePrincipal = options?.cache?.principalKey ?? "";
  const cacheNs = options?.cache?.namespace ?? "";
  const cacheScope = options?.cache?.scopeKey ?? "";
  const lastGoodRef = useRef<{ retainKey: string; data: T; status: ReadStatus } | null>(null);
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState<{
    scope: string;
    retainedFor: string;
    status: ReadStatus;
    data: T | null;
    error: string;
    refreshing?: boolean;
  }>(() => {
    if (cachePrincipal && cacheNs && cacheScope) {
      const snap = readViewSnapshot<T>(cachePrincipal, cacheNs, cacheScope);
      if (snap) {
        return {
          scope,
          retainedFor: retainKey ?? "",
          status: isEmpty(snap.value) ? "empty" : "ready",
          data: snap.value,
          error: "",
          refreshing: true,
        };
      }
    }
    return { scope: "", retainedFor: "", status: "loading", data: null, error: "", refreshing: false };
  });
  useEffect(() => {
    const currentGate = gate.current;
    const request = currentGate.begin(scope);
    const cached = cachePrincipal && cacheNs && cacheScope
      ? readViewSnapshot<T>(cachePrincipal, cacheNs, cacheScope)
      : null;
    void (async () => {
      if (cached) {
        setState({
          scope,
          retainedFor: retainKey ?? "",
          status: isEmpty(cached.value) ? "empty" : "ready",
          data: cached.value,
          error: "",
          refreshing: true,
        });
      } else if (retainKey && lastGoodRef.current?.retainKey === retainKey) {
        setState({
          scope,
          retainedFor: retainKey,
          status: lastGoodRef.current.status,
          data: lastGoodRef.current.data,
          error: "",
          refreshing: true,
        });
      } else {
        setState({ scope, retainedFor: "", status: "loading", data: null, error: "", refreshing: false });
      }
      try {
        const data = await load(request.signal);
        if (request.current()) {
          const nextStatus: ReadStatus = isEmpty(data) ? "empty" : "ready";
          if (retainKey) lastGoodRef.current = { retainKey, data, status: nextStatus };
          if (cachePrincipal && cacheNs && cacheScope) writeViewSnapshot(cachePrincipal, cacheNs, cacheScope, data);
          setState({ scope, retainedFor: retainKey ?? "", status: nextStatus, data, error: "", refreshing: false });
        }
      } catch (error) {
        if (request.current()) {
          lastGoodRef.current = null;
          if (cacheNs && error instanceof InsightReadError && (error.code === "access_denied" || error.code === "unauthenticated")) {
            clearViewCache(cacheNs);
          }
          setState({
            scope,
            retainedFor: "",
            status: error instanceof InsightReadError && error.code.endsWith("revision_changed") ? "version_changed" : "error",
            data: null,
            error: error instanceof Error ? error.message : "来源读取失败",
            refreshing: false,
          });
        }
      }
    })();
    return () => currentGate.cancel();
  }, [scope, load, isEmpty, retry, retainKey, cachePrincipal, cacheNs, cacheScope]);
  const refresh = useCallback(() => setRetry(v => v + 1), []);
  // Scope changes take effect during render, before a new effect can run.
  if (state.scope === scope) {
    return {
      scope: state.scope,
      status: state.status,
      data: state.data,
      error: state.error,
      refreshing: state.refreshing,
      refresh,
    };
  }
  if (cachePrincipal && cacheNs && cacheScope) {
    const snap = readViewSnapshot<T>(cachePrincipal, cacheNs, cacheScope);
    if (snap) {
      return { scope, status: (isEmpty(snap.value) ? "empty" : "ready") as ReadStatus, data: snap.value, error: "", refreshing: true, refresh };
    }
  }
  if (retainKey && state.retainedFor === retainKey && state.data !== null) {
    return { scope, status: state.status, data: state.data, error: "", refreshing: true, refresh };
  }
  return { scope, status: "loading" as const, data: null, error: "", refreshing: false, refresh };
}
