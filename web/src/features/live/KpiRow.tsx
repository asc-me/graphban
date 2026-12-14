import type { LiveKpis } from "./liveUtils";
import { formatCount } from "@/lib/format";

export function KpiRow({ kpis }: { kpis: LiveKpis }) {
  return (
    <div className="grid flex-none grid-cols-2 gap-3 border-b border-line px-5 py-3 sm:grid-cols-4">
      <Kpi label="Online" value={formatCount(kpis.online)} />
      <Kpi
        label="Touches / min"
        value={kpis.touchesPerMinute == null ? "not measured" : String(kpis.touchesPerMinute)}
      />
      <Kpi label="Planner calls" value={formatCount(kpis.plannerCalls)} />
      <Kpi label="Refused (10m)" value={formatCount(kpis.refused)} hint="from last observed call per agent" />
    </div>
  );
}

function Kpi({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-[10px] border border-line-2 bg-surface-2 px-3 py-2">
      <div className="font-mono text-meta uppercase tracking-wide text-faint">{label}</div>
      <div className="mt-0.5 text-[18px] font-semibold tabular-nums text-fg">{value}</div>
      {hint && <div className="mt-0.5 text-[10px] text-faint">{hint}</div>}
    </div>
  );
}
