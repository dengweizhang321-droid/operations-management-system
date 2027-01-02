"use client";

import { useMemo, useState } from "react";
import {
  buildScheduleTimelineModel,
  formatMinuteOfDay,
  type CollectorBlockItem,
  type PositionedTimelineItem,
  type ScheduleTimelineItem,
  type TimelineGroupInput,
  type TimelineRangeMode,
  type TimelineScheduleInput,
  type WeekdayNumber,
} from "@/lib/ai/schedule-timeline";
import type { ChainTodayResponse } from "@/lib/imports/chain-status";

export type AiDingTalkScheduleTimelineProps<T extends TimelineScheduleInput = TimelineScheduleInput> = {
  schedules: readonly T[];
  groups: readonly TimelineGroupInput[];
  chainStatus: ChainTodayResponse | null;
  chainStatusError?: string;
  onEditSchedule: (schedule: T) => void;
  disabled?: boolean;
};

type ViewMode = "daily" | "weekly";
type SelectedTarget =
  | { kind: "collector"; id: string }
  | { kind: "schedule"; id: string }
  | null;

const COLLECTOR_STATE_LABELS: Record<string, string> = {
  completed: "已完成",
  partial: "部分完成",
  running: "执行中",
  waiting: "等待中",
  pending: "排队中",
  failed: "失败",
  cancelled: "已取消",
  no_record: "未到点",
  unknown: "未知",
  unavailable: "不可用",
};

const ROW_HEIGHT = 40;
const ROW_PADDING_Y = 8;

function percentInRange(minute: number, rangeStart: number, rangeEnd: number): number {
  const span = Math.max(1, rangeEnd - rangeStart);
  const clamped = Math.max(rangeStart, Math.min(rangeEnd, minute));
  return ((clamped - rangeStart) / span) * 100;
}

function buildTicks(rangeMode: TimelineRangeMode, rangeStart: number, rangeEnd: number): number[] {
  const step = rangeMode === "peak" ? 60 : 120;
  const ticks: number[] = [];
  for (let m = rangeStart; m <= rangeEnd; m += step) {
    ticks.push(m);
  }
  return ticks;
}

function formatRuleActualRange(rule: CollectorBlockItem["rules"][number]): string {
  if (rule.actualStartMin === null || rule.actualEndMin === null) return "—";
  const dur = rule.actualDurationMin !== null ? `（${rule.actualDurationMin} 分钟）` : "";
  return `${formatMinuteOfDay(rule.actualStartMin)}–${formatMinuteOfDay(rule.actualEndMin)}${dur}`;
}

function formatRuleStateLabel(rule: CollectorBlockItem["rules"][number]): string {
  if (rule.needsHuman) return "需人工介入";
  if (rule.partial || rule.state === "partial") return rule.state === "running" ? "执行中（部分完成）" : "部分完成";
  return rule.state ? COLLECTOR_STATE_LABELS[rule.state] || rule.state : "—";
}

