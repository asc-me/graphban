import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";

import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { useReducedMotion } from "@/components/kit/shapes";
import { Button } from "@/components/ui/button";
import { TriageBot } from "@/features/triage/motion";
import { api } from "@/lib/api";
import { copyText } from "@/lib/clipboard";
import { errorDetail } from "@/lib/errors";
import {
  keys, useArbiterKeys, useArbiterSetting, useArbiterStatus, useChangeArbiterSetting, useMakeArbiterKey,
  useProjects, useRevokeArbiterKey, useSetArbiterMode,
} from "@/lib/queries";
import { rememberProjectTag } from "@/lib/routes";
import type { ArbiterMachine, ArbiterMode, ArbiterProjectRow, ArbiterSetting, ArbiterStatus } from "@/lib/types";

const timeOf = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";

const WHY: Record<string, string> = { out_of_quota: "Claude is out of quota", signed_out: "Claude is signed out" };

const TONE: Record<string, string> = {
  neutral: "border-line bg-surface-2",
  good: "border-st-done/40 bg-st-done/[0.06]",
  warning: "border-st-review/40 bg-st-review/[0.06]",
};
const TITLE_TONE: Record<string, string> = { neutral: "text-fg", good: "text-st-done", warning: "text-st-review" };

/** One card per section: its rows are divided by lines, not drawn as separate boxes. */
const CARD = "divide-y divide-line rounded-(--radius-card) border border-line bg-surface";
const ROW = "px-4 py-3";
/** A card row with the words on the left and the control on the right; folds on a phone. */
const SPLIT = "flex flex-wrap items-center justify-between gap-x-4 gap-y-2";
/** Three columns that line up from row to row; one under another on a phone. */
const COLUMNS = "grid grid-cols-1 items-start gap-x-4 gap-y-2 md:grid-cols-[11rem_minmax(0,1fr)_auto]";
const HEADING = "text-[15px] font-semibold";
const NAME = "text-[13px] font-semibold break-words";

/** One bordered group of buttons with lines between them; the chosen one is lighter and semibold. */
const JOINED = "inline-flex max-w-full divide-x divide-control rounded-(--radius-control) border border-control";
const joined = (chosen: boolean) =>
  "h-7 min-w-8 px-2.5 text-[12px] first:rounded-l-[7px] last:rounded-r-[7px] disabled:opacity-60 " +
  "focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-focus " +
  (chosen ? "bg-surface-4 font-semibold text-fg" : "bg-surface-2 text-fg-2 hover:text-fg");

type Box = { tone: "neutral" | "good" | "warning"; title: string; text: string; running: boolean };

/** The Running sentence for a server admin: what is being looked at now, and what waits. */
function runningText(looking: number, waiting: number): string {
  const questions = (n: number) => `${n} question${n === 1 ? "" : "s"}`;
  if (!looking) {
    return waiting ? `${questions(waiting)} waiting for a recommendation.` : "No question is waiting for a recommendation.";
  }
  return `Looking into ${questions(looking)} now, with ${waiting ? `${waiting} more` : "none"} waiting.`;
}

