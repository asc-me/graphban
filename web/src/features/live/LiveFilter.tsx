import type { Project } from "@/lib/types";

export const ALL_PROJECTS = "__all__";

/** The Live project filter (GRPH-2937): all projects, or one project and its linked
 *  projects. Benchmark projects are left out unless "Show benchmark projects" is on
 *  (GRPH-3525); a directly-linked benchmark project stays selectable as the current value. */
export function LiveFilter({
  value,
  projects,
  onChange,
  showBenchmark,
  onShowBenchmarkChange,
}: {
  value: string;
  projects: Pick<Project, "id" | "name" | "is_benchmark">[];
  onChange: (value: string) => void;
  showBenchmark: boolean;
  onShowBenchmarkChange: (on: boolean) => void;
}) {
  const listed = projects.filter((p) => showBenchmark || !p.is_benchmark || p.id === value);
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <label className="flex items-center gap-1.5 text-[12px] text-muted">
        <span>Show</span>
        <select
          aria-label="Project filter"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className="rounded-lg border border-control bg-transparent px-2 py-1 text-[12px] text-fg-2"
        >
          <option value={ALL_PROJECTS}>All projects</option>
          {listed.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name} and linked
            </option>
          ))}
        </select>
      </label>
      <label className="flex items-center gap-1.5 text-[11.5px] text-muted">
        <input
          type="checkbox"
          checked={showBenchmark}
          onChange={(e) => onShowBenchmarkChange(e.target.checked)}
          className="accent-control"
        />
        Show benchmark projects
      </label>
    </div>
  );
}
