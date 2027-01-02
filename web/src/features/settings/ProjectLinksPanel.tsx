import * as React from "react";
import { Link, useNavigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useProjectCtx } from "@/features/ProjectContext";
import type { ProjectLinkView } from "@/lib/api";
import { errorDetail } from "@/lib/errors";
import {
  useAnswerProjectLink,
  useCreateProjectLink,
  useMyMemberships,
  useProjectLinks,
  useProjects,
  useRemoveProjectLink,
} from "@/lib/queries";
import { projectPath } from "@/lib/routes";
import type { Project } from "@/lib/types";

const selectClass =
  "h-9 max-w-sm rounded-[9px] border border-control bg-surface-2 px-3 text-[13px] text-fg outline-none disabled:cursor-not-allowed";

/** What an outgoing link grants. One sentence, so the person sees the grant before they add one. */
export const GRANT =
  "An outgoing link lets this project's agents read the other project, file items there, and add a dependency from their own item.";

/** What an incoming link grants, written from the receiving side: the OTHER project gains access. */
export function incomingGrant(other: string): string {
  return `Accepting lets ${other}'s agents read this project, file items here, and make their own items wait on ours.`;
}

function day(iso: string | null): string {
  if (!iso) return "time not recorded";
  return iso.slice(0, 10);
}

/** Who made the link, in words. A person or a key is never shown by its internal id:
 *  the reply carries no name for them. */
function creator(link: ProjectLinkView): string {
  if (link.created_by_agent_id) return link.created_by_agent_id;
  if (link.created_by_user_id) return "a person";
  if (link.created_by_key_id) return "an API key";
  return "someone not recorded";
}

function shortDate(iso: string | null): string {
  if (!iso) return "time not recorded";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return day(iso);
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

export function directionWord(direction: string): string {
  if (direction === "out") return "outgoing";
  if (direction === "in") return "incoming";
  return "direction not recorded";
}

export function otherProjectId(link: ProjectLinkView, here: string): string {
  if (link.direction === "out") return link.to_project_id;
  if (link.direction === "in") return link.from_project_id;
  if (link.from_project_id === here) return link.to_project_id;
  if (link.to_project_id === here) return link.from_project_id;
  return link.to_project_id || link.from_project_id;
}

export function projectLabel(id: string, projects: Project[] | undefined, name?: string): string {
  const found = projects?.find((p) => p.id === id);
  if (found) return `${found.name} (${found.tag})`;
  return name || id;
}

/** `removed` only when the row says so. A missing filing is not "live". */
function removalText(link: ProjectLinkView): string {
  if (link.removed_at) return `removed ${day(link.removed_at)}`;
  if (link.consent === "requested") return "waiting";
  if (link.consent === "declined") return "declined";
  if (link.filing && link.filing !== "open") return "removed";
  if (link.filing === "open") return link.made_before_owners_asked ? "live — made before owners were asked" : "live";
  return "removal not recorded";
}

/** Whether the link gives reach now. Decided from the row's facts, never from the words
 *  {@link removalText} shows: a link made before owners were asked is live too. */
export function isLive(link: ProjectLinkView): boolean {
  if (link.removed_at) return false;
  if (link.consent === "requested" || link.consent === "declined") return false;
  return link.filing === "open";
}

/** Whether the link carries a contract, and the way to the reader (GRPH-3014). An empty
 *  `contract_spec_ids` is "no contract". The owning end (`in`) of a live link with none gets a
 *  way to write one. A removed link's contract cannot be read through it, so it is only named. */
export function ContractCell({ link, live }: { link: ProjectLinkView; live: boolean }) {
  const ids = Array.isArray(link.contract_spec_ids) ? link.contract_spec_ids.filter(Boolean) : [];
  const href = `/prds/contracts/${encodeURIComponent(link.id)}`;
  if (ids.length === 0) {
    return (
      <span className="text-faint" data-testid="link-contract">
        no contract
        {live && link.direction === "in" && (
          <>
            {" · "}
            <Link to={href} className="text-fg-2 underline">Write one</Link>
          </>
        )}
      </span>
    );
  }
  if (!live) {
    return <span className="text-faint" data-testid="link-contract">carried a contract</span>;
  }
  return (
    <span data-testid="link-contract">
      <Link to={href} className="text-fg-2 underline">Read the contract</Link>
    </span>
  );
}

/** The one create path. Settings renders it inline; {@link CreateProjectLinkDialog} is the same form. */
export function CreateProjectLinkForm({ onCreated }: { onCreated?: () => void }) {
  const { active } = useProjectCtx();
  const projectId = active?.id ?? "";
  const projects = useProjects();
  const memberships = useMyMemberships();
  const create = useCreateProjectLink(projectId);
  const [target, setTarget] = React.useState("");

  if (!active) return null;

  const writable = (memberships.data ?? [])
    .filter((m) => m.access === "write" && m.project_id !== active.id)
    .map((m) => ({
      id: m.project_id,
      label: projectLabel(m.project_id, projects.data, m.project_name),
    }))
    .sort((a, b) => a.label.localeCompare(b.label));

  return (
    <>
      <form
        className="flex max-w-xl flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          if (!target) return;
          create.mutate(target, { onSuccess: () => onCreated?.() });
        }}
      >
        {memberships.isPending && <p className="text-[12px] text-faint">Loading projects you can write.</p>}
        {memberships.isError && (
          <p className="text-body text-red-500" role="alert">
            {errorDetail(memberships.error, "Could not load projects you can write")}
          </p>
        )}
        {memberships.isSuccess && writable.length === 0 && (
          <p className="text-[12px] text-faint">You have write access on no other project.</p>
        )}
        {memberships.isSuccess && writable.length > 0 && (
          <select
            aria-label="Project to link"
            className={selectClass}
            value={target}
            onChange={(e) => setTarget(e.target.value)}
          >
            <option value="">Choose a project</option>
            {writable.map((p) => (
              <option key={p.id} value={p.id}>{p.label}</option>
            ))}
          </select>
        )}
        {memberships.isSuccess && writable.length > 0 && (
          <Button type="submit" size="sm" disabled={!target || create.isPending}>
            Add outgoing link
          </Button>
        )}
      </form>
      {create.isError && (
        <p className="mt-1 text-body text-red-500" role="alert">
          {errorDetail(create.error, "Could not add the link")}
        </p>
      )}
    </>
  );
}