/** The state box's words for one state, for a server admin or for anyone else. */
export function stateBox(opts: {
  serverOn: boolean; status: ArbiterStatus; admin: boolean; model: string;
  machines: ArbiterMachine[] | null;
}): Box {
  const { serverOn, status, admin, machines } = opts;
  const still = "Questions still reach you as usual, without a recommendation.";
  if (status.state === "not_set_up") {
    if (!serverOn) {
      return { tone: "neutral", title: "Off", running: false,
        text: "Projects set to On still use it if a machine is running. The rest get no recommendations." };
    }
    return { tone: "warning", title: "Not set up on a machine yet", running: false,
      text: `${still} ${admin ? "Set one up below." : "A server admin can set one up."}` };
  }
  if (!serverOn && status.state === "running") {
    return { tone: "neutral", title: "Off", running: false,
      text: "Projects set to On still use it if a machine is running. The rest get no recommendations." };
  }
  if (status.state === "running") {
    return { tone: "good", title: "Running", running: true,
      text: admin
        ? runningText(status.server?.looking_into ?? 0, status.server?.waiting ?? 0)
        : "Questions in your projects get a recommendation." };
  }
  if (status.state === "paused") {
    const m = machines?.find((x) => x.state === "paused");
    const why = WHY[m?.paused_reason ?? ""] ?? (m?.paused_reason || "paused");
    const when = timeOf(m?.resume_at ?? status.server?.resume_at);
    return { tone: "warning", title: `Paused: ${why}`, running: false,
      text: `${when ? `Tries again at ${when}. ` : ""}${still}` };
  }
  const last = machines?.length ? machines.map((x) => x.last_checked_at).sort().slice(-1)[0] : null;
  const names = machines?.map((x) => x.machine).join(", ");
  return { tone: "warning", running: false,
    title: last ? `Hasn't checked in since ${timeOf(last)}` : "Hasn't checked in lately",
    text: admin
      ? `Check that ${names || "the machine"} is on and online. If it is, run the setup command there again. ${still}`
      : `${still} A server admin can look into it.` };
}

/** The moving line: still under reduced motion (kit.css stops the animation). */
function MovingLine({ label }: { label: string }) {
  return (
    <div className="mt-2 w-full" data-testid="moving-line">
      <div className="triage-shimmer h-1 w-full rounded bg-purple/40" aria-hidden />
      <span className="sr-only">{label}</span>
    </div>
  );
}

function StateBox({ box }: { box: Box }) {
  const reduced = useReducedMotion();
  return (
    <div data-testid="arbiter-state" data-tone={box.tone} data-running={box.running}
      className={`flex items-start gap-3 rounded-(--radius-card) border px-4 py-3.5 ${TONE[box.tone]}`}>
      <span className={box.running ? "" : "opacity-50"} data-testid="arbiter-bot" data-still={!box.running || reduced}>
        {box.running && !reduced ? (
          <TriageBot hop bob><ThemedAgentFace size={22} vendor="anthropic" model="opus" eyes /></TriageBot>
        ) : (
          <ThemedAgentFace size={22} vendor="anthropic" model="opus" eyes />
        )}
      </span>
      <div className="min-w-0" aria-live="polite">
        <div className={`text-lead font-semibold ${TITLE_TONE[box.tone]}`} data-testid="arbiter-state-title">{box.title}</div>
        <p className="mt-0.5 text-body text-fg-2" data-testid="arbiter-state-text">{box.text}</p>
      </div>
    </div>
  );
}

