/**
 * Local harnesses on AI settings (GRPH-P106 Settings UI).
 *
 * The server can answer its built-in AI through a harness already signed in on its own host
 * (Claude Code, the Grok CLI), reached through `gban harness serve`. This section lists what
 * `GET /api/machines/harnesses` says the server may offer, each with its state, and lets a
 * person use an available one for the active project.
 *
 * **Nothing here decides availability.** The server already does (same host, bridge answered);
 * this view renders its `state`, `detail` and `command` and offers "Use" only where it says
 * `available`. A harness the bridge did not confirm reads "bridge not running" WITH the command
 * that starts it — the whole point of the row is the next thing to type.
 *
 * **Silence is not "none installed".** An empty list says what it means — no machine on this
 * host reported a supported harness — and how to change that (`gban doctor`). A failed read is
 * an error, never an empty list.
 *
 * **"Use" is one click when the server holds the bridge token** (GRPH-2084): `gban doctor` on
 * the host reports it, and `POST /machines/harnesses/<name>/use` builds the credential from it.
 * Only a server without one (an older `gban`) still shows the "Bridge token" paste field.
 *
 * **"Use" points the active project's chat at a new `local_harness` credential.** Not the
 * deployment default: that gate refuses a credential nobody has validated, and a harness
 * credential has no model listing to validate against. The project pointer is what grill
 * grading resolves through, and the assistant never takes a harness (D7) whatever it points at.
 */
import { useMutation, useQueryClient } from "@tanstack/react-query";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { errorDetail } from "@/lib/errors";
import { keys, useCredentials, useHarnessOffer, useProjects } from "@/lib/queries";
import type { Credential, HarnessOffer, Project } from "@/lib/types";

const LOCAL_HARNESS = "local_harness";
/** Where `gban harness install` stores the bridge token (`gban.harness.state_path`). */
const TOKEN_PATH = "~/.graphban/harness.json";

const STATE: Record<HarnessOffer["state"], { label: string; className: string }> = {
  available: { label: "available", className: "text-accent" },
  not_signed_in: { label: "not signed in", className: "text-amber-300" },
  bridge_not_running: { label: "bridge not running", className: "text-amber-300" },
  error: { label: "error", className: "text-rose-300" },
};

/** The active project's chat already runs through this harness. */
export function inUse(h: HarnessOffer, credentials: Credential[], project: Project | undefined): boolean {
  if (!project?.credential_id) return false;
  const c = credentials.find((x) => x.id === project.credential_id);
  return !!c && c.kind === LOCAL_HARNESS && c.model === h.name;
}

function HarnessRow({
  h, projectId, active, onUsed,
}: { h: HarnessOffer; projectId: string; active: boolean; onUsed: () => void }) {
  const [open, setOpen] = React.useState(false);
  const [token, setToken] = React.useState("");
  const [error, setError] = React.useState("");
  const st = STATE[h.state] ?? STATE.error;

  const use = useMutation({
    mutationFn: async () => {
      // The server holds the bridge token from `gban`'s report (GRPH-2084): one call, no paste.
      if (h.token_held) {
        await api.useHarness(projectId, h.name);
        return;
      }
      const cred = await api.createCredential(projectId, {
        kind: LOCAL_HARNESS, label: h.label, base_url: "", api_key: token.trim(), model: h.name,
      });
      await api.setProjectCredential(projectId, { credential_id: cred.id });
    },
    onSuccess: () => { setOpen(false); setToken(""); setError(""); onUsed(); },
    onError: (e: Error) => setError(errorDetail(e, "could not use this harness")),
  });

  return (
    <li data-testid={`harness-${h.name}`} data-state={h.state}
        className="rounded border border-line bg-surface-2/40 px-4 py-3">
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="text-[13px] font-medium text-fg">{h.label}</span>
        {h.version && <span className="font-mono text-[10.5px] text-muted-2">{h.version}</span>}
        <span className={cn("font-mono text-[10.5px] uppercase tracking-wide", st.className)}>{st.label}</span>
        {h.machine && <span className="text-[10.5px] text-faint">on {h.machine}</span>}
        <span className="ml-auto">
          {active ? (
            <span className="font-mono text-[10.5px] uppercase tracking-wide text-accent">in use by {projectId}</span>
          ) : h.available && h.token_held ? (
            <Button disabled={use.isPending} onClick={() => use.mutate()}>Use {h.label}</Button>
          ) : h.available ? (
            <Button onClick={() => setOpen((v) => !v)} aria-expanded={open}>Use {h.label}</Button>
          ) : null}
        </span>
      </div>
      {!h.available && (h.detail || h.command) && (
        <p className="mt-1.5 text-[11.5px] text-muted">
          {h.detail}
          {h.command && (
            <>
              {h.detail ? " — " : ""}start it with <code className="font-mono text-fg-2">{h.command}</code>
            </>
          )}
        </p>
      )}
      {h.token_held && error && <p className="mt-1.5 text-small text-rose-300" role="alert">{error}</p>}
      {open && h.available && !h.token_held && !active && (
        <div className="mt-3 flex flex-col gap-2 border-t border-line pt-3">
          <label className="block">
            <span className="mb-1 block text-[10.5px] uppercase tracking-wide text-faint">Bridge token</span>
            <Input aria-label="Bridge token" type="password" value={token}
              onChange={(e) => setToken(e.target.value)} placeholder="gbh_…" />
          </label>
          <p className="text-[10.5px] text-faint">
            The <code className="font-mono">token</code> in <code className="font-mono">{TOKEN_PATH}</code> on this
            host, minted by <code className="font-mono">gban harness install</code>. Graphban never reads the
            harness&apos;s own sign-in.
          </p>
          {error && <p className="text-small text-rose-300" role="alert">{error}</p>}
          <div className="flex gap-2">
            <Button disabled={!token.trim() || use.isPending} onClick={() => use.mutate()}>
              Use for {projectId}
            </Button>
            <Button variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
          </div>
        </div>
      )}
    </li>
  );
}

export function LocalHarnessesPanel() {
  const { activeId: projectId } = useProjectCtx();
  const qc = useQueryClient();
  const q = useHarnessOffer();
  const { data: creds } = useCredentials(projectId);
  const { data: projects } = useProjects();
  const project = ((projects ?? []) as Project[]).find((p) => p.id === projectId);
  const credentials = creds?.credentials ?? [];
  const rows = q.data ?? [];

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["credentials", projectId] });
    qc.invalidateQueries({ queryKey: keys.projects });
  };

  return (
    <section className="flex flex-col gap-3" data-testid="local-harnesses">
      <header>
        <h2 className="text-[13px] font-medium text-fg">Local harnesses</h2>
        <p className="text-small text-faint">
          A harness signed in on this server&apos;s own host can answer grading, classification and digests —
          no API key, no Ollama. The assistant never uses one.
        </p>
      </header>
      {q.isError ? (
        <p role="alert" className="text-[12px] text-rose-300">
          Could not read local harnesses: {errorDetail(q.error, "request failed")}
        </p>
      ) : q.isPending ? (
        <p className="text-[12px] text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-[12px] text-muted" data-testid="harnesses-empty">
          No machine on this server&apos;s host has reported Claude Code or the Grok CLI. Run{" "}
          <code className="font-mono text-fg-2">gban doctor</code> on the host after installing one.
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {rows.map((h) => (
            <HarnessRow key={h.name} h={h} projectId={projectId}
              active={inUse(h, credentials, project)} onUsed={refresh} />
          ))}
        </ul>
      )}
    </section>
  );
}
