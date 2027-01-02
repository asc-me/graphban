import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { projectRepos } from "@/features/settings/ProjectReposPanel";
import { errorDetail } from "@/lib/errors";
import { relTime } from "@/lib/relTime";
import { useContribution, useSetContribution } from "@/lib/queries";
import type {
  ContributionLastLook,
  ContributionMethod,
  ContributionSetting,
  ContributionWrite,
} from "@/lib/types";

export const CONTRIBUTION_METHODS: { value: ContributionMethod; label: string; hint: string }[] = [
  {
    value: "own",
    label: "Own repository",
    hint: "Branches are pushed here and finished work goes nowhere else.",
  },
  {
    value: "fork",
    label: "Fork",
    hint: "Branches are pushed here; finished work is sent to the target by PR.",
  },
  {
    value: "follow",
    label: "Follow",
    hint: "Branches are pushed here and kept in step with the target; no PRs are sent.",
  },
  {
    value: "shared",
    label: "Shared",
    hint: "This repository is run by someone else; its integration branch follows the target branch.",
  },
];

/** The command that installs the standing watcher for this project (GRPH-3720).
 * `until --on target-moved` takes one pass and exits, so the service form is the one
 * that keeps looking; it is run from the repository's checkout. `gban` supplies the
 * stored key and resolves a relative `--repo` to an absolute path before it forwards
 * the arguments. The service refuses a relative path: the unit runs under the
 * supervisor, whose working directory is not this checkout. `--server` is required
 * and is the server this page was served from; the project id is the active project.
 * The service name carries the project id, so a second fork on the same machine gets its
 * own service; running the command again for one project is a reinstall. */
export function watcherCommand(projectId: string, server: string): string {
  const base = (server || "").replace(/\/+$/, "");
  return (
    `gban fleet service install --name target-moved-${projectId} -- --repo .` +
    (base ? ` --server ${base}` : "") +
    ` --project ${projectId} --on target-moved`
  );
}

/** Split the paths-never-sent field into the server's list: one per line or comma separated. */
export function contributionPaths(raw: string): string[] {
  return raw
    .split(/[\n,]/)
    .map((p) => p.trim())
    .filter(Boolean);
}

type Draft = {
  method: ContributionMethod;
  target_repo: string;
  target_branch: string;
  auto_merge: boolean;
  never_sent_paths: string;
};

function draftFrom(setting: ContributionSetting): Draft {
  return {
    method: setting.method,
    target_repo: setting.target_repo ?? "",
    target_branch: setting.target_branch ?? "",
    auto_merge: setting.auto_merge,
    never_sent_paths: (setting.never_sent_paths ?? []).join("\n"),
  };
}

function draftsEqual(a: Draft, b: Draft): boolean {
  return (
    a.method === b.method &&
    a.target_repo === b.target_repo &&
    a.target_branch === b.target_branch &&
    a.auto_merge === b.auto_merge &&
    a.never_sent_paths === b.never_sent_paths
  );
}

/** What a save sends. `own` hides every other field, and `follow` hides the paths,
 * so those saves repeat the stored values instead of blanking them. `shared`'s
 * target is the repository itself. */
function draftToSave(setting: ContributionSetting, draft: Draft): Draft {
  if (draft.method === "own") return { ...draftFrom(setting), method: "own" };
  if (draft.method === "follow") {
    return { ...draft, never_sent_paths: (setting.never_sent_paths ?? []).join("\n") };
  }
  if (draft.method === "shared") return { ...draft, target_repo: setting.repo };
  return draft;
}

function bodyFrom(repo: string, draft: Draft): ContributionWrite {
  const targetRepo = draft.target_repo.trim();
  const targetBranch = draft.target_branch.trim();
  return {
    repo,
    method: draft.method,
    target_repo: targetRepo || null,
    target_branch: targetBranch || null,
    auto_merge: draft.auto_merge,
    never_sent_paths: contributionPaths(draft.never_sent_paths),
  };
}

/** The PR-open fact. Absent and null are "not checked" — never a guess from readability. */
function prFact(value: boolean | null | undefined): "yes" | "no" | "not checked" {
  if (value === true) return "yes";
  if (value === false) return "no";
  return "not checked";
}

/** The watcher's last look at the target (GRPH-3720): commits behind, whether a trial
 * update would conflict and when it looked. A failed look says so with its time and a
 * fixed reason and shows no number; no look yet says so. */