function ServerSetting({ projectsFollowing }: { projectsFollowing: number }) {
  const setting = useArbiterSetting();
  const change = useChangeArbiterSetting();
  const [asking, setAsking] = useState(false);
  const s = setting.data;
  if (!s) return null;
  const modelName = s.choices.find((c) => c.model === s.model)?.name ?? s.choices[0]?.name ?? "the chosen model";
  const range = Array.from({ length: Math.min(Math.max(s.max_running, 4), 8) }, (_, i) => i + 1);
  return (
    <section className={CARD} data-testid="arbiter-server-setting">
      <div className={ROW}>
        <div className={SPLIT}>
          <div className="min-w-0 flex-1 basis-60">
            <h2 id="arbiter-switch-label" className={HEADING}>Use the arbiter on this server</h2>
            <p className="text-small text-muted">Covers every project set to follow the server, including new ones.</p>
          </div>
          <button type="button" role="switch" aria-checked={s.on} disabled={change.isPending}
            aria-labelledby="arbiter-switch-label"
            onClick={() => (s.on ? change.mutate({ on: false }) : setAsking(true))}
            className={`relative h-5 w-9 shrink-0 rounded-full border border-control disabled:opacity-50 ${s.on ? "bg-accent" : "bg-line"}`}>
            <span aria-hidden className={`absolute top-0.5 h-3.5 w-3.5 rounded-full bg-surface transition-all ${s.on ? "left-[18px]" : "left-0.5"}`} />
          </button>
        </div>
        {asking && (
          <div role="group" aria-label="Turn it on" data-testid="arbiter-confirm-on"
            className="mt-2 rounded-(--radius-control) border border-st-review/40 bg-st-review/[0.06] px-3 py-2 text-body">
            <p>
              Turn it on for {projectsFollowing} project{projectsFollowing === 1 ? "" : "s"} that follow
              {projectsFollowing === 1 ? "s" : ""} the server? Their questions, and the tickets and specs behind them,
              will be sent to {modelName}.
            </p>
            <div className="mt-2 flex gap-2">
              <Button type="button" size="sm"
                onClick={() => change.mutate({ on: true }, { onSettled: () => setAsking(false) })}>Turn on</Button>
              <Button type="button" size="sm" variant="outline" onClick={() => setAsking(false)}>Cancel</Button>
            </div>
          </div>
        )}
      </div>
      <div className={`${ROW} ${SPLIT}`}>
        <div className="min-w-0 flex-1 basis-60">
          <div className="text-body font-semibold">Model</div>
          <p className="text-small text-muted">
            Only frontier and S tier models can be used. If it runs out, the arbiter pauses and no other model steps in.
          </p>
        </div>
        <select aria-label="Model" value={s.model} disabled={change.isPending}
          onChange={(e) => change.mutate({ model: e.target.value })}
          className="h-8 max-w-full rounded-(--radius-control) border border-control bg-surface-2 px-2 text-[12px]">
          {!s.model && <option value="">Choose a model</option>}
          {s.choices.map((c) => (
            <option key={c.model} value={c.model}>{`${c.name} · ${c.tier === "s" ? "S tier" : c.tier}`}</option>
          ))}
        </select>
      </div>
      <div className={`${ROW} ${SPLIT}`}>
        <div className="min-w-0 flex-1 basis-60">
          <div className="text-body font-semibold" id="arbiter-concurrency">Questions at the same time</div>
          <p className="text-small text-muted">Across all machines. Questions holding up a build go first.</p>
        </div>
        <div role="group" aria-labelledby="arbiter-concurrency" className={JOINED}>
          {range.map((n) => (
            <button key={n} type="button" aria-pressed={s.max_running === n} disabled={change.isPending}
              onClick={() => change.mutate({ max_running: n })} className={joined(s.max_running === n)}>
              {n}
            </button>
          ))}
        </div>
      </div>
      {change.isError && <p role="alert" className={`${ROW} text-small text-red-500`}>{errorDetail(change.error, "Could not save")}</p>}
    </section>
  );
}

const DOT: Record<string, string> = { running: "bg-st-done", not_checking_in: "bg-st-review", paused: "bg-st-review" };

function machineWords(m: ArbiterMachine): string {
  if (m.state === "running") return "Running";
  if (m.state === "paused") return `Paused: ${m.paused_reason === "out_of_quota" ? "out of quota" : (m.paused_reason ?? "paused")}`;
  return "Hasn't checked in";
}

function MachineRow({ m, keyId, modelName }: { m: ArbiterMachine; keyId: string | undefined; modelName: string }) {
  const revoke = useRevokeArbiterKey();
  const [confirming, setConfirming] = useState(false);
  return (
    <li data-testid="arbiter-machine" className={`${ROW} ${COLUMNS}`}>
      <div className="min-w-0">
        <div className={NAME}>{m.machine}</div>
        <div className="text-small text-muted">{modelName}</div>
      </div>
      <div className="min-w-0">
        <div className="flex items-center gap-1.5 text-small">
          <span aria-hidden className={`inline-block size-2 shrink-0 rounded-full ${DOT[m.state]}`} />
          {machineWords(m)}
        </div>
        <div className="text-small text-muted">
          {m.state === "paused" && m.resume_at ? `Tries again at ${timeOf(m.resume_at)}` : `Last check-in ${timeOf(m.last_checked_at)}`}
        </div>
      </div>
      <Button type="button" size="sm" variant="outline" disabled={!keyId || revoke.isPending}
        onClick={() => (confirming ? revoke.mutate(keyId!, { onSettled: () => setConfirming(false) }) : setConfirming(true))}
        className="justify-self-start disabled:opacity-60 md:justify-self-end">
        {confirming ? "Confirm: stop this machine" : "Revoke key"}
      </Button>
      {revoke.isError && <span role="alert" className="col-span-full text-small text-red-500">{errorDetail(revoke.error, "Could not revoke")}</span>}
    </li>
  );
}

