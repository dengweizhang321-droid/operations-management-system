"use client";

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FocusEvent,
  type KeyboardEvent,
  type MouseEvent,
} from "react";

import type { PageId } from "@/lib/auth/page-catalog";
import {
  filterNavGroupsForPages,
  getModuleEntryView,
  getModuleSubNavItems,
  navItems,
  type ModuleKey,
  type ModuleViewKey,
  type NavItem,
} from "./navigation-catalog";
import { ShellModuleIcon, SidebarCollapseIcon } from "./shell-icons";

export type SidebarNavigationProps = {
  active: ModuleKey;
  activeView?: ModuleViewKey;
  collapsed: boolean;
  canManageAi?: boolean;
  allowedPages?: readonly PageId[];
  staffMode?: boolean;
  hrefForModule: (moduleKey: ModuleKey, view?: ModuleViewKey) => string;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>, moduleKey: ModuleKey, view?: ModuleViewKey) => void;
  onToggleCollapsed: () => void;
  onPrepareModule?: (moduleKey: ModuleKey) => void;
};

const navItemsByKey: ReadonlyMap<ModuleKey, NavItem> = new Map(
  navItems.map((item) => [item.key, item]),
);

export default function SidebarNavigation({
  active,
  activeView = "assistant",
  collapsed,
  canManageAi = false,
  allowedPages,
  staffMode = false,
  hrefForModule,
  onNavigate,
  onToggleCollapsed,
  onPrepareModule,
}: SidebarNavigationProps) {
  const navRef = useRef<HTMLElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [openGroup, setOpenGroup] = useState<string | null>(null);
  const [hoveredModule, setHoveredModule] = useState<ModuleKey | null>(null);
  const [tooltip, setTooltip] = useState<{
    id: string;
    label: string;
    description: string;
    top: number;
    left: number;
  } | null>(null);

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  useEffect(() => () => clearCloseTimer(), [clearCloseTimer]);

  const openGroupPanel = (groupLabel: string, keys: readonly ModuleKey[]) => {
    clearCloseTimer();
    setOpenGroup(groupLabel);
    setHoveredModule((current) => {
      if (current && keys.includes(current)) return current;
      const activeInGroup = keys.find(
        (key) => key === active && (key !== "ai" || activeView !== "assistant")
          && getModuleSubNavItems(key, { canManageAi, allowedPages }).length > 0,
      );
      return activeInGroup ?? null;
    });
  };

  const scheduleCloseGroup = () => {
    clearCloseTimer();
    closeTimerRef.current = window.setTimeout(() => {
      setOpenGroup(null);
      setHoveredModule(null);
    }, 150);
  };

  const closeMenusImmediately = useCallback(() => {
    clearCloseTimer();
    setOpenGroup(null);
    setHoveredModule(null);
    setTooltip(null);
  }, [clearCloseTimer]);

  useEffect(() => {
    const viewport = scrollRef.current;
    if (!viewport) return;
    const revealCurrent = () => {
      if (window.matchMedia("(max-width: 860px)").matches) return;
      const selected = viewport.querySelector<HTMLElement>("[aria-current='page']");
      if (!selected) return;
      const bounds = viewport.getBoundingClientRect();
      const item = selected.getBoundingClientRect();
      if (item.left < bounds.left) viewport.scrollLeft += item.left - bounds.left;
      else if (item.right > bounds.right) viewport.scrollLeft += item.right - bounds.right;
    };
    revealCurrent();
    const observer = new ResizeObserver(revealCurrent);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [active, activeView, collapsed]);

  useEffect(() => {
    if (!openGroup) return;
    const closeOutside = (event: globalThis.PointerEvent) => {
      if (!navRef.current?.contains(event.target as Node)) closeMenusImmediately();
    };
    const closeOnEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") closeMenusImmediately();
    };
    document.addEventListener("pointerdown", closeOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("pointerdown", closeOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [openGroup, closeMenusImmediately]);

  const showTooltip = (element: HTMLElement, item: NavItem, id: string) => {
    if (!collapsed) return;
    const navRect = element.closest("nav")?.getBoundingClientRect();
    const linkRect = element.getBoundingClientRect();
    setTooltip({
      id,
      label: item.label,
      description: item.description,
      top: linkRect.bottom - (navRect?.top ?? 0) + 8,
      left: Math.max(0, Math.min(linkRect.left - (navRect?.left ?? 0), (navRect?.width ?? 220) - 220)),
    });
  };
  const hideTooltip = (event: MouseEvent<HTMLElement> | FocusEvent<HTMLElement>) => {
    if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return;
    setTooltip(null);
  };
  const dismissTooltip = (event: KeyboardEvent<HTMLAnchorElement>) => {
    if (event.key === "Escape") {
      setTooltip(null);
      setOpenGroup(null);
    }
  };

  const visibleNavGroups = filterNavGroupsForPages(allowedPages);
  const entryViewForModule = (moduleKey: ModuleKey): ModuleViewKey | undefined => {
    if (allowedPages !== undefined) {
      return getModuleSubNavItems(moduleKey, { canManageAi, allowedPages })[0]?.view;
    }
    return getModuleEntryView(moduleKey);
  };

  const aiChatSelected = active === "ai" && activeView === "assistant";

  return (
    <nav ref={navRef} className="main-nav sidebar-navigation" aria-label="主导航">
      <div ref={scrollRef} className="sidebar-navigation-scroll" onScroll={() => setTooltip(null)}>
        <ul className="sidebar-navigation-groups">
          {!staffMode && allowedPages === undefined && <li className="nav-standalone-ai">
            <a
              href={hrefForModule("ai", "assistant")}
              className={`sidebar-navigation-link nav-ai-direct${aiChatSelected ? " active" : ""}`}
              aria-current={aiChatSelected ? "page" : undefined}
              title="AI 对话 · AI 助理对话工作台"
              aria-label="AI 对话"
              onClick={(event) => {
                setOpenGroup(null);
                onPrepareModule?.("ai");
                onNavigate(event, "ai", "assistant");
              }}
              onMouseEnter={() => onPrepareModule?.("ai")}
            >
              <span className="nav-icon" aria-hidden="true"><ShellModuleIcon moduleKey="ai" /></span>
              <span className="nav-copy"><b>AI 对话</b><small>AI 助理对话工作台</small></span>
            </a>
          </li>}

          {visibleNavGroups.map((group, groupIndex) => {
            const groupLabelId = `sidebar-navigation-group-${groupIndex}`;
            const activeItemInGroup = group.keys
              .map((key) => navItemsByKey.get(key))
              .find((item) => item && active === item.key && (item.key !== "ai" || activeView !== "assistant"));
            const groupActive = Boolean(activeItemInGroup);
            const isOpen = openGroup === group.label;

            const groupKeys: readonly ModuleKey[] = group.keys;
            const activeFlyoutKey = isOpen && hoveredModule && groupKeys.includes(hoveredModule)
              ? hoveredModule
              : null;
            const flyoutItem = activeFlyoutKey ? navItemsByKey.get(activeFlyoutKey) ?? null : null;
            const flyoutSubItems = activeFlyoutKey
              ? getModuleSubNavItems(activeFlyoutKey, { canManageAi, allowedPages })
              : [];

            return (
              <li
                className={`nav-group${groupActive ? " has-active" : ""}${isOpen ? " is-open" : ""}`}
                key={group.label}
                onMouseEnter={() => {
                  openGroupPanel(group.label, group.keys);
                  for (const key of group.keys) onPrepareModule?.(key);
                }}
                onMouseLeave={(event) => {
                  if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return;
                  scheduleCloseGroup();
                }}
              >
                <p id={groupLabelId} aria-hidden={collapsed || undefined}>{group.label}</p>
                <button
                  type="button"
                  className={`nav-group-trigger${groupActive ? " active" : ""}`}
                  aria-expanded={isOpen}
                  aria-haspopup="true"
                  onClick={() => {
                    if (isOpen) closeMenusImmediately();
                    else openGroupPanel(group.label, group.keys);
                  }}
                  onFocus={() => {
                    for (const key of group.keys) onPrepareModule?.(key);
                  }}
                >
                  <span className="nav-group-title">{group.label}</span>
                  {activeItemInGroup && (
                    <span className="nav-group-current">{activeItemInGroup.label}</span>
                  )}
                  <span className="nav-group-caret" aria-hidden="true">▾</span>
                </button>
                <div
                  className={`nav-group-dropdown${flyoutSubItems.length > 0 ? " has-subview" : ""}`}
                  onMouseEnter={clearCloseTimer}
                >
                  <ul
                    className="nav-group-menu"
                    aria-label={collapsed ? group.label : undefined}
                    aria-labelledby={collapsed ? undefined : groupLabelId}
                  >
                    {group.keys.map((moduleKey) => {
                      const item = navItemsByKey.get(moduleKey);
                      if (!item) return null;
                      const tooltipId = `sidebar-navigation-tooltip-${moduleKey}`;
                      const selected = active === moduleKey && (moduleKey !== "ai" || activeView !== "assistant");
                      const subItems = getModuleSubNavItems(moduleKey, { canManageAi, allowedPages });
                      const hasSubItems = subItems.length > 0;
                      const isFlyoutTarget = activeFlyoutKey === moduleKey && hasSubItems;
                      const tooltipVisible = collapsed && tooltip?.id === tooltipId;

                      return (
                        <li key={moduleKey}>
                          <a
                            href={hrefForModule(moduleKey, entryViewForModule(moduleKey))}
                            className={`sidebar-navigation-link${selected ? " active" : ""}${isFlyoutTarget ? " is-previewing" : ""}`}
                            aria-current={selected ? "page" : undefined}
                            aria-label={collapsed ? item.label : undefined}
                            aria-describedby={tooltipVisible ? tooltipId : undefined}
                            aria-expanded={hasSubItems ? isFlyoutTarget : undefined}
                            title={collapsed ? `${item.label} · ${item.description}` : undefined}
                            onClick={(event) => {
                              closeMenusImmediately();
                              onPrepareModule?.(moduleKey);
                              onNavigate(event, moduleKey, entryViewForModule(moduleKey));
                            }}
                            onMouseEnter={(event) => {
                              clearCloseTimer();
                              setOpenGroup(group.label);
                              setHoveredModule(hasSubItems ? moduleKey : null);
                              showTooltip(event.currentTarget, item, tooltipId);
                              onPrepareModule?.(moduleKey);
                            }}
                            onMouseLeave={hideTooltip}
                            onFocus={(event) => {
                              clearCloseTimer();
                              setOpenGroup(group.label);
                              setHoveredModule(hasSubItems ? moduleKey : null);
                              showTooltip(event.currentTarget, item, tooltipId);
                              onPrepareModule?.(moduleKey);
                            }}
                            onBlur={hideTooltip}
                            onKeyDown={dismissTooltip}
                          >
                            <span className="nav-icon" aria-hidden="true">
                              <ShellModuleIcon moduleKey={moduleKey} />
                            </span>
                            <span className="nav-copy">
                              <b>{item.label}</b>
                              <small>{item.description}</small>
                            </span>
                            {item.badge ? <em aria-label={`${item.badge} 项待处理`}>{item.badge}</em> : null}
                            {hasSubItems && (
                              <span className="nav-subview-arrow" aria-hidden="true">›</span>
                            )}
                          </a>
                        </li>
                      );
                    })}
                  </ul>
                  {flyoutItem && activeFlyoutKey && flyoutSubItems.length > 0 && (
                    <div
                      className="nav-subview-panel"
                      role="region"
                      aria-label={`${flyoutItem.label}二级导航`}
                      onMouseEnter={clearCloseTimer}
                    >
                      <div className="nav-subview-heading">
                        <strong>{flyoutItem.label}</strong>
                        <span>{flyoutItem.description}</span>
                      </div>
                      <ul className="nav-subview-list">
                        {flyoutSubItems.map((sub) => {
                          const subActive = active === activeFlyoutKey && activeView === sub.view;
                          return (
                            <li key={sub.view}>
                              <a
                                href={hrefForModule(activeFlyoutKey, sub.view)}
                                className={`nav-subview-link${subActive ? " active" : ""}`}
                                aria-current={subActive ? "page" : undefined}
                                onClick={(event) => {
                                  closeMenusImmediately();
                                  onPrepareModule?.(activeFlyoutKey);
                                  onNavigate(event, activeFlyoutKey, sub.view);
                                }}
                                onKeyDown={dismissTooltip}
                              >
                                <span className="nav-subview-dot" aria-hidden="true" />
                                <span>{sub.label}</span>
                              </a>
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      </div>
      {collapsed && tooltip ? (
        <span
          className="sidebar-navigation-tooltip"
          id={tooltip.id}
          role="tooltip"
          style={{ top: tooltip.top, left: tooltip.left }}
        >
          <strong aria-hidden="true">{tooltip.label}</strong>
          <span>{tooltip.description}</span>
        </span>
      ) : null}
      <button
        type="button"
        className="collapse-button sidebar-collapse-button"
        aria-label={collapsed ? "展开菜单文字" : "紧凑显示菜单"}
        aria-controls="primary-navigation"
        aria-expanded={!collapsed}
        onClick={() => {
          setTooltip(null);
          onToggleCollapsed();
        }}
      >
        <SidebarCollapseIcon collapsed={collapsed} />
      </button>
    </nav>
  );
}
