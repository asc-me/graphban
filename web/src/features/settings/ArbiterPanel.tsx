import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { useReducedMotion } from "@/components/kit/shapes";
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
  good: "border-emerald-500/40 bg-emerald-500/[0.06]",
  warning: "border-amber-500/40 bg-amber-500/[0.06]",
};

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
    <div className="mt-2" data-testid="moving-line">
      <div className="triage-shimmer h-1 w-40 rounded bg-purple/40" aria-hidden />
      <span className="sr-only">{label}</span>
    </div>
  );
}

function StateBox({ box }: { box: Box }) {
  const reduced = useReducedMotion();
  return (
    <div data-testid="arbiter-state" data-tone={box.tone} data-running={box.running}
      className={`flex items-start gap-3 rounded-[10px] border px-4 py-3 ${TONE[box.tone]}`}>
      <span className={box.running ? "" : "opacity-50"} data-testid="arbiter-bot" data-still={!box.running || reduced}>
        {box.running && !reduced ? (
          <TriageBot hop bob><ThemedAgentFace size={28} vendor="anthropic" model="opus" eyes /></TriageBot>
        ) : (
          <ThemedAgentFace size={28} vendor="anthropic" model="opus" eyes />
        )}
      </span>
      <div className="min-w-0" aria-live="polite">
        <div className="text-lead font-semibold" data-testid="arbiter-state-title">{box.title}</div>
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
    <section className="mt-6" data-testid="arbiter-server-setting">
      <h2 className="text-[15px] font-semibold">Server setting</h2>
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <button type="button" role="switch" aria-checked={s.on} disabled={change.isPending}
          aria-labelledby="arbiter-switch-label"
          onClick={() => (s.on ? change.mutate({ on: false }) : setAsking(true))}
          className={`relative h-5 w-9 shrink-0 rounded-full border border-control disabled:opacity-50 ${s.on ? "bg-accent" : "bg-line"}`}>
          <span aria-hidden className={`absolute top-0.5 h-3.5 w-3.5 rounded-full bg-surface transition-all ${s.on ? "left-[18px]" : "left-0.5"}`} />
        </button>
        <span id="arbiter-switch-label" className="text-body font-medium text-fg-2">Use the arbiter on this server</span>
        <span className="text-small text-muted">Covers every project set to follow the server, including new ones.</span>
      </div>
      {asking && (
        <div role="group" aria-label="Turn it on" data-testid="arbiter-confirm-on"
          className="mt-2 rounded-md border border-amber-500/40 bg-amber-500/[0.06] px-3 py-2 text-body">
          <p>
            Turn it on for {projectsFollowing} project{projectsFollowing === 1 ? "" : "s"} that follow
            {projectsFollowing === 1 ? "s" : ""} the server? Their questions, and the tickets and specs behind them,
            will be sent to {modelName}.
          </p>
          <div className="mt-2 flex gap-2">
            <button type="button" className="h-7 rounded-[6px] border border-control bg-surface-3 px-3 text-[12px]"
              onClick={() => change.mutate({ on: true }, { onSettled: () => setAsking(false) })}>Turn on</button>
            <button type="button" className="h-7 rounded-[6px] border border-control px-3 text-[12px]"
              onClick={() => setAsking(false)}>Cancel</button>
          </div>
        </div>
      )}
      <label className="mt-3 block text-body font-medium text-fg-2">
        Model
        <select aria-label="Model" value={s.model} disabled={change.isPending}
          onChange={(e) => change.mutate({ model: e.target.value })}
          className="ml-2 h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px]">
          {!s.model && <option value="">Choose a model</option>}
          {s.choices.map((c) => (
            <option key={c.model} value={c.model}>{`${c.name} · ${c.tier === "s" ? "S tier" : c.tier}`}</option>
          ))}
        </select>
      </label>
      <p className="mt-1 text-small text-muted">
        Only frontier and S tier models can be used. If it runs out, the arbiter pauses and no other model steps in.
      </p>
      <div className="mt-3 text-body font-medium text-fg-2" id="arbiter-concurrency">Questions at the same time</div>
      <div role="group" aria-labelledby="arbiter-concurrency" className="mt-1 flex flex-wrap gap-1.5">
        {range.map((n) => (
          <button key={n} type="button" aria-pressed={s.max_running === n} disabled={change.isPending}
            onClick={() => change.mutate({ max_running: n })}
            className={`h-7 min-w-7 rounded-[6px] border px-2 text-[12px] ${s.max_running === n ? "border-fg bg-surface-3" : "border-control bg-surface-2"}`}>
            {n}
          </button>
        ))}
      </div>
      <p className="mt-1 text-small text-muted">Across all machines. Questions holding up a build go first.</p>
      {change.isError && <p role="alert" className="mt-1 text-small text-red-500">{errorDetail(change.error, "Could not save")}</p>}
    </section>
  );
}

