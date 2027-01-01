import * as React from "react";
import { Link } from "react-router-dom";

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

function creator(link: ProjectLinkView): string {
  if (link.created_by_user_id) return `user ${link.created_by_user_id}`;
  if (link.created_by_agent_id) return `agent ${link.created_by_agent_id}`;
  if (link.created_by_key_id) return `key ${link.created_by_key_id}`;
  return "not recorded";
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

/** Settings → Project → Linked projects (GRPH-2658). Lists every link touching this
 * project, adds an outgoing one, and removes either direction after a confirmation. */
export function ProjectLinksPanel() {
  const { active } = useProjectCtx();
  const projectId = active?.id ?? "";
  const links = useProjectLinks(projectId);
  const projects = useProjects();
  const remove = useRemoveProjectLink(projectId);
  const answer = useAnswerProjectLink(projectId);
  const [pendingRemove, setPendingRemove] = React.useState<string | null>(null);

  if (!active) return null;

  const results = links.data?.results;
  const listed = Array.isArray(results) ? results : null;

  return (
    <div className="mb-4" id="project-links" data-testid="project-links">
      <div className="text-body font-medium text-fg-2">Linked projects</div>
      <p className="mb-2 text-[12px] text-faint">{GRANT}</p>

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
      {listed !== null && listed.length === 0 && (
        <p className="mb-2 text-[12px] text-faint">This project has no links.</p>
      )}
      {listed !== null && listed.length > 0 && (
        <ul className="mb-3 space-y-2">
          {listed.map((link) => {
            const otherId = otherProjectId(link, active.id);
            const other = projectLabel(otherId, projects.data);
            const direction = directionWord(link.direction);
            const live = isLive(link);
            return (
              <li
                key={link.id}
                aria-label={`${direction} ${other}`}
                className="rounded-[11px] border border-line-2 bg-surface-2 px-3 py-2.5 text-body text-fg-2"
              >
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span className="font-medium">{direction}</span>
                  <span>{other}</span>
                  <span className="text-faint">Created by {creator(link)}</span>
                  <time dateTime={link.created_at ?? undefined} className="text-faint">{day(link.created_at)}</time>
                  <span className="text-faint">{removalText(link)}</span>
                  <ContractCell link={link} live={live} />
                </div>
                {link.consent === "requested" && !link.removed_at && (
                  <p className="mt-1" data-testid="link-waiting">
                    {link.direction === "out"
                      ? "waiting for the owner"
                      : "waiting for the owner of this project to answer"}
                    {" — "}{link.direction === "in" ? incomingGrant(other) : GRANT}
                  </p>
                )}
                {link.can_answer && link.direction === "in" && link.consent !== "requested" && (
                  <p className="mt-1" data-testid="link-grant">{incomingGrant(other)}</p>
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
                {live && pendingRemove !== link.id && (
                  <Button
                    type="button"
                    size="sm"
                    variant="danger"
                    className="mt-2"
                    onClick={() => setPendingRemove(link.id)}
                  >
                    Remove {direction} link
                  </Button>
                )}
                {live && pendingRemove === link.id && (
                  <div className="mt-2">
                    <p>New filing through it will stop. Items already filed stay.</p>
                    <div className="mt-2 flex gap-2">
                      <Button
                        type="button"
                        size="sm"
                        variant="danger"
                        disabled={remove.isPending}
                        onClick={() => remove.mutate(link.id, { onSuccess: () => setPendingRemove(null) })}
                      >
                        Confirm remove
                      </Button>
                      <Button type="button" size="sm" variant="ghost" onClick={() => setPendingRemove(null)}>
                        Cancel
                      </Button>
                    </div>
                    {remove.isError && (
                      <p className="mt-1 text-body text-red-500" role="alert">
                        {errorDetail(remove.error, "Could not remove the link")}
                      </p>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}

      <CreateProjectLinkForm />
    </div>
  );
}
