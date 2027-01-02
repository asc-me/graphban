import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { ProjectTile } from "@/components/ProjectTile";
import { Button } from "@/components/ui/button";
import { LinkAgents } from "@/features/links/LinkAgents";
import { LINK_ACTIONS, LinkActionsList, linkActionName, type LinkLists } from "@/features/links/LinkActionsList";
import { LinkClauses } from "@/features/links/LinkClauses";
import { LinkQuestion, positionsFromClause, type MissingAction, type QuestionCard } from "@/features/links/LinkQuestion";
import { LinkSigning } from "@/features/links/LinkSigning";
import { useProjectCtx } from "@/features/ProjectContext";
import type { LinkActionState, LinkAnswerResult, LinkPage, LinkPageClause, LinkPageEnd } from "@/lib/api";
import { errorDetail } from "@/lib/errors";
import {
  useAnswerLinkClause, useLinkNegotiation, useLinkPage, useMyMemberships, usePutLinkActions,
  useProjectLinks, useRemoveProjectLink, useSendBackLinkContract, useSignLinkContract,
} from "@/lib/queries";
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

/** The eight things agents may do, closed to "14 of 16 on"; opens to the table (GRPH-3679). */
function ActionsSection({ page, canSee }: { page: LinkPage; canSee: boolean }) {
  const { active } = useProjectCtx();
  const links = useProjectLinks(active?.id ?? "");
  const put = usePutLinkActions(page.link.id);
  const state = links.data?.results?.find((r) => r.id === page.link.id)?.actions;
  const list = (rows?: { action: string; on: boolean }[]) => (rows ?? []).filter((r) => r.on).map((r) => r.action);
  const [draft, setDraft] = useState<LinkLists | null>(null);
  const saved: LinkLists = {
    forward: page.link.forward_actions ?? list(state?.forward),
    back: page.link.back_actions ?? list(state?.back),
  };
  const value = draft ?? saved;
  const total = 16;
  const on = value.forward.length + value.back.length;
  const fwd = `${page.from_project.tag} in ${page.to_project.tag}`;
  const bk = `${page.to_project.tag} in ${page.from_project.tag}`;
  const lock = (dir: "forward" | "back") => {
    const out: Record<string, string> = {};
    for (const r of state?.[dir] ?? []) {
      if (!(r.on ? r.can_turn_off : r.can_turn_on)) {
        const owner = (dir === "forward" ? page.to_project : page.from_project).tag;
        out[r.action] = `Only an owner of ${r.on ? "either project" : owner} can change this`;
      }
    }
    return out;
  };
  const change = (next: LinkLists) => {
    setDraft(next);
    for (const dir of ["forward", "back"] as const) {
      if (next[dir].join() !== value[dir].join()) {
        put.mutate({ direction: dir, actions: next[dir] }, { onSettled: () => setDraft(null) });
      }
    }
  };
  return (
    <details data-testid="link-actions-section" className="rounded-[11px] border border-line-2 bg-surface-2 p-3">
      <summary className="cursor-pointer text-body font-medium text-fg">
        What agents can do <span className="text-muted" data-testid="link-actions-summary">{on} of {total} on</span>
      </summary>
      <div className="mt-3 space-y-2">
        <LinkActionsList
          value={value} onChange={change} forwardLabel={fwd} backLabel={bk} disabled={!canSee || put.isPending}
          locked={{ forward: lock("forward"), back: lock("back") }}
        />
        <p className="text-[12px] text-faint">Changes apply to the next thing an agent tries. Work already opened stays.</p>
        {put.isError && <p role="alert" className="text-[13px] text-red-500">{errorDetail(put.error, "Could not save")}</p>}
      </div>
    </details>
  );
}

function missingAction(
  page: LinkPage, clause: LinkPageClause, state: LinkActionState | undefined,
  ownsAny: boolean, pending: boolean, turnOn: (direction: "forward" | "back", action: string) => void,
): MissingAction | null {
  const action = clause.needed_action;
  if (!action) return null;
  const name = linkActionName(action);
  const dirs = (["forward", "back"] as const).filter((d) => {
    const row = state?.[d]?.find((r) => r.action === action);
    if (row) return !row.on;
    const list = d === "forward" ? page.link.forward_actions : page.link.back_actions;
    return !(list ?? []).includes(action);
  });
  if (!dirs.length) return null;
  if (!state) return { name, whoCan: ownsAny ? null : "an owner", pending: true };
  const can = dirs.find((d) => state[d]?.find((r) => r.action === action)?.can_turn_on);
  if (ownsAny && can) {
    return {
      name, whoCan: null, pending,
      onTurnOn: () => turnOn(can, action),
    };
  }
  const owner = (can === "back" || dirs[0] === "back" ? page.from_project : page.to_project).tag;
  return { name, whoCan: `an owner of ${owner}` };
}

