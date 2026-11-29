import type { ReactNode } from "react";
import { DashboardGridSkeleton } from "../ui/skeleton";

/** Region-local fallback; renders a layout-matched skeleton with one accessible status. */
export default function ModuleLoadingState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="data-state-skeleton" style={{ minHeight: 160 }}>
      <DashboardGridSkeleton title={title} kpiCount={4} tableRows={5} showChart>
        {children}
      </DashboardGridSkeleton>
    </div>
  );
}