/** Home opens this. It is the settings form, not a second POST. */
export function CreateProjectLinkDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent data-testid="create-project-link-dialog" data-component="CreateProjectLinkDialog">
        <DialogHeader>
          <DialogTitle>Link to another project</DialogTitle>
          <DialogDescription>{GRANT}</DialogDescription>
        </DialogHeader>
        {open ? <CreateProjectLinkForm onCreated={() => onOpenChange(false)} /> : null}
      </DialogContent>
    </Dialog>
  );
}

const HEADER_TEXT =
  "A link lets this project's agents work with another project on this box, with no person relaying tickets. " +
  "It runs one way: each project that needs to reach the other creates its own link.";

function Allows({ tag }: { tag: string }) {
  const col = "space-y-1 p-3 text-[12px] text-fg-2";
  const head = "text-small font-medium uppercase tracking-wide text-faint";
  return (
    <div
      className="mb-4 grid grid-cols-1 divide-y divide-line-2 rounded-[11px] border border-line-2 bg-surface-2 sm:grid-cols-3 sm:divide-x sm:divide-y-0"
      data-testid="link-allows"
    >
      <div className={col}>
        <div className={head}>An outgoing link lets {tag} agents</div>
        <ul className="list-disc space-y-0.5 pl-4">
          <li>read the other project&apos;s items, PRDs and specs</li>
          <li>file an item onto its line or an open PRD</li>
          <li>make a {tag} item wait on one of its items</li>
        </ul>
      </div>
      <div className={col}>
        <div className={head}>Never</div>
        <ul className="list-disc space-y-0.5 pl-4">
          <li>claim, build, review or sign off its work</li>
          <li>set the status of its items or edit its PRDs</li>
          <li>reach a project that one links to in turn</li>
        </ul>
      </div>
      <div className={col}>
        <div className={head}>Filed items</div>
        <p>
          The other project&apos;s drain builds them. {tag} can edit or withdraw one until it is claimed, then only add
          notes.
        </p>
      </div>
    </div>
  );
}

/** Settings → Project → Linked projects (GRPH-2658, GRPH-3649). Lists every link touching this
 * project in the approved layout, adds an outgoing one through the dialog, and removes either
 * direction after a confirmation. */