function chosenBy(
  clause: LinkPageClause, side: "from" | "to", text: string, picks: LinkAnswerResult["picks"] | undefined,
): string | undefined {
  const named = picks?.find((p) => p.chosen_side === side)?.user;
  if (named) return named;
  if (clause.turns.some((t) => t.verb === "pick" && t.text === text)) return "an owner";
  return undefined;
}

/** The question and the signing box: what a person acts on, above the clauses. */
function Actions({ page }: { page: LinkPage }) {
  const id = page.link.id;
  const { active } = useProjectCtx();
  const mem = useMyMemberships();
  const links = useProjectLinks(active?.id ?? "");
  const mine = (mem.data ?? []).filter((m) => m.role === "owner").map((m) => m.project_id);
  const owned = { from: mine.includes(page.from_project.id), to: mine.includes(page.to_project.id) };
  const ownsAny = owned.from || owned.to;
  const signingState = page.state === "ready_to_sign";
  const read = useLinkNegotiation(id, signingState);
  const answer = useAnswerLinkClause(id);
  const sign = useSignLinkContract(id);
  const back = useSendBackLinkContract(id);
  const put = usePutLinkActions(id);
  const clause = page.state === "needs_person" ? page.clauses.find((c) => c.state === "needs_person") : undefined;
  const actionState = links.data?.results?.find((r) => r.id === page.link.id)?.actions;
  let cards: QuestionCard[] = [];
  if (clause) {
    cards = positionsFromClause(page, clause).map((c) => {
      const who = chosenBy(clause, c.side, c.text, answer.data?.picks);
      return who ? { ...c, chosenBy: who } : c;
    });
  }
  const needed = clause?.needed_action;
  const turnOnBody = needed && actionState
    ? (["forward", "back"] as const).find((d) => {
        const row = actionState[d]?.find((r) => r.action === needed);
        return row && !row.on && row.can_turn_on;
      })
    : undefined;
  const withTurnOn = (body: { clause_id: number; option?: string; text?: string }) =>
    turnOnBody && needed ? { ...body, turn_on: { direction: turnOnBody, action: needed } } : body;
  const err = (e: unknown, fallback: string) => (e ? errorDetail(e, fallback) : null);
  const refused = sign.isError ? errorDetail(sign.error, "The text changed, so nothing was signed.") : null;
  return (
    <>
      {clause && (
        <LinkQuestion
          heading={`Which text stands for clause ${clause.position}?`}
          rounds={page.negotiation?.rounds}
          cards={cards} owned={owned} canAnswer={ownsAny} pending={answer.isPending || put.isPending}
          error={err(answer.error, "Could not send the answer") ?? err(put.error, "Could not turn the action on")}
          missing={missingAction(page, clause, actionState, ownsAny, put.isPending, (direction, action) => {
            const current = (direction === "forward" ? page.link.forward_actions : page.link.back_actions) ?? [];
            const next = current.includes(action) ? current : [...current, action];
            const needs = LINK_ACTIONS.find((a) => a.key === action)?.needs;
            put.mutate({ direction, actions: needs && !next.includes(needs) ? [...next, needs] : next });
          })}
          onChoose={(side) => answer.mutate(withTurnOn({ clause_id: clause.id, option: side }))}
          onText={(text) => answer.mutate(withTurnOn({ clause_id: clause.id, text }))}
        />
      )}
      <LinkSigning
        page={page} read={read.data} ownsAny={ownsAny} ownsBoth={owned.from && owned.to}
        mineProjectIds={mine}
        pending={sign.isPending || back.isPending}
        error={refused ?? err(back.error, "Could not send it back")}
        onSign={(hash) => sign.mutate(hash)}
        onSendBack={(note) => back.mutate(note)}
      />
      {!ownsAny && mem.data && (
        <p data-testid="link-read-only" className="text-[13px] text-muted">An owner of one of the two projects decides.</p>
      )}
      <ActionsSection page={page} canSee={ownsAny} />
    </>
  );
}

/**
 * `links/:linkId` (GRPH-3678): the link's steps, both agents at work and the clauses with the
 * turns behind them. A person who owns one of the projects answers, signs and changes the list here (GRPH-3679).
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
          <Actions page={q.data} />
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