/** One setup step: its number in a circle, then the heading, explanation and content. */
function Step({ n, title, text, dim, testId, children }: {
  n: number; title: string; text: string; dim?: boolean; testId?: string; children: ReactNode;
}) {
  return (
    <li className={`${ROW} flex items-start gap-3 ${dim ? "opacity-50" : ""}`} data-testid={testId}>
      <span aria-hidden className="flex size-[22px] shrink-0 items-center justify-center rounded-full border border-control text-small font-semibold">{n}</span>
      <div className="min-w-0 flex-1">
        <div className="text-body font-semibold">{title}</div>
        <p className="text-small text-muted">{text}</p>
        {children}
      </div>
    </li>
  );
}

const DARK_BOX = "mt-2 flex items-center gap-2 rounded-(--radius-control) border border-line bg-bg px-3 py-2";

function Setup({ open, onDone, hasMachine, machineCount }: {
  open: boolean; onDone: () => void; hasMachine: boolean; machineCount: number;
}) {
  const make = useMakeArbiterKey();
  const [copied, setCopied] = useState("");
  const showing = !hasMachine || open;
  const key = make.data?.plaintext;
  // Waits for a machine to check in after the key is made; the steps close once one does.
  const [baseline] = useState(machineCount);
  useEffect(() => {
    if (key && machineCount > baseline) { onDone(); make.reset(); }
  }, [key, machineCount, baseline, make, onDone]);
  const command = `gbfleet arbiter setup --server ${window.location.origin}`;
  const copy = async (what: string, text: string) => { if (await copyText(text)) setCopied(what); };
  if (!showing) return null;
  return (
    <div className="divide-y divide-line" data-testid="arbiter-setup">
      <ol className="divide-y divide-line">
        <Step n={1} title="Make a key for the machine"
          text="It can only find questions and start the arbiter. It can't read your projects or answer anything.">
          {!key ? (
            <Button type="button" size="sm" disabled={make.isPending} onClick={() => make.mutate()} className="mt-2">Make a key</Button>
          ) : (
            <>
              <div className={DARK_BOX}>
                <code data-testid="arbiter-new-key" className="min-w-0 flex-1 break-all font-mono text-[12px]">{key}</code>
                <Button type="button" size="sm" variant="outline" onClick={() => void copy("key", key)}>Copy</Button>
              </div>
              {copied === "key" && <span className="text-small text-muted">Copied</span>}
              <p className="mt-1 text-small text-st-review">Copy it now. It won&apos;t be shown again.</p>
            </>
          )}
          {make.isError && <p role="alert" className="text-small text-red-500">{errorDetail(make.error, "Could not make a key")}</p>}
        </Step>
        <Step n={2} title="Run this on the machine" dim={!key} testId="arbiter-step-2"
          text="It asks for the key, checks that Claude Code is signed in, and starts the arbiter.">
          <div className={DARK_BOX}>
            <code data-testid="arbiter-command" className="min-w-0 flex-1 break-all font-mono text-[12px]">{command}</code>
            <Button type="button" size="sm" variant="outline" disabled={!key} onClick={() => void copy("cmd", command)}
              className="disabled:opacity-60">Copy</Button>
          </div>
        </Step>
      </ol>
      {key && (
        <div data-testid="arbiter-waiting" className={`${ROW} text-small text-purple`}>
          Waiting for the machine to check in
          <MovingLine label="Waiting for the machine to check in" />
        </div>
      )}
    </div>
  );
}

