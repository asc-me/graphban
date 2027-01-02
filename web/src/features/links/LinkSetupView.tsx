import * as React from "react";
import { Link, useNavigate } from "react-router-dom";

import { ProjectTile } from "@/components/ProjectTile";
import { Button } from "@/components/ui/button";
import { LinkActionsList, ALL_LINK_ACTIONS, type LinkLists } from "@/features/links/LinkActionsList";
import { useProjectCtx } from "@/features/ProjectContext";
import { errorDetail } from "@/lib/errors";
import { useCreateProjectLink, useMyMemberships, useProjects } from "@/lib/queries";
import { settingsPath } from "@/lib/routes";

/** The line under "Have two agents agree a contract". */
const ALWAYS =
  "Agents can always read what they opened. No link lets them grill or approve the other project's PRDs, " +
  "or claim, build, review or close its tickets.";

/**
 * `links/new` (GRPH-3677): pick a project, set what agents can do each way, and link, on one
 * screen. A person who owns both projects gets a live link; a person who owns one sends a request
 * its owner answers in Triage. After linking it goes back to Linked projects until a page for the
 * link exists.
 */
export function LinkSetupView() {
  const { active } = useProjectCtx();
  const projects = useProjects();
  const memberships = useMyMemberships();
  const create = useCreateProjectLink(active?.id ?? "");
  const navigate = useNavigate();
  const [target, setTarget] = React.useState("");
  const [lists, setLists] = React.useState<LinkLists>({
    forward: [...ALL_LINK_ACTIONS],
    back: [...ALL_LINK_ACTIONS],
  });
  const [agree, setAgree] = React.useState(true);

  if (!active) return null;

  const mine = new Map((memberships.data ?? []).map((m) => [m.project_id, m]));
  const ownsHere = mine.get(active.id)?.role === "owner";
  const others = (projects.data ?? []).filter((p) => p.id !== active.id);
  const rowFor = (id: string) => {
    const m = mine.get(id);
    if (!m || m.access !== "write") return { pickable: false, note: "You need write access to link it" };
    return m.role === "owner"
      ? { pickable: true, note: "You own it" }
      : { pickable: true, note: "Its owner will be asked" };
  };
  const chosen = others.find((p) => p.id === target);
  const ownsBoth = ownsHere && !!chosen && mine.get(chosen.id)?.role === "owner";
  // The owner to ask is whichever end the person does not own.
  const asked = chosen ? (!ownsHere ? active : chosen) : null;
  const forwardLabel = `${active.tag} in ${chosen?.tag ?? "other"}`;
  const backLabel = `${chosen?.tag ?? "other"} in ${active.tag}`;
  // Until the link has a page of its own, linking returns to Linked projects.
  const linkedProjects = `${settingsPath("project")}#project-links`;

  return (
    <div data-testid="link-setup" className="mx-auto w-full max-w-[760px] px-4 py-6">
      <Link to={linkedProjects} className="text-[13px] text-muted hover:text-fg">
        ← Linked projects
      </Link>
      <h1 className="mt-3 break-words text-[21px] font-semibold text-fg">
        Link {active.name} to another project
      </h1>
      <p className="mt-1 text-body text-muted">
        Pick the project and choose what agents can do. Two agents can then agree a contract, and you sign it.
      </p>

      <section className="mt-6" aria-labelledby="link-which">
        <h2 id="link-which" className="mb-2 text-body font-medium text-fg-2">Which project?</h2>
        {memberships.isError && (
          <p role="alert" className="text-body text-red-500">
            {errorDetail(memberships.error, "Could not load the projects you can link")}
          </p>
        )}
        <div role="radiogroup" aria-labelledby="link-which" className="space-y-1.5">
          {others.map((p) => {
            const r = rowFor(p.id);
            return (
              <label
                key={p.id}
                className={
                  "flex min-w-0 items-center gap-3 rounded-[11px] border px-3 py-2 " +
                  (target === p.id ? "border-fg-2 bg-surface-3 " : "border-line-2 bg-surface-2 ") +
                  (r.pickable ? "cursor-pointer" : "cursor-not-allowed opacity-60")
                }
              >
                <input
                  type="radio"
                  name="link-project"
                  value={p.id}
                  checked={target === p.id}
                  disabled={!r.pickable}
                  onChange={() => setTarget(p.id)}
                  aria-label={p.name}
                />
                <ProjectTile project={p} size={28} />
                <span className="min-w-0 flex-1">
                  <span className="font-medium text-fg">{p.name}</span>{" "}
                  <span className="rounded border border-line-2 px-1.5 text-small text-muted">{p.tag}</span>
                  <span className="block text-[12px] text-faint">{r.note}</span>
                </span>
              </label>
            );
          })}
          {projects.isSuccess && others.length === 0 && (
            <p className="text-[12px] text-faint">There is no other project to link.</p>
          )}
        </div>
      </section>

      <section className="mt-6" aria-labelledby="link-what">
        <h2 id="link-what" className="mb-2 text-body font-medium text-fg-2">What can agents do?</h2>
        <LinkActionsList value={lists} onChange={setLists} forwardLabel={forwardLabel} backLabel={backLabel} />
        <p className="mt-2 text-[12px] text-faint">{ALWAYS}</p>
      </section>

      <label className="mt-5 flex items-center gap-2 text-body text-fg-2">
        <input
          type="checkbox"
          role="switch"
          aria-checked={agree}
          checked={agree}
          onChange={(e) => setAgree(e.target.checked)}
        />
        Have two agents agree a contract
      </label>

      <div className="mt-5 flex flex-wrap items-center gap-3">
        <Button
          type="button"
          disabled={!chosen || create.isPending}
          onClick={() => {
            if (!chosen) return;
            create.mutate(
              {
                to: chosen.id,
                ask: { forward_actions: lists.forward, back_actions: lists.back, agree_contract: agree },
              },
              { onSuccess: () => navigate(linkedProjects) },
            );
          }}
        >
          {ownsBoth ? "Link projects" : `Ask ${asked?.name ?? "the other project"}'s owner`}
        </Button>
        <span data-testid="link-next" className="text-[12px] text-muted">
          {!chosen
            ? "Choose a project first."
            : ownsBoth
              ? "You own both, so the link goes live now."
              : `${asked?.name}'s owner is asked in Triage. The link goes live when they agree.`}
        </span>
      </div>
      {create.isError && (
        <p role="alert" className="mt-2 text-body text-red-500">
          {errorDetail(create.error, "Could not link the projects")}
        </p>
      )}
    </div>
  );
}
