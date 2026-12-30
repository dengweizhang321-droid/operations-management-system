"use client";

import { createContext, useContext, useEffect, useMemo, useRef, type ReactNode } from "react";
import type { AiPageDetailsPayload } from "@/lib/ai/page-context";

export type AiPageDetails = AiPageDetailsPayload;
export type AiPageRegistration = { token: object; module: string; view: string; details: AiPageDetails; priority?: number };
const Publisher = createContext<((registration: AiPageRegistration) => () => void) | null>(null);

/** 更新注册栈：同一 token 原位更新且保持顺序不变；新 token 压入栈顶。 */
export function upsertAiPageRegistration(
  stack: readonly AiPageRegistration[],
  registration: AiPageRegistration,
): AiPageRegistration[] {
  const index = stack.findIndex(item => item.token === registration.token);
  if (index >= 0) {
    const existing = stack[index];
    if (
      existing.module === registration.module
      && existing.view === registration.view
      && (existing.priority ?? 1) === (registration.priority ?? 1)
      && JSON.stringify(existing.details) === JSON.stringify(registration.details)
    ) {
      return stack as AiPageRegistration[];
    }
    const next = stack.slice();
    next[index] = registration;
    return next;
  }
  return [...stack, registration];
}

/** 按 token 精准移除注册项；未命中时返回原引用。 */
export function removeAiPageRegistration(
  stack: readonly AiPageRegistration[],
  token: object,
): AiPageRegistration[] {
  if (!stack.some(item => item.token === token)) return stack as AiPageRegistration[];
  return stack.filter(item => item.token !== token);
}

/**
 * 解析当前 (module, view) 生效注册项：
 * 优先取显式 priority 最高的一项（0=兜底，1=常规视图，2=内嵌展开面板）；
 * 同优先级时取栈中索引靠后（后注册）的一项，免疫 React useEffect 自底向上入栈序。
 */
export function resolveActiveAiPageRegistration(
  stack: readonly AiPageRegistration[],
  module: string,
  view: string,
): AiPageRegistration | null {
  let best: AiPageRegistration | null = null;
  let bestPriority = -Infinity;
  for (let i = 0; i < stack.length; i += 1) {
    const item = stack[i];
    if (item.module !== module || item.view !== view) continue;
    const priority = item.priority ?? 1;
    if (priority >= bestPriority) {
      best = item;
      bestPriority = priority;
    }
  }
  return best;
}

export function AiPageContextProvider({ module, view, publish, children }: {
  module: string; view: string; publish: (registration: AiPageRegistration) => () => void; children: ReactNode;
}) {
  const value = useMemo(() => (registration: AiPageRegistration) => {
    if (registration.module !== module) return () => {};
    return publish({ ...registration, view });
  }, [module, view, publish]);
  return <Publisher.Provider value={value}>{children}</Publisher.Provider>;
}

export function useAiPageDetails(module: string, details: AiPageDetails, enabled = true, priority = 1) {
  const publish = useContext(Publisher);
  const tokenRef = useRef<object | null>(null);
  const serialized = JSON.stringify(details);
  useEffect(() => {
    if (!publish || !enabled) {
      tokenRef.current = null;
      return;
    }
    const token = {};
    tokenRef.current = token;
    const remove = publish({ token, module, view: "", details: JSON.parse(serialized) as AiPageDetails, priority });
    return () => {
      if (tokenRef.current === token) tokenRef.current = null;
      remove();
    };
    // Intentionally omit `serialized`/`priority` so updates stay in place with the same token and stack slot.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [module, publish, enabled]);
  useEffect(() => {
    if (!publish || !enabled || !tokenRef.current) return;
    publish({ token: tokenRef.current, module, view: "", details: JSON.parse(serialized) as AiPageDetails, priority });
  }, [module, publish, enabled, serialized, priority]);
}