const DOT: Record<string, string> = { running: "bg-emerald-500", not_checking_in: "bg-amber-500", paused: "bg-amber-500" };

function machineWords(m: ArbiterMachine): string {
  if (m.state === "running") return "Running";
  if (m.state === "paused") return `Paused: ${m.paused_reason === "out_of_quota" ? "out of quota" : (m.paused_reason ?? "paused")}`;
  return "Hasn't checked in";
}

function MachineRow({ m, keyId, modelName }: { m: ArbiterMachine; keyId: string | undefined; modelName: string }) {
  const revoke = useRevokeArbiterKey();
  const [confirming, setConfirming] = useState(false);
  return (
    <li data-testid="arbiter-machine" className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md border border-line px-3 py-2">
      <span className="font-medium">{m.machine}</span>
      <span className="text-small text-muted">{modelName}</span>
      <span className="flex items-center gap-1.5 text-small">
        <span aria-hidden className={`inline-block size-2 rounded-full ${DOT[m.state]}`} />
        {machineWords(m)}
      </span>
      <span className="text-small text-muted">
        {m.state === "paused" && m.resume_at ? `Tries again at ${timeOf(m.resume_at)}` : `Last check-in ${timeOf(m.last_checked_at)}`}
      </span>
      <button type="button" disabled={!keyId || revoke.isPending}
        onClick={() => (confirming ? revoke.mutate(keyId!, { onSettled: () => setConfirming(false) }) : setConfirming(true))}
        className="ml-auto h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px] text-fg-2 hover:text-fg disabled:opacity-60">
        {confirming ? "Confirm: stop this machine" : "Revoke key"}
      </button>
      {revoke.isError && <span role="alert" className="w-full text-small text-red-500">{errorDetail(revoke.error, "Could not revoke")}</span>}
    </li>
  );
}