function LastLook({ look }: { look: ContributionLastLook | null | undefined }) {
  if (!look) {
    return (
      <p className="text-body text-faint" data-testid="contribution-look-none">
        No look at the target yet.
      </p>
    );
  }
  if (look.failed) {
    return (
      <p className="text-body text-fg-2" data-testid="contribution-look-failed">
        Last look failed at{" "}
        <time dateTime={look.looked_at} title={look.looked_at}>
          {relTime(look.looked_at)}
        </time>
        {look.reason ? ` (${look.reason})` : ""}. Commits behind unknown.
      </p>
    );
  }
  const count = look.conflict_count ?? 0;
  const conflictText =
    look.conflict === true
      ? `would conflict in ${count} file${count === 1 ? "" : "s"}`
      : look.conflict === false
        ? "would merge cleanly"
        : "was not checked";
  return (
    <div data-testid="contribution-look">
      <p className="text-body text-fg-2" data-testid="contribution-look-behind">
        Commits behind: <strong>{look.behind ?? "unknown"}</strong>
      </p>
      <p className="text-body text-fg-2" data-testid="contribution-look-conflict">
        Trial update: <strong>{conflictText}</strong>
      </p>
      <p className="mt-1 text-[12px] text-faint">
        Looked{" "}
        <time dateTime={look.looked_at} title={look.looked_at}>
          {relTime(look.looked_at)}
        </time>
      </p>
    </div>
  );
}

/** Settings → Project → Where work goes (GRPH-3559, P170). One block per project repository.
 * `own` shows the method, its hint and Save; fork, follow and shared also show the target,
 * the branch list, and whether clean updates merge by themselves. Follow sends nothing, so
 * it hides the paths and the PR row. The watcher box follows the saved method. Reading the
 * target and opening a PR there are separate facts. With no watcher report the target is
 * not shown as readable, and the panel names the command that starts one. */
export function ContributionPanel() {
  const { active } = useProjectCtx();
  if (!active) return null;
  const repos = projectRepos(active);
  return (
    <div className="mb-4" data-testid="contribution-panel">
      <div className="text-body font-medium text-fg-2">Where work goes</div>
      <p className="mb-2 text-[12px] text-faint">
        How each repository of this project contributes work. Only a signed-in owner or admin can
        change it. A repository with no setting keeps its work in this repository.
      </p>
      {repos.length === 0 ? (
        <p className="text-body text-faint">No repository set yet. Add one under Repositories.</p>
      ) : (
        <div className="space-y-3">
          {repos.map((repo) => (
            <ContributionBlock key={repo} projectId={active.id} repo={repo} />
          ))}
        </div>
      )}
    </div>
  );
}

