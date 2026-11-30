"use client";

import { useState } from "react";

export type SectionOutlineStatus = "loading" | "ready" | "error" | "idle";

export type SectionOutlineItem = {
  id: string;
  label: string;
  status?: SectionOutlineStatus;
};

/** 触发目标板块平滑滚动与一次性森林绿呼吸高亮框（兼容 <details> 自动展开）。 */
export function locateSectionById(id: string) {
  if (typeof document === "undefined") return;
  const target = document.getElementById(id);
  if (!target) return;
  if (target instanceof HTMLDetailsElement) {
    target.open = true;
  }
  const reduced = typeof window !== "undefined"
    && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  target.scrollIntoView({
    behavior: reduced ? "auto" : "smooth",
    block: "center",
  });
  target.classList.remove("ui-section-locate-flash");
  void target.offsetWidth;
  target.classList.add("ui-section-locate-flash");
}

/** 顶部横向板块大纲栏：不占左右宽度，展示每个板块实时状态灯并支持一键平滑定位。 */
export function SectionOutline({
  items,
  ariaLabel = "本页板块大纲",
  className = "",
}: {
  items: SectionOutlineItem[];
  ariaLabel?: string;
  className?: string;
}) {
  const [activeId, setActiveId] = useState<string>(items[0]?.id ?? "");
  if (items.length === 0) return null;

  return (
    <nav className={`ui-section-outline ${className}`.trim()} aria-label={ariaLabel}>
      <div className="ui-section-outline-track">
        {items.map((item) => {
          const status = item.status ?? "ready";
          const isActive = activeId === item.id;
          return (
            <button
              key={item.id}
              type="button"
              className={`ui-section-outline-item${isActive ? " is-active" : ""}`}
              aria-current={isActive ? "location" : undefined}
              onClick={() => {
                setActiveId(item.id);
                locateSectionById(item.id);
              }}
            >
              <span
                className={`ui-outline-dot is-${status}`}
                aria-hidden="true"
              />
              <span>{item.label}</span>
            </button>
          );
        })}
      </div>
    </nav>
  );
}