export default function AiDingTalkScheduleTimeline<T extends TimelineScheduleInput = TimelineScheduleInput>({
  schedules,
  groups,
  chainStatus,
  chainStatusError = "",
  onEditSchedule,
  disabled = false,
}: AiDingTalkScheduleTimelineProps<T>) {
  const [viewMode, setViewMode] = useState<ViewMode>("daily");
  const [expanded, setExpanded] = useState(true);
  const [rangeMode, setRangeMode] = useState<TimelineRangeMode>("peak");
  const [includeDisabled, setIncludeDisabled] = useState(false);
  const [selectedWeekday, setSelectedWeekday] = useState<WeekdayNumber | undefined>(undefined);
  const [selectedTarget, setSelectedTarget] = useState<SelectedTarget>(null);
  const [showAllConflicts, setShowAllConflicts] = useState(true);

  const model = useMemo(
    () =>
      buildScheduleTimelineModel({
        schedules,
        groups,
        chainStatus,
        selectedWeekday,
        rangeMode,
        includeDisabled,
      }),
    [schedules, groups, chainStatus, selectedWeekday, rangeMode, includeDisabled],
  );

  const scheduleById = useMemo(
    () => new Map<string, T>(schedules.map((item) => [item.id, item])),
    [schedules],
  );

  const selectedCollector = useMemo<CollectorBlockItem | null>(() => {
    if (selectedTarget?.kind !== "collector") return null;
    return model.collectorBlocks.find((item) => item.id === selectedTarget.id) ?? null;
  }, [selectedTarget, model.collectorBlocks]);

  const selectedScheduleItem = useMemo<ScheduleTimelineItem | null>(() => {
    if (selectedTarget?.kind !== "schedule") return null;
    const found =
      model.visibleBroadcastItems.find((item) => item.id === selectedTarget.id) ??
      model.visiblePersonalItems.find((item) => item.id === selectedTarget.id) ??
      model.weeklyDays[model.selectedWeekday - 1]?.broadcastItems.find((item) => item.id === selectedTarget.id) ??
      null;
    return found;
  }, [selectedTarget, model]);

  const selectedScheduleConflicts = useMemo(() => {
    if (!selectedScheduleItem) return [];
    return model.conflicts.filter((conflict) => conflict.scheduleIds.includes(selectedScheduleItem.id));
  }, [selectedScheduleItem, model.conflicts]);

  const ticks = useMemo(
    () => buildTicks(model.rangeMode, model.rangeStartMin, model.rangeEndMin),
    [model.rangeMode, model.rangeStartMin, model.rangeEndMin],
  );

  const showNowMarker =
    model.selectedWeekday === model.now.weekday &&
    model.now.minuteOfDay >= model.rangeStartMin &&
    model.now.minuteOfDay <= model.rangeEndMin;
  const nowPercent = percentInRange(model.now.minuteOfDay, model.rangeStartMin, model.rangeEndMin);
  const nowChipEdgeClass = nowPercent < 6 ? "is-start" : nowPercent > 94 ? "is-end" : "";

  const activeWeekdayInfo = model.weeklyDays[model.selectedWeekday - 1];
  const hasAnyConflict = model.dangerCount > 0 || model.warningCount > 0;

  const toggleSelectedCollector = (block: CollectorBlockItem) => {
    setSelectedTarget((prev) =>
      prev?.kind === "collector" && prev.id === block.id ? null : { kind: "collector", id: block.id },
    );
  };

  const toggleSelectedSchedule = (item: ScheduleTimelineItem) => {
    setSelectedTarget((prev) =>
      prev?.kind === "schedule" && prev.id === item.id ? null : { kind: "schedule", id: item.id },
    );
  };

  const jumpToWeekday = (weekday: WeekdayNumber) => {
    setSelectedWeekday(weekday);
    setViewMode("daily");
    setExpanded(true);
    setSelectedTarget(null);
  };

  const renderScheduleLaneItems = (
    positioned: readonly PositionedTimelineItem<ScheduleTimelineItem>[],
    rowCount: number,
    laneClass: string,
  ) => {
    const height = Math.max(ROW_HEIGHT + ROW_PADDING_Y * 2, rowCount * ROW_HEIGHT + ROW_PADDING_Y * 2);
    return (
      <div className="ai-sched-tl-track" style={{ height }}>
        {ticks.map((tick) => (
          <span
            key={tick}
            className="ai-sched-tl-gridline"
            style={{ left: `${percentInRange(tick, model.rangeStartMin, model.rangeEndMin)}%` }}
            aria-hidden="true"
          />
        ))}
        {showNowMarker && (
          <span className="ai-sched-tl-now-line" style={{ left: `${nowPercent}%` }} aria-hidden="true" />
        )}
        {positioned.map((item) => {
          const pct = percentInRange(item.startMin, model.rangeStartMin, model.rangeEndMin);
          const isSelected = selectedTarget?.kind === "schedule" && selectedTarget.id === item.id;
          const severityClass =
            item.worstSeverity === "danger"
              ? "is-danger"
              : item.worstSeverity === "warning"
                ? "is-warning"
                : "";
          const tooltipParts = [`${item.timeLabel} · ${item.label}（${item.targetLabel}）`];
          if (item.completenessNote) tooltipParts.push(item.completenessNote);
          return (
            <button
              key={item.id}
              type="button"
              className={`ai-sched-tl-pill ${laneClass} ${severityClass} ${!item.enabled ? "is-disabled" : ""} ${isSelected ? "is-selected" : ""} ${item.alignEnd ? "is-align-end" : ""}`}
              style={{
                left: `${pct}%`,
                top: `${ROW_PADDING_Y + item.row * ROW_HEIGHT}px`,
              }}
              title={tooltipParts.join(" · ")}
              onClick={() => toggleSelectedSchedule(item)}
            >
              <span className="ai-sched-tl-dot" aria-hidden="true" />
              <span className="ai-sched-tl-pill-time">{item.timeLabel}</span>
              <span className="ai-sched-tl-pill-label">{item.shortLabel}</span>
              {!item.enabled && <span className="ai-sched-tl-pill-tag">停用</span>}
              {item.enabled && item.schedule.cadence === "weekly" && (
                <span className="ai-sched-tl-pill-tag">{item.cadenceTag}</span>
              )}
            </button>
          );
        })}
        {positioned.length === 0 && (
          <span className="ai-sched-tl-empty">
            {model.rangeMode === "peak" ? "08:00–15:00 窗口内暂无任务" : "当日暂无任务"}
          </span>
        )}
      </div>
    );
  };

  return (
    <div className="ai-sched-tl" aria-label="排程时间轴与撞车检测">
      <div className="ai-sched-tl-head">
        <div className="ai-sched-tl-title-group">
          <strong>排程时间轴与撞车检测</strong>
          <span
            className={`ai-sched-tl-source-badge ${model.liveStatusAvailable ? "is-live" : "is-fallback"}`}
            title={
              model.liveStatusAvailable
                ? "已合并 /api/imports/chain-status 今日实时启用态与实际起止时间"
                : "实时采集状态暂不可用或已过期，已降级使用静态采集目录计划时间（天猫入仓默认停用）"
            }
          >
            {model.liveStatusAvailable ? "已同步实时采集态" : "静态目录计划"}
          </span>
          <small className="ai-sched-tl-meta">
            启用采集 {model.totalActiveCollectors}/{model.totalConfiguredCollectors} 链 · 启用播报 {model.totalEnabledSchedules}/{model.totalSchedules} 条 · 上海时间 {model.now.weekdayLabel} {model.now.timeLabel}
          </small>
        </div>
        <div className="ai-sched-tl-head-actions">
          <div className="ai-sched-tl-seg" role="tablist" aria-label="时间轴视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "daily"}
              className={viewMode === "daily" ? "is-active" : ""}
              onClick={() => {
                setViewMode("daily");
                setExpanded(true);
              }}
            >
              每日时间轴
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "weekly"}
              className={viewMode === "weekly" ? "is-active" : ""}
              onClick={() => {
                setViewMode("weekly");
                setExpanded(true);
              }}
            >
              每周总览
            </button>
          </div>
          <button
            type="button"
            className="secondary-button ai-sched-tl-collapse-btn"
            onClick={() => setExpanded((prev) => !prev)}
            aria-expanded={expanded}
          >
            {expanded ? "收起" : "展开"}
          </button>
        </div>
      </div>

      {chainStatusError && (
        <div className="ai-sched-tl-status-fallback" role="status">
          实时采集状态读取失败（{chainStatusError}），已自动降级为静态采集计划时间，不影响定时任务列表与操作。
        </div>
      )}

      {!expanded ? null : viewMode === "daily" ? (
        <div className="ai-sched-tl-body">
          <div className="ai-sched-tl-controls">
            <div className="ai-sched-tl-weekdays" role="group" aria-label="选择查看星期">
              {model.weeklyDays.map((day) => {
                const hasWeekly = day.broadcastItems.some((item) => item.schedule.cadence === "weekly");
                const isActive = day.weekday === model.selectedWeekday;
                return (
                  <button
                    key={day.weekday}
                    type="button"
                    className={`ai-sched-tl-day-btn ${isActive ? "is-active" : ""} ${day.isToday ? "is-today" : ""}`}
                    onClick={() => {
                      setSelectedWeekday(day.weekday);
                      setSelectedTarget(null);
                    }}
                    title={`${day.label}${day.isToday ? "（今天）" : ""}${hasWeekly ? " · 含周报任务" : ""}${day.dangerCount > 0 ? ` · ${day.dangerCount} 项高危撞车` : day.warningCount > 0 ? ` · ${day.warningCount} 项提醒` : ""}`}
                  >
                    <span>{day.label}</span>
                    {day.isToday && <em>今</em>}
                    {hasWeekly && <i className="ai-sched-tl-weekly-dot" aria-label="含周任务" />}
                    {day.dangerCount > 0 && <i className="ai-sched-tl-alert-dot is-danger" aria-label="高危撞车" />}
                    {day.dangerCount === 0 && day.warningCount > 0 && (
                      <i className="ai-sched-tl-alert-dot is-warning" aria-label="提醒" />
                    )}
                  </button>
                );
              })}
            </div>

            <div className="ai-sched-tl-right-controls">
              <div className="ai-sched-tl-seg" role="group" aria-label="时间范围缩放">
                <button
                  type="button"
                  className={rangeMode === "peak" ? "is-active" : ""}
                  onClick={() => setRangeMode("peak")}
                >
                  早午高峰 08:00–15:00
                </button>
                <button
                  type="button"
                  className={rangeMode === "full" ? "is-active" : ""}
                  onClick={() => setRangeMode("full")}
                >
                  全天 00:00–24:00
                </button>
              </div>
              <label className="ai-sched-tl-check">
                <input
                  type="checkbox"
                  checked={includeDisabled}
                  onChange={(event) => setIncludeDisabled(event.target.checked)}
                />
                <span>显示已停用</span>
              </label>
            </div>
          </div>

          <div
            className={`ai-sched-tl-diag ${model.dangerCount > 0 ? "is-danger" : model.warningCount > 0 ? "is-warning" : "is-ok"}`}
            role={model.dangerCount > 0 ? "alert" : "status"}
          >
            <div className="ai-sched-tl-diag-head">
              {!hasAnyConflict ? (
                <span>
                  {activeWeekdayInfo?.label}无采集-播报撞车与同点提醒（仅检查已启用任务与已启用采集链）
                </span>
              ) : (
                <div className="ai-sched-tl-diag-badges">
                  <strong>{activeWeekdayInfo?.label}排程诊断：</strong>
                  {model.dangerCount > 0 && (
                    <span className="ai-sched-tl-badge is-danger">高危撞车 {model.dangerCount}</span>
                  )}
                  {model.warningCount > 0 && (
                    <span className="ai-sched-tl-badge is-warning">提醒 {model.warningCount}</span>
                  )}
                </div>
              )}
              {hasAnyConflict && (
                <button
                  type="button"
                  className="text-button ai-sched-tl-diag-toggle"
                  onClick={() => setShowAllConflicts((prev) => !prev)}
                >
                  {showAllConflicts ? "隐藏明细" : "展开明细"}
                </button>
              )}
            </div>
            {hasAnyConflict && showAllConflicts && (
              <ul className="ai-sched-tl-conflict-list">
                {model.conflicts.map((conflict) => {
                  const firstSchedule = conflict.scheduleIds
                    .map((id) => scheduleById.get(id))
                    .find((item): item is T => Boolean(item));
                  return (
                    <li key={conflict.id} className={`is-${conflict.severity}`}>
                      <div>
                        <span className={`ai-sched-tl-badge is-${conflict.severity}`}>
                          {conflict.severity === "danger" ? "高危撞车" : conflict.kind === "dependency_tight" ? "缓冲偏紧" : "同点提醒"}
                        </span>
                        <strong>{conflict.title}</strong>
                        <p>{conflict.detail}</p>
                      </div>
                      {firstSchedule && (
                        <div className="ai-sched-tl-conflict-actions">
                          {conflict.scheduleIds.length === 1 ? (
                            <button
                              type="button"
                              className="secondary-button"
                              disabled={disabled}
                              onClick={() => onEditSchedule(firstSchedule)}
                            >
                              编辑改时间
                            </button>
                          ) : (
                            conflict.scheduleIds.map((id) => {
                              const sched = scheduleById.get(id);
                              if (!sched) return null;
                              return (
                                <button
                                  key={id}
                                  type="button"
                                  className="secondary-button"
                                  disabled={disabled}
                                  onClick={() => onEditSchedule(sched)}
                                >
                                  编辑「{sched.name.length > 10 ? `${sched.name.slice(0, 10)}…` : sched.name}」
                                </button>
                              );
                            })
                          )}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          <div className="ai-sched-tl-scroll">
            <div className="ai-sched-tl-canvas" style={{ minWidth: `${model.trackMinWidthPx + 148}px` }}>
              <div className="ai-sched-tl-ruler-row">
                <div className="ai-sched-tl-lane-label is-ruler">时间刻度（上海）</div>
                <div className="ai-sched-tl-ruler-track">
                  {ticks.map((tick) => {
                    const pct = percentInRange(tick, model.rangeStartMin, model.rangeEndMin);
                    return (
                      <span
                        key={tick}
                        className={`ai-sched-tl-tick ${tick === model.rangeStartMin ? "is-start" : tick === model.rangeEndMin ? "is-end" : ""}`}
                        style={{ left: `${pct}%` }}
                      >
                        {formatMinuteOfDay(tick)}
                      </span>
                    );
                  })}
                  {showNowMarker && (
                    <span className={`ai-sched-tl-now-chip ${nowChipEdgeClass}`} style={{ left: `${nowPercent}%` }}>
                      现在 {model.now.timeLabel}
                    </span>
                  )}
                </div>
              </div>

              {/* Swimlane 1: Collectors */}
              <div className="ai-sched-tl-lane">
                <div className="ai-sched-tl-lane-label">
                  <strong>后台自动采集</strong>
                  <small>{model.visibleCollectorBlocks.length} 组可见</small>
                </div>
                <div
                  className="ai-sched-tl-track"
                  style={{
                    height: Math.max(
                      ROW_HEIGHT + ROW_PADDING_Y * 2,
                      model.collectorRows.rowCount * ROW_HEIGHT + ROW_PADDING_Y * 2,
                    ),
                  }}
                >
                  {ticks.map((tick) => (
                    <span
                      key={tick}
                      className="ai-sched-tl-gridline"
                      style={{ left: `${percentInRange(tick, model.rangeStartMin, model.rangeEndMin)}%` }}
                      aria-hidden="true"
                    />
                  ))}
                  {showNowMarker && (
                    <span className="ai-sched-tl-now-line" style={{ left: `${nowPercent}%` }} aria-hidden="true" />
                  )}
                  {model.collectorRows.items.map((block) => {
                    const leftPct = percentInRange(block.displayStartMin, model.rangeStartMin, model.rangeEndMin);
                    const rightPct = percentInRange(block.displayEndMin, model.rangeStartMin, model.rangeEndMin);
                    const widthPct = Math.max(1.2, rightPct - leftPct);
                    const isSelected = selectedTarget?.kind === "collector" && selectedTarget.id === block.id;
                    return (
                      <button
                        key={block.id}
                        type="button"
                        className={`ai-sched-tl-bar ${!block.enabled ? "is-disabled" : ""} ${isSelected ? "is-selected" : ""}`}
                        style={{
                          left: `${leftPct}%`,
                          width: `${widthPct}%`,
                          top: `${ROW_PADDING_Y + block.row * ROW_HEIGHT}px`,
                        }}
                        title={`${block.label} · 计划 ${block.scheduleRangeLabel}${block.actualRangeLabel ? ` · 今日实跑 ${block.actualRangeLabel}` : ""} · ${block.stateSummary}`}
                        onClick={() => toggleSelectedCollector(block)}
                      >
                        <span className="ai-sched-tl-bar-label">{block.label}</span>
                        <span className="ai-sched-tl-bar-time">{block.scheduleRangeLabel}</span>
                      </button>
                    );
                  })}
                  {model.collectorRows.items.length === 0 && (
                    <span className="ai-sched-tl-empty">当前时间窗口内无采集任务</span>
                  )}
                </div>
              </div>

              {/* Swimlane 2: DingTalk group broadcasts */}
              <div className="ai-sched-tl-lane">
                <div className="ai-sched-tl-lane-label">
                  <strong>钉钉群播报 / 巡检</strong>
                  <small>{model.visibleBroadcastItems.length} 条可见</small>
                </div>
                {renderScheduleLaneItems(
                  model.broadcastRows.items,
                  model.broadcastRows.rowCount,
                  "is-broadcast",
                )}
              </div>

              {/* Swimlane 3: Personal / AI chat */}
              <div className="ai-sched-tl-lane">
                <div className="ai-sched-tl-lane-label">
                  <strong>个人定时 / AI 对话</strong>
                  <small>{model.visiblePersonalItems.length} 条可见</small>
                </div>
                {renderScheduleLaneItems(
                  model.personalRows.items,
                  model.personalRows.rowCount,
                  "is-personal",
                )}
              </div>
            </div>
          </div>

          {((model.rangeMode === "peak" && model.outOfRangeItems.length > 0) || model.monthlySchedules.length > 0) && (
            <div className="ai-sched-tl-out-of-range" role="note">
              <span>
                {model.rangeMode === "peak" && model.outOfRangeItems.length > 0 && (
                  <>
                    早午高峰窗口（08:00–15:00）之外还有 <strong>{model.outOfRangeItems.length}</strong> 项：
                    {model.outOfRangeItems
                      .slice(0, 5)
                      .map((item) => ` ${item.timeLabel} ${item.label}`)
                      .join("、")}
                    {model.outOfRangeItems.length > 5 ? ` 等 ${model.outOfRangeItems.length} 项` : ""}
                  </>
                )}
                {model.rangeMode === "peak" && model.outOfRangeItems.length > 0 && model.monthlySchedules.length > 0 ? "；" : ""}
                {model.monthlySchedules.length > 0 && (
                  <>
                    另有 <strong>{model.monthlySchedules.length}</strong> 条每月定时任务未列在按周时间轴中
                  </>
                )}
              </span>
              <div className="ai-sched-tl-out-actions">
                {model.rangeMode === "peak" && model.outOfRangeItems.length > 0 && (
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={() => setRangeMode("full")}
                  >
                    切换全天 00:00–24:00
                  </button>
                )}
                {model.monthlySchedules.length > 0 && (
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={() => setViewMode("weekly")}
                  >
                    查看每周总览 / 月任务
                  </button>
                )}
              </div>
            </div>
          )}

          {selectedCollector && (
            <div className="ai-sched-tl-detail" aria-label="采集链明细">
              <div className="ai-sched-tl-detail-head">
                <div>
                  <strong>{selectedCollector.label}</strong>
                  <span className="ai-sched-tl-detail-chip">{selectedCollector.platform}</span>
                  <span className="ai-sched-tl-detail-chip">
                    启用 {selectedCollector.activeRuleCount}/{selectedCollector.totalRuleCount}
                  </span>
                  <span className="ai-sched-tl-detail-chip">{selectedCollector.stateSummary}</span>
                </div>
                <button type="button" className="text-button" onClick={() => setSelectedTarget(null)} aria-label="关闭明细">
                  ×
                </button>
              </div>
              <p className="ai-sched-tl-detail-meta">
                计划采集窗：<strong>{selectedCollector.scheduleRangeLabel}</strong>（撞车检测依据）
                {" · "}
                今日实跑：{selectedCollector.actualRangeLabel ? <strong>{selectedCollector.actualRangeLabel}</strong> : "暂无今日完整实跑记录"}
                {selectedCollector.slotNote ? ` · ${selectedCollector.slotNote}` : ""}
              </p>
              <div className="ai-sched-tl-rule-table-wrap">
                <table className="ai-sched-tl-rule-table">
                  <thead>
                    <tr>
                      <th>规则键</th>
                      <th>浏览器组</th>
                      <th>计划启动</th>
                      <th>启用态</th>
                      <th>今日状态</th>
                      <th>今日实际起止</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedCollector.rules.map((rule) => (
                      <tr key={rule.ruleKey}>
                        <td title={rule.name}>
                          <code>{rule.ruleKey}</code>
                        </td>
                        <td>{rule.browserGroup}</td>
                        <td>{rule.scheduleAt}（约 {rule.estimatedMinutes} 分钟）</td>
                        <td>
                          {rule.active ? "启用" : "停用"}
                          {rule.activeSource === "static_fallback" && <small>（静态默认）</small>}
                        </td>
                        <td className={rule.needsHuman || rule.state === "failed" ? "is-rule-danger" : (rule.partial || rule.state === "partial") ? "is-rule-warning" : ""}>
                          {formatRuleStateLabel(rule)}
                        </td>
                        <td>{formatRuleActualRange(rule)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {selectedScheduleItem && (
            <div className="ai-sched-tl-detail" aria-label="定时任务明细">
              <div className="ai-sched-tl-detail-head">
                <div>
                  <strong>{selectedScheduleItem.label}</strong>
                  <span className="ai-sched-tl-detail-chip">{selectedScheduleItem.cadenceLabel}</span>
                  <span className="ai-sched-tl-detail-chip">
                    {selectedScheduleItem.enabled ? "已启用" : "已停用"}
                  </span>
                  {selectedScheduleItem.worstSeverity !== "none" && (
                    <span className={`ai-sched-tl-badge is-${selectedScheduleItem.worstSeverity}`}>
                      {selectedScheduleItem.worstSeverity === "danger" ? "高危撞车" : "提醒"}
                    </span>
                  )}
                </div>
                <div className="ai-sched-tl-detail-actions">
                  {scheduleById.get(selectedScheduleItem.id) && (
                    <button
                      type="button"
                      className="secondary-button"
                      disabled={disabled}
                      onClick={() => {
                        const target = scheduleById.get(selectedScheduleItem.id);
                        if (target) onEditSchedule(target);
                      }}
                    >
                      编辑该任务
                    </button>
                  )}
                  <button type="button" className="text-button" onClick={() => setSelectedTarget(null)} aria-label="关闭明细">
                    ×
                  </button>
                </div>
              </div>
              <p className="ai-sched-tl-detail-meta">
                去向：<strong>{selectedScheduleItem.targetLabel}</strong>
                {" · "}
                执行模式：<code>{selectedScheduleItem.schedule.executionMode}</code>
                {" · "}
                依赖采集：{selectedScheduleItem.dependencyLabels.length > 0 ? selectedScheduleItem.dependencyLabels.join("、") : "无强依赖"}
              </p>
              {selectedScheduleItem.completenessNote && (
                <p className="ai-sched-tl-detail-note">
                  保底复查机制：{selectedScheduleItem.completenessNote}。
                </p>
              )}
              {selectedScheduleConflicts.length > 0 && (
                <ul className="ai-sched-tl-detail-conflicts">
                  {selectedScheduleConflicts.map((conflict) => (
                    <li key={conflict.id} className={`is-${conflict.severity}`}>
                      <strong>{conflict.title}：</strong>
                      {conflict.detail}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      ) : (
        <div className="ai-sched-tl-body">
          <div className="ai-sched-tl-week-grid">
            {model.weeklyDays.map((day) => (
              <article
                key={day.weekday}
                className={`ai-sched-tl-week-card ${day.isToday ? "is-today" : ""} ${day.dangerCount > 0 ? "is-danger" : day.warningCount > 0 ? "is-warning" : ""}`}
                onClick={(event) => {
                  if ((event.target as HTMLElement).closest("button")) return;
                  jumpToWeekday(day.weekday);
                }}
              >
                <div className="ai-sched-tl-week-card-head">
                  <button
                    type="button"
                    className="ai-sched-tl-week-card-head-btn"
                    onClick={() => jumpToWeekday(day.weekday)}
                    aria-label={`查看${day.label}每日时间轴`}
                  >
                    <strong>
                      {day.label}
                      {day.isToday && <em>今天</em>}
                    </strong>
                    <span>采集 {day.activeCollectorCount} 链</span>
                  </button>
                </div>
                <div className="ai-sched-tl-week-status">
                  {day.dangerCount > 0 && (
                    <span className="ai-sched-tl-badge is-danger">高危 {day.dangerCount}</span>
                  )}
                  {day.warningCount > 0 && (
                    <span className="ai-sched-tl-badge is-warning">提醒 {day.warningCount}</span>
                  )}
                  {day.dangerCount === 0 && day.warningCount === 0 && (
                    <span className="ai-sched-tl-badge is-ok">无撞车</span>
                  )}
                </div>
                <ul className="ai-sched-tl-week-list">
                  {day.broadcastItems.map((item) => (
                    <li key={item.id} className={item.worstSeverity !== "none" ? `is-${item.worstSeverity}` : ""}>
                      <span className="ai-sched-tl-week-time">{item.timeLabel}</span>
                      <span className="ai-sched-tl-week-name">{item.shortLabel}</span>
                      <span className="ai-sched-tl-week-cadence">{item.cadenceTag}</span>
                    </li>
                  ))}
                  {day.broadcastItems.length === 0 && <li className="is-empty">无启用定时任务</li>}
                </ul>
              </article>
            ))}
          </div>

          {model.monthlySchedules.length > 0 && (
            <div className="ai-sched-tl-monthly">
              <strong>每月定时任务（{model.monthlySchedules.length}）</strong>
              <div className="ai-sched-tl-monthly-list">
                {model.monthlySchedules.map((item) => (
                  <button
                    key={item.id}
                    type="button"
                    className={`ai-sched-tl-monthly-chip ${!item.enabled ? "is-disabled" : ""}`}
                    disabled={disabled}
                    onClick={() => {
                      const target = scheduleById.get(item.id);
                      if (target) onEditSchedule(target);
                    }}
                    title={`${item.name} · ${item.targetLabel}`}
                  >
                    <span>每月{item.day}日 {item.timeLabel}</span>
                    <strong>{item.name}</strong>
                    {!item.enabled && <small>停用</small>}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