function ContributionBlock({ projectId, repo }: { projectId: string; repo: string }) {
  const query = useContribution(projectId, repo);
  const save = useSetContribution(projectId, repo);
  const setting = query.data;
  const [draft, setDraft] = React.useState<Draft | null>(null);
  const [saved, setSaved] = React.useState(false);
  // The last draft that matched the server. A refetch may replace `setting` while a
  // person is still typing in another repository; only a clean draft takes the new value.
  const draftRef = React.useRef<Draft | null>(null);
  const baselineRef = React.useRef<Draft | null>(null);
  // The target a fork or follow had before `shared` forced the repository itself.
  const priorTarget = React.useRef<string | null>(null);

  React.useEffect(() => {
    if (!setting) return;
    const next = draftFrom(setting);
    const currentDraft = draftRef.current;
    const baseline = baselineRef.current;
    const unsaved =
      baseline !== null && currentDraft !== null && !draftsEqual(currentDraft, baseline);
    if (unsaved) return;
    baselineRef.current = next;
    if (currentDraft === null || !draftsEqual(currentDraft, next)) {
      draftRef.current = next;
      setDraft(next);
    }
  }, [setting]);

  // Render from the server setting on first paint and keep the local draft once edited, so a
  // just-loaded panel never flashes empty and its wrapper element does not get replaced.
  const current = draft ?? (setting ? draftFrom(setting) : null);
  const shell = (children: React.ReactNode) => (
    <div
      className="rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5"
      data-testid={`contribution-block-${repo}`}
    >
      <div className="mb-2 font-mono text-[12px] text-fg-2">{repo}</div>
      {children}
    </div>
  );

  if (query.isLoading && !setting) {
    return shell(<p className="text-[12px] text-faint">Loading contribution setting…</p>);
  }
  if (query.isError && !setting) {
    return shell(
      <p className="text-body text-red-500">
        {errorDetail(query.error, "Could not load contribution setting")}
      </p>,
    );
  }
  if (!setting || !current) return shell(null);

  const id = `${projectId}-${repo}`.replace(/[^a-zA-Z0-9_-]/g, "-");
  const branchListId = `${id}-branches`;
  const checkedAt = setting.target_checked_at;
  const reported = setting.target_state !== "unknown" && !!checkedAt;
  const readable = setting.target_state === "readable";
  const branches = setting.branches ?? [];
  const selectedMethod = CONTRIBUTION_METHODS.find((m) => m.value === current.method);
  const draftMethod = current.method;
  const savedMethod = setting.method;
  // The form follows the method being edited. The watcher follows the method already
  // stored, so picking a method and not saving it does not claim a watcher state.
  const showDetails = draftMethod !== "own";
  const showPaths = draftMethod === "fork" || draftMethod === "shared";
  const showWatcher = savedMethod !== "own";
  const showPr =
    (savedMethod === "fork" || savedMethod === "shared") && draftMethod !== "follow";
  const sharedTarget = draftMethod === "shared";
  const server = typeof window !== "undefined" ? window.location.origin : "";
  const command = watcherCommand(projectId, server);

  function update(patch: Partial<Draft>) {
    const next = { ...current!, ...patch };
    draftRef.current = next;
    setDraft(next);
    setSaved(false);
  }

  function pickMethod(method: ContributionMethod) {
    const patch: Partial<Draft> = { method };
    if (setting!.method === "own" && current!.method === "own" && method !== "own") {
      patch.auto_merge = true;
    }
    const self = setting!.repo;
    if (method === "shared") {
      // Shared's target is this repository. Remember a different one so leaving
      // shared does not keep sending the repository as a fork or follow target.
      const previous = current!.target_repo.trim();
      if (previous && previous !== self) priorTarget.current = previous;
      patch.target_repo = self;
    } else if (
      (method === "fork" || method === "follow") &&
      current!.target_repo.trim() === self
    ) {
      const restored = priorTarget.current;
      patch.target_repo = restored && restored !== self ? restored : "";
    }
    update(patch);
  }

  function submit() {
    const sending = draftToSave(setting!, current!);
    draftRef.current = sending;
    setDraft(sending);
    save.mutate(bodyFrom(setting!.repo, sending), {
      onSuccess: (savedSetting) => {
        // An edit that landed while the request was in flight is still unsaved.
        if (!draftRef.current || !draftsEqual(draftRef.current, sending)) return;
        const echoed = draftFrom(savedSetting);
        baselineRef.current = echoed;
        draftRef.current = echoed;
        setDraft(echoed);
        setSaved(true);
      },
    });
  }

  return shell(
    <>
      <div className="mb-2">
        <label className="mb-1 block text-[12px] text-faint" htmlFor={`${id}-method`}>
          Method
        </label>
        <select
          id={`${id}-method`}
          aria-label="Method"
          className="h-8 w-full max-w-sm rounded-[6px] border border-control bg-surface-2 px-2 text-body"
          value={current.method}
          disabled={save.isPending}
          onChange={(e) => pickMethod(e.target.value as ContributionMethod)}
        >
          {CONTRIBUTION_METHODS.map((m) => (
            <option key={m.value} value={m.value}>
              {m.label}
            </option>
          ))}
        </select>
        {selectedMethod && (
          <p className="mt-1 text-[12px] text-faint">{selectedMethod.hint}</p>
        )}
      </div>

      {showDetails && (
        <>
          <div className="mb-2 grid max-w-xl grid-cols-1 gap-2 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-[12px] text-faint" htmlFor={`${id}-target-repo`}>
                Target repository
              </label>
              <Input
                id={`${id}-target-repo`}
                aria-label="Target repository"
                placeholder="github.com/acme/project"
                value={sharedTarget ? setting.repo : current.target_repo}
                readOnly={sharedTarget}
                disabled={save.isPending}
                onChange={(e) => {
                  if (!sharedTarget) update({ target_repo: e.target.value });
                }}
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] text-faint" htmlFor={`${id}-target-branch`}>
                Target branch
              </label>
              <Input
                id={`${id}-target-branch`}
                aria-label="Target branch"
                placeholder="main"
                list={branches.length ? branchListId : undefined}
                value={current.target_branch}
                disabled={save.isPending}
                onChange={(e) => update({ target_branch: e.target.value })}
              />
              {branches.length > 0 && (
                <datalist id={branchListId}>
                  {branches.map((b) => (
                    <option key={b.name} value={b.name} />
                  ))}
                </datalist>
              )}
            </div>
          </div>

          <div className="mb-2">
            <div className="mb-1 text-[12px] text-faint">Target branches</div>
            {branches.length > 0 ? (
              <ul className="space-y-1" data-testid="contribution-branches">
                {branches.map((b, i) => (
                  <li key={b.name} className="flex items-center gap-2 text-body text-fg-2">
                    <button
                      type="button"
                      className="font-mono text-[12px] underline-offset-2 hover:underline"
                      disabled={save.isPending}
                      onClick={() => update({ target_branch: b.name })}
                    >
                      {b.name}
                    </button>
                    <span className="text-[12px] text-faint">
                      {b.merged_count} merged PR{b.merged_count === 1 ? "" : "s"} in the last 30 days
                    </span>
                    {i === 0 && b.merged_count > 0 && (
                      <span className="rounded-md border border-line-2 px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-wide text-muted">
                        busiest
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-[12px] text-faint" data-testid="contribution-branches-empty">
                No branch list with merge counts has been reported yet. Run <code>gban setup</code>{" "}
                in the checkout to list the target&apos;s branches.
              </p>
            )}
          </div>

          <label className="mb-2 flex cursor-pointer items-start gap-2.5 text-body text-fg-2">
            <input
              type="checkbox"
              className="mt-0.5 accent-accent"
              aria-label="Clean updates merge by themselves"
              checked={current.auto_merge}
              disabled={save.isPending}
              onChange={(e) => update({ auto_merge: e.target.checked })}
            />
            <span>
              Clean updates merge by themselves
              <span className="mt-0.5 block text-[12px] leading-snug text-faint">
                Only after tests pass. With no CI and no test command, a clean update waits for a
                person.
              </span>
            </span>
          </label>

          {showPaths && (
            <div className="mb-2">
              <label className="mb-1 block text-[12px] text-faint" htmlFor={`${id}-paths`}>
                Paths never sent
              </label>
              <Textarea
                id={`${id}-paths`}
                aria-label="Paths never sent"
                rows={2}
                placeholder={"vendor/\n*.lock"}
                value={current.never_sent_paths}
                disabled={save.isPending}
                onChange={(e) => update({ never_sent_paths: e.target.value })}
              />
              <p className="mt-1 text-[12px] text-faint">
                One path per line (or comma separated); these are left out of work sent to the
                target.
              </p>
            </div>
          )}
        </>
      )}

      {showWatcher && (
        <div
          className="mb-3 rounded-[8px] border border-line-2 bg-surface px-2.5 py-2"
          data-testid="contribution-watcher"
        >
          <div className="mb-1 text-[12px] font-medium text-fg-2">Watcher</div>
          {reported ? (
            <>
              <p className="text-body text-fg-2" data-testid="contribution-can-read">
                Watcher can read target: <strong>{readable ? "yes" : "no"}</strong>
              </p>
              {showPr && (
                <p className="text-body text-fg-2" data-testid="contribution-can-open-pr">
                  Watcher can open a PR there: <strong>{prFact(setting.target_can_open_pr)}</strong>
                </p>
              )}
              <p className="mt-1 text-[12px] text-faint">
                Last looked{" "}
                <time dateTime={checkedAt!} title={checkedAt!}>
                  {relTime(checkedAt)}
                </time>
              </p>
            </>
          ) : (
            <>
              <p className="text-body text-fg-2" data-testid="contribution-no-watcher">
                No watcher has reported for this repository&apos;s target yet. Start one from the
                repository&apos;s checkout with <code>{command}</code>.
              </p>
              <p className="text-body text-fg-2" data-testid="contribution-can-read">
                Watcher can read target: <strong>not reported</strong>
              </p>
              {showPr && (
                <p className="text-body text-fg-2" data-testid="contribution-can-open-pr">
                  Watcher can open a PR there: <strong>not reported</strong>
                </p>
              )}
            </>
          )}
          <div className="mt-2 border-t border-line-2 pt-2" data-testid="contribution-last-look">
            <div className="mb-1 text-[12px] font-medium text-fg-2">Target update</div>
            <LastLook look={setting.last_look ?? null} />
          </div>
        </div>
      )}

      <div className="flex items-center gap-2">
        <Button type="button" size="sm" disabled={save.isPending} onClick={submit}>
          {save.isPending ? "Saving…" : saved ? "Saved" : "Save contribution"}
        </Button>
        {save.isError && (
          <p className="text-body text-red-500">
            {errorDetail(save.error, "Could not save contribution setting")}
          </p>
        )}
      </div>
    </>,
  );
}
