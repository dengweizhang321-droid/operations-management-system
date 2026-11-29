"use client";

import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

type TipPlacement = "top" | "bottom";

type TipCoords = {
  top: number;
  left: number;
  placement: TipPlacement;
};

/**
 * Lightweight viewport-clamped hover/focus tooltip. Uses a body portal with
 * fixed positioning so tooltips are never clipped by sticky headers or
 * overflow:hidden panel/table containers, and still work over disabled buttons.
 */
export function HoverTip({
  content,
  children,
  placement = "top",
  className = "",
}: {
  content?: string | null;
  children: ReactNode;
  placement?: TipPlacement;
  className?: string;
}) {
  const text = content?.trim() ?? "";
  const id = useId();
  const anchorRef = useRef<HTMLSpanElement>(null);
  const [coords, setCoords] = useState<TipCoords | null>(null);

  const openTip = useCallback(() => {
    if (!text) return;
    const rect = anchorRef.current?.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) return;
    const viewportWidth = window.innerWidth;
    const preferTop = placement === "top" ? rect.top > 96 : rect.bottom > window.innerHeight - 110;
    const resolvedPlacement: TipPlacement = preferTop ? "top" : "bottom";
    const centerX = rect.left + rect.width / 2;
    const clampedLeft = Math.max(156, Math.min(viewportWidth - 156, centerX));
    setCoords({
      top: resolvedPlacement === "top" ? rect.top - 8 : rect.bottom + 8,
      left: clampedLeft,
      placement: resolvedPlacement,
    });
  }, [placement, text]);

  const closeTip = useCallback(() => setCoords(null), []);

  useEffect(() => {
    if (!coords) return;
    const dismiss = () => setCoords(null);
    window.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", dismiss);
    return () => {
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", dismiss);
    };
  }, [coords]);

  if (!text) return <>{children}</>;

  return (
    <span
      ref={anchorRef}
      className={`hover-tip-anchor${className ? ` ${className}` : ""}`}
      aria-describedby={coords ? id : undefined}
      onMouseEnter={openTip}
      onMouseLeave={closeTip}
      onFocus={openTip}
      onBlur={closeTip}
    >
      {children}
      {coords && typeof document !== "undefined"
        ? createPortal(
          <span
            id={id}
            role="tooltip"
            className={`hover-tip-bubble hover-tip-${coords.placement}`}
            style={{ top: coords.top, left: coords.left }}
          >
            {text}
          </span>,
          document.body,
        )
        : null}
    </span>
  );
}

/**
 * Compact info badge for section/toolbar headings so static explanatory notes
 * stay accessible on hover without occupying vertical layout space.
 */
export function HintBadge({
  content,
  label = "查看说明",
  placement = "top",
}: {
  content?: string | null;
  label?: string;
  placement?: TipPlacement;
}) {
  const text = content?.trim() ?? "";
  if (!text) return null;
  return (
    <HoverTip content={text} placement={placement}>
      <button
        type="button"
        className="hint-info-badge"
        aria-label={label}
      >
        ?
      </button>
    </HoverTip>
  );
}