function Machines({ status, choices }: { status: ArbiterStatus; choices: ArbiterSetting["choices"] }) {
  const machines = status.machines ?? [];
  const keysQ = useArbiterKeys(true, 10_000);
  const keyFor = (machine: string) =>
    keysQ.data?.find((k) => !k.revoked && k.watchers.some((w) => w.machine === machine))?.id;
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  return (
    <section className={CARD} data-testid="arbiter-machines">
      <div className={`${ROW} ${SPLIT}`}>
        <div className="min-w-0 flex-1 basis-60">
          <h2 className={HEADING}>Machines</h2>
          <p className="text-small text-muted">The arbiter runs on a machine you choose. A second one keeps it going if the first stops.</p>
        </div>
        {machines.length > 0 && !open && (
          <Button type="button" size="sm" variant="outline" onClick={() => setOpen(true)}>Set up another machine</Button>
        )}
      </div>
      {machines.length > 0 && (
        <ul className="divide-y divide-line">
          {machines.map((m) => (
            <MachineRow key={m.machine} m={m} keyId={keyFor(m.machine)}
              modelName={choices.find((c) => c.model === m.model)?.name ?? m.model} />
          ))}
        </ul>
      )}
      <Setup open={open} onDone={close} hasMachine={machines.length > 0} machineCount={machines.length} />
    </section>
  );
}

const SETTING_WORDS: Record<ArbiterMode, string> = { follow: "from the server", on: "for this project", off: "for this project" };

function ProjectRow({ p, admin, serverOn }: { p: ArbiterProjectRow; admin: boolean; serverOn: boolean }) {
  const mode = p.setting === "on" || p.setting === "off" ? p.setting : "follow";
  const set = useSetArbiterMode(p.id);
  // A person who is not a server admin: ask the project whether they may change it.
  const own = useQuery({ queryKey: keys.arbiter(p.id), queryFn: () => api.arbiter(p.id), enabled: !admin });
  const canChange = admin || !!own.data?.can_change;
  const applied = mode === "follow" ? serverOn : mode === "on";
  const a = p.agreement;
  const answered = a.accepted + a.answered_differently;
  // The preamble page shows the selected project, so following the link selects this row's
  // first. No tag, no link: it would open another project's preamble.
  const tag = useProjects().data?.find((x) => x.id === p.id)?.tag;
  const select = () => { if (tag) rememberProjectTag(tag); };
  return (
    <li data-testid="arbiter-project" className={`${ROW} ${COLUMNS}`}>
      <div className="min-w-0">
        <div className={NAME}>{p.name}</div>
        <div className="text-small text-fg-2">{`${applied ? "On" : "Off"}, ${SETTING_WORDS[mode]}`}</div>
        {set.isError && <p role="alert" className="text-small text-red-500">{errorDetail(set.error, "Could not save")}</p>}
        {p.on && !p.has_preamble && (
          <p className="mt-1 text-small text-st-review" data-testid="arbiter-no-preamble">
            No purpose written down, so its recommendations have less to go on.
            {tag && (
              <>
                {" "}
                <Link className="underline" to="/prds/preamble" onClick={select} onAuxClick={select}>Add one</Link>
              </>
            )}
          </p>
        )}
        {admin && p.own_watcher && (
          <p className="mt-1 text-small text-muted" data-testid="arbiter-own-watcher">
            Its own arbiter watcher is no longer needed. You can remove it.
          </p>
        )}
      </div>
      <div className="min-w-0">
        <div className="text-small text-fg-2">
          {!p.on ? "Not looked at" : p.waiting ? `${p.waiting} waiting` : "None waiting"}
        </div>
        <div className="text-small text-muted">
          {answered ? `${a.accepted} of ${answered} agreed` : "None answered yet"}
        </div>
      </div>
      <div className="justify-self-start md:justify-self-end">
        {canChange ? (
          <div role="group" aria-label={`Arbiter for ${p.name}`} className={JOINED}>
            {(["follow", "on", "off"] as const).map((m) => (
              <button key={m} type="button" aria-pressed={mode === m} disabled={set.isPending}
                onClick={() => set.mutate(m)} className={joined(mode === m)}>
                {m === "follow" ? "Follow server" : m === "on" ? "On" : "Off"}
              </button>
            ))}
          </div>
        ) : (
          <span className="text-small text-muted">{`${mode === "follow" ? "Follow server" : mode === "on" ? "On" : "Off"}, set by its owner`}</span>
        )}
      </div>
    </li>
  );
}

