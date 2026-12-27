import type { Project } from "@/lib/types";

export const ALL_PROJECTS = "__all__";

/** The Live project filter (GRPH-2937): all projects, or one project and its linked projects. */
export function LiveFilter({
  value,
  projects,
  onChange,
}: {
  value: string;
  projects: Pick<Project, "id" | "name">[];
  onChange: (value: string) => void;
}) {
  return (
    <label className="flex items-center gap-1.5 text-[12px] text-muted">
      <span>Projects</span>
      <select
        aria-label="Project filter"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="rounded-lg border border-control bg-transparent px-2 py-1 text-[12px] text-fg-2"
      >
        <option value={ALL_PROJECTS}>All projects</option>
        {projects.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name} and linked
          </option>
        ))}
      </select>
    </label>
  );
}
