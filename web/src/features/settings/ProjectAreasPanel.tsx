import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useProjectAreas, usePutProjectAreas } from "@/lib/queries";
import type { ProjectArea } from "@/lib/types";

/** Settings → Project → Areas (GRPH-3486). A short list of parts of the code and subjects that
 * cross folders; each has a path list. A task's area is suggested from its touchpoints, and a
 * subject wins over a part of the code. Removing one stops suggesting it; tasks keep it. Each
 * write sends the whole list. */
export function ProjectAreasPanel() {
  const { active } = useProjectCtx();
  const areas = useProjectAreas(active?.id ?? "");
  const put = usePutProjectAreas(active?.id ?? "");
  const [name, setName] = React.useState("");
  const [kind, setKind] = React.useState<ProjectArea["kind"]>("code");
  const [paths, setPaths] = React.useState("");
  if (!active) return null;
  const list = areas.data?.areas ?? [];

  function save(next: ProjectArea[], done?: () => void) {
    put.mutate(next, { onSuccess: done });
  }

  function add() {
    const entry: ProjectArea = {
      name: name.trim(),
      kind,
      paths: paths.split(",").map((p) => p.trim()).filter(Boolean),
    };
    if (!entry.name) return;
    save([...list, entry], () => {
      setName("");
      setPaths("");
    });
  }

  return (
    <div className="mb-4" data-testid="project-areas">
      <div className="text-body font-medium text-fg-2">Areas</div>
      <p className="mb-2 text-[12px] text-faint">
        A task&apos;s area is suggested from the files it touches. A subject wins over a part of the
        code; a task that matches nothing, or ties, has no area until someone picks one.
      </p>
      {list.length === 0 ? (
        <p className="mb-2 text-body text-faint">No areas yet.</p>
      ) : (
        <ul className="mb-2 space-y-1">
          {list.map((a) => (
            <li key={a.name} className="flex items-center gap-2 text-body text-fg-2">
              <span className="font-medium">{a.name}</span>
              <span className="text-[12px] text-faint">{a.kind === "subject" ? "subject" : "code"}</span>
              <code className="truncate">{a.paths.join(", ")}</code>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={`Remove ${a.name}`}
                disabled={put.isPending}
                onClick={() => save(list.filter((x) => x.name !== a.name))}
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
      )}
      <div className="flex items-center gap-2">
        <Input aria-label="Area name" placeholder="name" value={name} onChange={(e) => setName(e.target.value)} />
        <select
          aria-label="Area kind"
          value={kind}
          onChange={(e) => setKind(e.target.value as ProjectArea["kind"])}
          className="h-8 rounded border border-border bg-transparent px-2 text-body"
        >
          <option value="code">part of the code</option>
          <option value="subject">subject</option>
        </select>
        <Input aria-label="Area paths" placeholder="paths, comma separated" value={paths} onChange={(e) => setPaths(e.target.value)} />
        <Button type="button" size="sm" disabled={put.isPending || !name.trim()} onClick={add}>
          Add
        </Button>
      </div>
      {put.isError && <p className="mt-1 text-body text-red-500">{errorDetail(put.error, "Could not save")}</p>}
    </div>
  );
}