function Agreement({ status }: { status: ArbiterStatus }) {
  const a = status.server?.agreement;
  const f = status.last_failure;
  if (!a) return null;
  const answered = a.accepted + a.answered_differently;
  return (
    <section className={CARD} data-testid="arbiter-agreement">
      <div className={ROW}>
        <h2 className={HEADING}>How often people agree</h2>
        <p className="mt-1 text-lead">
          People took the arbiter&apos;s answer on <strong>{a.accepted} of {answered}</strong> questions.
        </p>
        <div className="mt-2 h-1.5 w-full overflow-hidden rounded bg-surface-3" aria-hidden>
          <div className="h-full bg-purple" style={{ width: `${answered ? Math.round((a.accepted / answered) * 100) : 0}%` }} />
        </div>
        <p className="mt-2 text-small text-muted">It also left {a.passed_on} question{a.passed_on === 1 ? "" : "s"} to you because nothing on record settled them.</p>
      </div>
      {f && (
        <div data-testid="arbiter-last-failure" className={`${ROW} text-body`}>
          <div className="font-semibold text-st-review">Last failure</div>
          <p>{f.what}</p>
          <p className="text-small text-muted">{f.do}</p>
        </div>
      )}
    </section>
  );
}

export function ArbiterPanel() {
  const setting = useArbiterSetting();
  const statusQ = useArbiterStatus();
  const status = statusQ.data;
  const admin = !!setting.data?.can_change;
  if (statusQ.isError || setting.isError) {
    return <p role="alert" className="text-body text-red-500">{errorDetail(statusQ.error ?? setting.error, "Could not read the arbiter")}</p>;
  }
  if (!status || !setting.data) return <p className="text-body text-muted">Reading the arbiter…</p>;
  const box = stateBox({ serverOn: setting.data.on, status, admin, model: setting.data.model, machines: status.machines });
  const following = status.projects.filter((p) => p.setting !== "on" && p.setting !== "off").length;
  return (
    <div className="flex max-w-[900px] flex-col gap-4" data-testid="arbiter-panel">
      <div>
        <h1 className="text-[18px] font-semibold tracking-tight">Arbiter</h1>
        <p className="mt-1 text-body text-muted">
          When an agent&apos;s question reaches a person, the arbiter recommends an answer. It never answers for you: a person always decides.
        </p>
      </div>
      <StateBox box={box} />
      {admin && <ServerSetting projectsFollowing={following} />}
      {admin && <Machines status={status} choices={setting.data.choices} />}
      <section className={CARD} data-testid="arbiter-projects">
        <div className={ROW}>
          <h2 className={HEADING}>{admin ? "Projects" : "Your projects"}</h2>
          <p className="text-small text-muted">
            {admin ? "Each project follows the server unless you say otherwise." : "You can change the projects you own."}
          </p>
        </div>
        <ul className="divide-y divide-line">
          {status.projects.map((p) => <ProjectRow key={p.id} p={p} admin={admin} serverOn={setting.data!.on} />)}
        </ul>
      </section>
      {admin && (status.machines?.length ?? 0) > 0 && <Agreement status={status} />}
    </div>
  );
}