export function ProjectLinksPanel() {
  const { active } = useProjectCtx();
  const projectId = active?.id ?? "";
  const links = useProjectLinks(projectId);
  const projects = useProjects();
  const remove = useRemoveProjectLink(projectId);
  const answer = useAnswerProjectLink(projectId);
  const [pendingRemove, setPendingRemove] = React.useState<ProjectLinkView | null>(null);
  const navigate = useNavigate();
  const openSetup = () => navigate(projectPath(active?.tag ?? "", "links/new"));

  if (!active) return null;

  const results = links.data?.results;
  const listed = Array.isArray(results) ? results : null;
  const hereTag = active.tag;

  const tagOf = (id: string) => projects.data?.find((p) => p.id === id)?.tag ?? "";
  const pair = (link: ProjectLinkView, otherId: string) => {
    const there = tagOf(otherId) || otherId;
    return link.direction === "in" ? `${there} → ${hereTag}` : `${hereTag} → ${there}`;
  };

  const waiting = (listed ?? []).filter((l) => l.consent === "requested" && !l.removed_at);
  const liveLinks = (listed ?? []).filter(isLive);
  const outgoing = liveLinks.filter((l) => l.direction === "out");
  const incoming = liveLinks.filter((l) => l.direction !== "out");
  const gone = (listed ?? []).filter((l) => !isLive(l) && !waiting.includes(l));

  const renderRow = (link: ProjectLinkView) => {
    const otherId = otherProjectId(link, active.id);
    const other = projectLabel(otherId, projects.data);
    const direction = directionWord(link.direction);
    const live = isLive(link);
    const otherProject = projects.data?.find((p) => p.id === otherId);
    const ruleCount = Array.isArray(link.rule_spec_ids) ? link.rule_spec_ids.length : 0;
    return (
      <li
        key={link.id}
        aria-label={`${direction} ${other}`}
        className="px-3 py-2.5 text-body text-fg-2"
      >
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span
                aria-hidden="true"
                className="inline-block h-3 w-3 rounded-[3px]"
                style={{ background: otherProject?.accent ?? "var(--color-faint)" }}
              />
              <span className="font-medium text-fg">{otherProject?.name ?? other}</span>
              {otherProject && (
                <span className="rounded border border-line-2 px-1.5 text-small text-muted">{otherProject.tag}</span>
              )}
              <span className="font-mono text-small text-faint">{pair(link, otherId)}</span>
              <span className="sr-only">{direction}</span>
            </div>
            <div className="mt-0.5 text-[12px] text-faint">
              Linked by {creator(link)} ·{" "}
              <time dateTime={link.created_at ?? undefined}>{shortDate(link.created_at)}</time>
              {!live && <> · {removalText(link)}</>}
              {live && link.made_before_owners_asked && <> · live — made before owners were asked</>}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px]">
            {live && (
              <Link className="text-muted underline" to={projectPath(active?.tag ?? "", `links/${link.id}`)} data-testid="link-open">
                Open
              </Link>
            )}
            <ContractCell link={link} live={live} />
            {ruleCount > 0 && <span className="text-faint" data-testid="link-rule">link rule</span>}
            {live && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="text-muted"
                onClick={() => {
                  remove.reset();
                  setPendingRemove(link);
                }}
              >
                Remove
              </Button>
            )}
          </div>
        </div>
        {link.consent === "requested" && !link.removed_at && (
          <p className="mt-1 text-[12px]" data-testid="link-waiting">
            {link.can_answer
              ? "waiting for you, as an owner of this project, to answer"
              : link.direction === "out"
                ? "waiting for the owner"
                : "waiting for the owner of this project to answer"}
            {" — "}{link.direction === "in" ? incomingGrant(other) : GRANT}
          </p>
        )}
        {link.can_answer && link.direction === "in" && link.consent !== "requested" && (
          <p className="mt-1 text-[12px]" data-testid="link-grant">{incomingGrant(other)}</p>
        )}
        {link.can_answer && (
          <div className="mt-2 flex gap-2">
            <Button
              type="button"
              size="sm"
              disabled={answer.isPending}
              onClick={() => answer.mutate({ linkId: link.id, accept: true })}
            >
              Accept
            </Button>
            {link.consent === "requested" && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                disabled={answer.isPending}
                onClick={() => answer.mutate({ linkId: link.id, accept: false })}
              >
                Decline
              </Button>
            )}
          </div>
        )}
        {answer.isError && link.can_answer && (
          <p className="mt-1 text-body text-red-500" role="alert">
            {errorDetail(answer.error, "Could not answer the request")}
          </p>
        )}
      </li>
    );
  };

  const group = (title: string, sub: string, rows: ProjectLinkView[], testid: string) =>
    rows.length === 0 ? null : (
      <section className="mb-4" data-testid={testid} aria-label={title}>
        <h3 className="text-body font-medium text-fg-2">{title}</h3>
        <p className="mb-1.5 text-[12px] text-faint">{sub}</p>
        <ul className="divide-y divide-line-2 rounded-[11px] border border-line-2 bg-surface-2">
          {rows.map(renderRow)}
        </ul>
      </section>
    );

  const empty = listed !== null && listed.length === 0;

  return (
    <div className="mb-4" id="project-links" data-testid="project-links">
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div className="max-w-2xl">
          <h2 className="text-body font-medium text-fg-2">Linked projects</h2>
          <p className="text-[12px] text-faint">{HEADER_TEXT}</p>
        </div>
        <Button type="button" size="sm" onClick={openSetup}>
          Link a project
        </Button>
      </div>

      <Allows tag={hereTag} />

      {links.isPending && <p className="mb-2 text-[12px] text-faint">Loading links.</p>}
      {links.isError && (
        <p className="mb-2 text-body text-red-500" role="alert">
          {errorDetail(links.error, "Could not load links")}
        </p>
      )}
      {links.isSuccess && listed === null && (
        <p className="mb-2 text-body text-red-500" role="status">
          The links reply did not say whether any links exist.
        </p>
      )}
      {empty && (
        <div
          className="rounded-[11px] border border-dashed border-line-2 px-4 py-6 text-center"
          data-testid="links-empty"
        >
          <p className="text-body font-medium text-fg-2">Not linked to any project</p>
          <p className="mx-auto mb-3 mt-1 max-w-md text-[12px] text-faint">
            {hereTag}&apos;s agents can only reach {hereTag}. Link another project on this box when they need to file
            work there or wait on its items.
          </p>
          <Button type="button" size="sm" onClick={openSetup}>
            Link a project
          </Button>
        </div>
      )}

      {group(
        "Waiting requests",
        "Links that wait for an owner to answer.",
        waiting,
        "links-waiting",
      )}
      {group("Outgoing", `Projects ${hereTag}'s agents can reach.`, outgoing, "links-outgoing")}
      {group(
        "Incoming",
        `Projects whose agents can reach ${hereTag}. A person here can remove one.`,
        incoming,
        "links-incoming",
      )}

      {gone.length > 0 && (
        <details className="mb-4" data-testid="links-removed">
          <summary className="cursor-pointer text-[12px] text-muted">
            {gone.length} removed {gone.length === 1 ? "link" : "links"}
          </summary>
          <ul className="mt-1.5 divide-y divide-line-2 rounded-[11px] border border-line-2 bg-surface-2">
            {gone.map(renderRow)}
          </ul>
        </details>
      )}

      <Dialog open={pendingRemove !== null} onOpenChange={(o) => { if (!o) setPendingRemove(null); }}>
        <DialogContent data-testid="remove-project-link-dialog">
          <DialogHeader>
            <DialogTitle>
              Remove the link {pendingRemove ? pair(pendingRemove, otherProjectId(pendingRemove, active.id)) : ""}?
            </DialogTitle>
            <DialogDescription>
              New filing through it stops right away. Items already filed stay, and a wait on one still clears when
              that work merges. Recorded in the activity of both projects.
            </DialogDescription>
          </DialogHeader>
          {remove.isError && (
            <p className="text-body text-red-500" role="alert">
              {errorDetail(remove.error, "Could not remove the link")}
            </p>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" size="sm" variant="ghost" onClick={() => setPendingRemove(null)}>
              Keep link
            </Button>
            <Button
              type="button"
              size="sm"
              variant="danger"
              disabled={remove.isPending}
              onClick={() => {
                if (pendingRemove) remove.mutate(pendingRemove.id, { onSuccess: () => setPendingRemove(null) });
              }}
            >
              Remove link
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
