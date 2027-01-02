import { Link, useParams } from "react-router-dom";

import { ProjectTile } from "@/components/ProjectTile";
import { Button } from "@/components/ui/button";
import { LinkAgents } from "@/features/links/LinkAgents";
import { LinkClauses } from "@/features/links/LinkClauses";
import { useProjectCtx } from "@/features/ProjectContext";
import type { LinkPage, LinkPageEnd } from "@/lib/api";
import { errorDetail } from "@/lib/errors";
import { useLinkPage, useRemoveProjectLink } from "@/lib/queries";
import { projectPath, settingsPath } from "@/lib/routes";

import "./link-page.css";

const tile = (e: LinkPageEnd) => ({ tag: e.tag, accent: e.accent, accent2: null, pattern: "none" }) as never;

function Steps({ page }: { page: LinkPage }) {
  return (
    <ol className="flex flex-wrap gap-2" aria-label="Steps" data-testid="link-steps">
      {page.steps.map((s) => (
        <li
          key={s.key}
          data-testid={`link-step-${s.key}`}
          data-current={s.current ? "true" : "false"}
          className={
            "rounded-full border px-3 py-1 text-[12px] " +
            (s.current ? "border-transparent bg-fg text-bg" : "border-line-2 text-muted")
          }
        >
          {s.done && <span aria-label="done">✓ </span>}
          {s.label}
        </li>
      ))}
    </ol>
  );
}

function Waiting({ page }: { page: LinkPage }) {
  const { active } = useProjectCtx();
  const remove = useRemoveProjectLink(page.link.from_project_id);
  const list = (xs: string[]) => (xs.length ? xs.map((x) => x.replace(/_/g, " ")).join(", ") : "nothing");
  return (
    <div className="rounded-[11px] border border-line-2 bg-surface-2 p-3 text-[13px]" data-testid="link-waiting">
      <p className="text-fg">
        Asked for: {page.from_project.tag} in {page.to_project.tag}: {list(page.asked.forward_actions)}.{" "}
        {page.to_project.tag} in {page.from_project.tag}: {list(page.asked.back_actions)}.
      </p>
      {active && (
        <Button type="button" size="sm" variant="outline" className="mt-2" disabled={remove.isPending}
          onClick={() => remove.mutate(page.link.id)}>
          Withdraw
        </Button>
      )}
      {remove.isError && <p role="alert" className="mt-1 text-red-500">{errorDetail(remove.error, "Could not withdraw")}</p>}
    </div>
  );
}

function Detail({ page }: { page: LinkPage }) {
  const arbiter = settingsPath("deployment/arbiter");
  const byProject = (id: string) => (id === page.from_project.id ? page.from_project : page.to_project).name;
  switch (page.state) {
    case "waiting_for_owner":
      return <Waiting page={page} />;
    case "nothing_to_agree":
      return <p className="text-[13px] text-muted" data-testid="link-detail">Nothing to agree yet. The agents start when the two projects share work.</p>;
    case "no_model":
    case "no_machine":
      return (
        <p className="text-[13px] text-muted" data-testid="link-detail">
          {page.now}. <Link className="underline" to={arbiter}>Set up a machine</Link>
        </p>
      );
    case "out_of_quota":
    case "signed_out":
      return (
        <p className="text-[13px] text-muted" data-testid="link-detail">
          {page.now}
          {page.not_running?.resume_at ? ` (tries again ${page.not_running.resume_at})` : ""}
        </p>
      );
    case "in_force":
      return (
        <p className="text-[13px] text-muted" data-testid="link-detail">
          {page.contract ? `Version ${page.contract.version} is in force.` : "In force."}
          {page.signatures.length > 0 &&
            ` Signed by ${page.signatures.map((s) => `${s.by} (${byProject(s.project_id)})`).join(" and ")}.`}
        </p>
      );
    case "ready_to_sign":
      return <p className="text-[13px] text-muted" data-testid="link-detail">The agents agree on all {page.clauses.length} clauses. Signing comes next.</p>;
    default:
      return null;
  }
}

/**
 * `links/:linkId` (GRPH-3678): the link's steps, both agents at work and the clauses with the
 * turns behind them. Read only; answering, signing and changing the list come on the next ticket.
 */
export function LinkView() {
  const { linkId = "" } = useParams();
  const { active } = useProjectCtx();
  const q = useLinkPage(linkId);
  const back = `${settingsPath("project")}#project-links`;

  return (
    <div data-testid="link-page" className="mx-auto w-full max-w-[760px] space-y-5 px-4 py-6">
      <Link to={back} className="text-[13px] text-muted hover:text-fg">← Linked projects</Link>
      {q.isPending && <p className="text-[13px] text-faint">Loading the link.</p>}
      {q.isError && <p role="alert" className="text-[13px] text-red-500">{errorDetail(q.error, "Could not load the link")}</p>}
      {q.data && (
        <>
          <header className="space-y-1">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[18px] font-semibold text-fg">
              <ProjectTile project={tile(q.data.from_project)} />
              <span className="min-w-0 break-words">{q.data.from_project.name}</span>
              <span className="text-[13px] font-normal text-muted" data-testid="link-linked">Linked</span>
              <ProjectTile project={tile(q.data.to_project)} />
              <span className="min-w-0 break-words">{q.data.to_project.name}</span>
            </div>
            <p className="text-[13px] text-muted" data-testid="link-now">{q.data.now}</p>
          </header>
          <Steps page={q.data} />
          <LinkAgents page={q.data} />
          <Detail page={q.data} />
          <LinkClauses page={q.data} />
          <p className="text-[12px] text-faint" data-testid="link-close-note">
            You can close this page. You&apos;ll get a question in <Link className="underline" to={projectPath(active?.tag ?? "", "triage")}>Triage</Link> if the agents can&apos;t agree.
          </p>
        </>
      )}
    </div>
  );
}
