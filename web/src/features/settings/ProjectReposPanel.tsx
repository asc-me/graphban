import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useUpdateProject } from "@/lib/queries";
import type { Project } from "@/lib/types";

/** Every repository the project owns, `repo_url` first; an older server sends only that. */
export function projectRepos(p: Pick<Project, "repos" | "repo_url">): string[] {
  const listed = (p.repos ?? []).filter(Boolean);
  if (p.repo_url && !listed.includes(p.repo_url)) return [p.repo_url, ...listed];
  return listed;
}

/** Settings → Project → Repositories (GRPH-2689). A project can own several repositories — a
 * product split across `web` and `api` is one project — and a checkout of any of them resolves
 * to it. The first is the one older clients read as `repo_url`. Each write sends the whole list;
 * the server normalizes it (`git@github.com:Acme/App.git` → `github.com/acme/app`). */
export function ProjectReposPanel() {
  const { active } = useProjectCtx();
  const update = useUpdateProject();
  const [draft, setDraft] = React.useState("");
  if (!active) return null;
  const repos = projectRepos(active);

  function save(kept: string[], added?: string) {
    // Project writes take remotes. Restore the suffix on stored keys like app.git
    // so the server keeps the full name when it strips the transport suffix.
    const next = kept.map((key) => key.endsWith(".git") ? key + ".git" : key);
    if (added) next.push(added);
    update.mutate({ id: active!.id, body: { repos: next } }, { onSuccess: () => setDraft("") });
  }

  return (
    <div className="mb-4" data-testid="project-repos">
      <div className="text-body font-medium text-fg-2">Repositories</div>
      <p className="mb-2 text-[12px] text-faint">
        A checkout whose git remote is any of these resolves to this project — for{" "}
        <code>gban setup</code>, <code>gban adopt</code> and the agents started in it. The first is the
        project&apos;s primary repository.
      </p>
      {repos.length === 0 ? (
        <p className="mb-2 text-body text-faint">No repository set yet.</p>
      ) : (
        <ul className="mb-2 space-y-1">
          {repos.map((r, i) => (
            <li key={r} className="flex items-center gap-2 text-body text-fg-2">
              <code>{r}</code>
              {i === 0 && <span className="text-[12px] text-faint">primary</span>}
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={`Remove ${r}`}
                disabled={update.isPending}
                onClick={() => save(repos.filter((x) => x !== r))}
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
      )}
      <form
        className="flex max-w-md items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          const value = draft.trim();
          if (value) save(repos, value);
        }}
      >
        <Input
          aria-label="Add a repository"
          placeholder="github.com/acme/api"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
        />
        <Button type="submit" size="sm" disabled={!draft.trim() || update.isPending}>
          Add
        </Button>
      </form>
      {update.isError && <p className="mt-1 text-body text-red-500">{errorDetail(update.error, "Could not save")}</p>}
    </div>
  );
}
