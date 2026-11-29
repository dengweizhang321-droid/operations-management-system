"use client";

import { useEffect, useRef, useState } from "react";
import { subscribeNetworkActivity } from "@/lib/http/network-activity";

/**
 * 顶部 2px 非阻塞细进度条：
 * - 延迟 110ms 显示，避免极快请求（<100ms）引起视觉闪烁；
 * - 活跃期间平滑渐进至 86%，结束时快速完成到 100% 并柔和淡出。
 */
export default function TopProgressBar({ pending = false }: { pending?: boolean }) {
  const [networkCount, setNetworkCount] = useState(0);
  const [visible, setVisible] = useState(false);
  const [progress, setProgress] = useState(0);
  const showTimerRef = useRef<number | null>(null);
  const trickleTimerRef = useRef<number | null>(null);
  const hideTimerRef = useRef<number | null>(null);

  useEffect(() => subscribeNetworkActivity(setNetworkCount), []);

  const busy = pending || networkCount > 0;

  useEffect(() => {
    const clearTimers = () => {
      if (showTimerRef.current !== null) {
        window.clearTimeout(showTimerRef.current);
        showTimerRef.current = null;
      }
      if (trickleTimerRef.current !== null) {
        window.clearInterval(trickleTimerRef.current);
        trickleTimerRef.current = null;
      }
      if (hideTimerRef.current !== null) {
        window.clearTimeout(hideTimerRef.current);
        hideTimerRef.current = null;
      }
    };

    clearTimers();

    if (busy) {
      showTimerRef.current = window.setTimeout(() => {
        setVisible(true);
        setProgress((current) => (current > 18 && current < 90 ? current : 22));
        trickleTimerRef.current = window.setInterval(() => {
          setProgress((current) => {
            if (current >= 88) return current;
            const step = current < 45 ? 10 : current < 70 ? 5 : 2;
            return Math.min(88, current + step);
          });
        }, 360);
      }, 110);
    } else if (visible) {
      setProgress(100);
      hideTimerRef.current = window.setTimeout(() => {
        setVisible(false);
        setProgress(0);
      }, 240);
    }

    return clearTimers;
  }, [busy, visible]);

  if (!visible) return null;

  return (
    <div
      className="top-progress-track"
      role="progressbar"
      aria-label="页面数据加载进度"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(progress)}
    >
      <div className="top-progress-bar" style={{ transform: `scaleX(${progress / 100})` }} />
    </div>
  );
}