function Setup({ hasMachine, machineCount }: { hasMachine: boolean; machineCount: number }) {
  const [open, setOpen] = useState(false);
  const make = useMakeArbiterKey();
  const [copied, setCopied] = useState("");
  const showing = !hasMachine || open;
  const key = make.data?.plaintext;
  // Waits for a machine to check in after the key is made; the steps close once one does.
  const [baseline] = useState(machineCount);
  useEffect(() => {
    if (key && machineCount > baseline) { setOpen(false); make.reset(); }
  }, [key, machineCount, baseline, make]);
  const command = `gbfleet arbiter setup --server ${window.location.origin}`;
  const copy = async (what: string, text: string) => { if (await copyText(text)) setCopied(what); };
  return (
    <div className="mt-3" data-testid="arbiter-setup">
      {hasMachine && !open && (
        <button type="button" onClick={() => setOpen(true)}
          className="h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px]">Set up another machine</button>
      )}
      {showing && (
        <ol className="mt-2 space-y-3">
          <li>
            <div className="font-medium">1. Make a key for the machine</div>
            <p className="text-small text-muted">It can only find questions and start the arbiter. It can&apos;t read your projects or answer anything.</p>
            {!key ? (
              <button type="button" disabled={make.isPending} onClick={() => make.mutate()}
                className="mt-1 h-7 rounded-[6px] border border-control bg-surface-2 px-2 text-[12px]">Make a key</button>
            ) : (
              <div className="mt-1">
                <code data-testid="arbiter-new-key" className="break-all rounded bg-surface-3 px-2 py-1 font-mono text-[12px]">{key}</code>{" "}
                <button type="button" onClick={() => void copy("key", key)}
                  className="h-7 rounded-[6px] border border-control px-2 text-[12px]">Copy</button>
                {copied === "key" && <span className="ml-2 text-small text-muted">Copied</span>}
                <p className="mt-1 text-small text-muted">Copy it now. It won&apos;t be shown again.</p>
              </div>
            )}
            {make.isError && <p role="alert" className="text-small text-red-500">{errorDetail(make.error, "Could not make a key")}</p>}
          </li>
          <li className={key ? "" : "opacity-50"} data-testid="arbiter-step-2">
            <div className="font-medium">2. Run this on the machine</div>
            <p className="text-small text-muted">It asks for the key, checks that Claude Code is signed in, and starts the arbiter.</p>
            <code data-testid="arbiter-command" className="mt-1 inline-block break-all rounded bg-surface-3 px-2 py-1 font-mono text-[12px]">{command}</code>{" "}
            <button type="button" disabled={!key} onClick={() => void copy("cmd", command)}
              className="h-7 rounded-[6px] border border-control px-2 text-[12px] disabled:opacity-60">Copy</button>
          </li>
        </ol>
      )}
      {showing && key && (
        <div data-testid="arbiter-waiting" className="mt-3 text-small text-muted">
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
  return (
    <section className="mt-6" data-testid="arbiter-machines">
      <h2 className="text-[15px] font-semibold">Machines</h2>
      <p className="text-small text-muted">The arbiter runs on a machine you choose. A second one keeps it going if the first stops.</p>
      {machines.length > 0 && (
        <ul className="mt-2 space-y-2">
          {machines.map((m) => (
            <MachineRow key={m.machine} m={m} keyId={keyFor(m.machine)}
              modelName={choices.find((c) => c.model === m.model)?.name ?? m.model} />
          ))}
        </ul>
      )}
      <Setup hasMachine={machines.length > 0} machineCount={machines.length} />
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
    <li data-testid="arbiter-project" className="rounded-md border border-line px-3 py-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-medium">{p.name}</span>
        <span className="text-small text-fg-2">{`${applied ? "On" : "Off"}, ${SETTING_WORDS[mode]}`}</span>
        <span className="text-small text-muted">
          {!p.on ? "Not looked at" : p.waiting ? `${p.waiting} waiting` : "None waiting"}
        </span>
        <span className="text-small text-muted">
          {answered ? `${a.accepted} of ${answered} agreed` : "None answered yet"}
        </span>
        <span className="ml-auto flex gap-1">
          {canChange ? (
            (["follow", "on", "off"] as const).map((m) => (
              <button key={m} type="button" aria-pressed={mode === m} disabled={set.isPending}
                onClick={() => set.mutate(m)}
                className={`h-7 rounded-[6px] border px-2 text-[12px] ${mode === m ? "border-fg bg-surface-3" : "border-control bg-surface-2"}`}>
                {m === "follow" ? "Follow server" : m === "on" ? "On" : "Off"}
              </button>
            ))
          ) : (
            <span className="text-small text-muted">{`${mode === "follow" ? "Follow server" : mode === "on" ? "On" : "Off"}, set by its owner`}</span>
          )}
        </span>
      </div>
      {set.isError && <p role="alert" className="text-small text-red-500">{errorDetail(set.error, "Could not save")}</p>}
      {p.on && !p.has_preamble && (
        <p className="mt-1 text-small text-amber-500" data-testid="arbiter-no-preamble">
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
    </li>
  );
}

function Agreement({ status }: { status: ArbiterStatus }) {
  const a = status.server?.agreement;
  const f = status.last_failure;
  if (!a) return null;
  const answered = a.accepted + a.answered_differently;
  return (
    <section className="mt-6" data-testid="arbiter-agreement">
      <h2 className="text-[15px] font-semibold">How often people agree</h2>
      <p className="mt-1 text-body">
        People took the arbiter&apos;s answer on <strong>{a.accepted} of {answered}</strong> questions.
      </p>
      <div className="mt-1 h-1.5 w-full max-w-sm overflow-hidden rounded bg-surface-3" aria-hidden>
        <div className="h-full bg-emerald-500" style={{ width: `${answered ? Math.round((a.accepted / answered) * 100) : 0}%` }} />
      </div>
      <p className="mt-1 text-small text-muted">It also left {a.passed_on} question{a.passed_on === 1 ? "" : "s"} to you because nothing on record settled them.</p>
      {f && (
        <div data-testid="arbiter-last-failure" className="mt-2 rounded-md border border-amber-500/40 px-3 py-2 text-body">
          <div className="font-medium">Last failure</div>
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
    <div className="max-w-[900px]" data-testid="arbiter-panel">
      <h1 className="text-[18px] font-semibold tracking-tight">Arbiter</h1>
      <p className="mt-1 text-body text-muted">
        When an agent&apos;s question reaches a person, the arbiter recommends an answer. It never answers for you: a person always decides.
      </p>
      <div className="mt-4"><StateBox box={box} /></div>
      {admin && <ServerSetting projectsFollowing={following} />}
      {admin && <Machines status={status} choices={setting.data.choices} />}
      <section className="mt-6" data-testid="arbiter-projects">
        <h2 className="text-[15px] font-semibold">{admin ? "Projects" : "Your projects"}</h2>
        <p className="text-small text-muted">
          {admin ? "Each project follows the server unless you say otherwise." : "You can change the projects you own."}
        </p>
        <ul className="mt-2 space-y-2">
          {status.projects.map((p) => <ProjectRow key={p.id} p={p} admin={admin} serverOn={setting.data!.on} />)}
        </ul>
      </section>
      {admin && (status.machines?.length ?? 0) > 0 && <Agreement status={status} />}
    </div>
  );
}
