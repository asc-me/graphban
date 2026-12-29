/**
 * The credentials view (PRD-25 S5): every credential on the deployment, what uses it, and
 * what state it is in.
 *
 * **One list, not two.** This replaced `AiProvidersPanel`, which was the only editor for the
 * legacy `providers` blob resolution used to read. S6 removed that step, so the old panel
 * became a second editor for configuration nothing consults, and it is gone.
 *
 * **A dialog, not an inline form.** Adding a credential starts by choosing a PROVIDER and only
 * then asks for details. One form with a kind dropdown makes the reader work out which fields
 * matter for the kind they picked.
 *
 * **What a kind needs comes from the registry**, not a table in this file — `auth` and the
 * endpoint default already say it, and a local copy drifts the first time a provider is added.
 *
 * **A health dot, not a chip.** State is a property OF the credential, not another tag next to
 * the tags saying what it is used for; putting it beside the model reads as "this thing, and
 * whether it works". Colour alone never carries it — every dot has a text label for anyone not
 * distinguishing red from green.
 *
 * **Controls are collapsed by default.** A list exists to be read; five buttons per row on a
 * deployment with a dozen credentials is a wall. The chevron opens the row that is being acted
 * on.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useProjectCtx } from "@/features/ProjectContext";
import { LocalHarnessesPanel } from "@/features/settings/LocalHarnessesPanel";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { keys, useCredentials, useDeciderRoles, useModelLoads, useProjectSetup, useProjects, useReindexStatus, useSetTierScorer } from "@/lib/queries";
import { settingsPath } from "@/lib/routes";
import type { AiProvider, Credential, Project } from "@/lib/types";
import { Link } from "react-router-dom";

/** Whether this credential may be offered as default or fallback (PRD-25 D-f). */
export function selectable(c: Credential): boolean {
  // `unreachable` IS selectable — it was asked and did not answer, which is a fact about the
  // world an operator may knowingly point at. `pending_validation` is not: nobody has ever
  // established that it works, so choosing it would assert something no one has checked.
  return c.state !== "pending_validation";
}

/** What this provider needs, read from the registry rather than restated here.
 *
 *  The endpoint field belongs to the whole OpenAI-compat family, not just Ollama (GRPH-625).
 *  It used to be ollama-only on the theory that a compat provider's URL is fixed by the
 *  catalogue — but picking a provider already pre-fills `base_url` from the registry and the
 *  form sends it even while the field is hidden, so the gate never protected anyone from a
 *  wrong default. What it did block is the one case the catalogue cannot cover: pointing a
 *  compat credential at YOUR url — a LiteLLM gateway, a corporate proxy, a local vLLM. The
 *  field pre-fills with the registry default, so api.openai.com stays zero-typing.
 *  Anthropic stays without one: its adapter is the native SDK, not a base_url.
 *  System One deciders also need an endpoint (PRD-45 S2). */
export function needsOf(p: AiProvider): { endpoint: boolean; key: boolean } {
  return { endpoint: p.kind === "ollama" || p.kind === "openai" || p.kind === "systemone", key: p.auth };
}

/** What model type(s) a credential serves, from its `serves` field (PRD-45 S2). */
function servesSet(c: Credential): Set<string> {
  return new Set((c.serves || "").split(",").map((s) => s.trim()).filter(Boolean));
}
export function servesChat(c: Credential): boolean { return servesSet(c).has("chat"); }
export function servesEmbed(c: Credential): boolean { return servesSet(c).has("embed"); }
export function servesDecide(c: Credential): boolean { return servesSet(c).has("decide"); }

const chip =
  "rounded border border-line-2 px-1.5 py-px font-mono text-[9px] uppercase tracking-wide";

const HEALTH: Record<Credential["state"], { colour: string; label: string }> = {
  valid: { colour: "#4ade80", label: "valid" },
  pending_validation: { colour: "#fbbf24", label: "pending validation" },
  unreachable: { colour: "#f87171", label: "unreachable" },
};

function HealthDot({ c }: { c: Credential }) {
  const h = HEALTH[c.state];
  return (
    <span
      // Labelled, not colour-only: a dot that means nothing to a red-green colourblind reader
      // would be worse than the chip it replaced.
      role="img"
      aria-label={h.label}
      title={c.state === "unreachable" && c.last_error ? `${h.label}: ${c.last_error}` : h.label}
      className="inline-block h-2 w-2 flex-none rounded-full"
      style={{ background: h.colour, boxShadow: `0 0 6px ${h.colour}99` }}
    />
  );
}

/** What a person reads for a project: its tag (or name), never the internal id. The id is a
 *  storage key — "agentledger" shown as AGENTLEDGER next to a project everyone else calls
 *  GraphBan / GRPH reads as a different project. Falls back to the id only when the project
 *  row is not loaded. */
export function projectLabel(p: Pick<Project, "id" | "name" | "tag"> | undefined, id: string): string {
  return p?.tag || p?.name || id;
}

/** Model names for the model-loading reading. A provider prefix with no model ("ollama:")
 *  names nothing, and printing it reads as a broken list ("ollama:, ollama:qwen…"). */
export function namedModels(models: string[]): string[] {
  return models.map((m) => m.trim()).filter((m) => m !== "" && !m.endsWith(":"));
}

function ProjectTag({ id, label, name, accent, fallingBack }:
  { id: string; label: string; name: string; accent: string; fallingBack: boolean }) {
  return (
    <span
      className={cn(chip, "border-transparent", fallingBack && "line-through opacity-70")}
      style={{
        color: accent,
        boxShadow: `0 0 0 1px ${accent}55, 0 0 6px ${accent}66`,
        background: `${accent}14`,
      }}
      title={
        fallingBack
          ? `${name} points here but is NOT being served by it — resolution falls back to the deployment default`
          : `${name} uses this credential`
      }
      data-project={id}
    >
      {label}
    </span>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="mb-1 block text-[10.5px] uppercase tracking-wide text-faint">{label}</span>
      {children}
    </label>
  );
}

function TinyButton({ children, className, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      {...props}
      className={cn("rounded border border-control px-2.5 py-1 font-mono text-[10px] uppercase tracking-wide text-muted hover:text-fg disabled:opacity-40 disabled:hover:text-muted", className)}
    >
      {children}
    </button>
  );
}

// ---- add ---------------------------------------------------------------------------------

function AddCredentialDialog({
  projectId, open, onOpenChange, onAdded,
}: { projectId: string; open: boolean; onOpenChange: (v: boolean) => void; onAdded: () => void }) {
  const { data: catalog } = useQuery({ queryKey: ["ai-providers"], queryFn: () => api.aiProviders() });
  const [picked, setPicked] = React.useState<AiProvider | null>(null);
  const [baseUrl, setBaseUrl] = React.useState("");
  const [apiKey, setApiKey] = React.useState("");
  const [model, setModel] = React.useState("");
  const [label, setLabel] = React.useState("");
  const [error, setError] = React.useState("");

  React.useEffect(() => {
    if (!open) { setPicked(null); setBaseUrl(""); setApiKey(""); setModel(""); setLabel(""); setError(""); }
  }, [open]);

  const create = useMutation({
    mutationFn: () => api.createCredential(projectId, {
      kind: picked!.id, label, base_url: baseUrl, api_key: apiKey, model,
    }),
    onSuccess: () => { onAdded(); onOpenChange(false); },
    onError: (e: Error) => setError(e.message),
  });

  // The stub is not a credential — it is what you get when there are none.
  const choices = (catalog?.providers ?? []).filter((p) => p.kind !== "stub");
  const needs = picked ? needsOf(picked) : { endpoint: false, key: false };
  const missing = picked
    ? [
        needs.endpoint && !baseUrl.trim() ? "an endpoint" : "",
        needs.key && !apiKey.trim() ? "a provider key" : "",
        !model.trim() && !picked.chat_model ? "a model" : "",
      ].filter(Boolean)
    : [];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{picked ? `Add ${picked.label}` : "Add a credential"}</DialogTitle>
        </DialogHeader>

        {!picked ? (
          // Scrollable: the catalogue outgrew the dialog in one ticket (GRPH-625), and a
          // provider the grid pushes past the viewport is a provider that does not exist.
          <div className="grid max-h-[55vh] grid-cols-2 gap-2 overflow-y-auto pr-1" data-testid="provider-picker">
            {choices.map((p) => (
              <button key={p.id} type="button"
                onClick={() => {
                  setPicked(p);
                  setModel(p.chat_model || "");
                  setBaseUrl(p.base_url || "");
                }}
                className="flex items-center gap-2 rounded border border-control px-3 py-2.5 text-left hover:border-accent/50">
                <span className="text-[13px] font-medium text-fg">{p.label}</span>
                <span className={cn(chip, "ml-auto text-faint")}>
                  {p.kind === "openai" ? "OpenAI-compat" : p.kind}
                </span>
              </button>
            ))}
          </div>
        ) : (
          <div className="flex flex-col gap-3" data-testid="credential-form">
            <Field label="Label">
              <Input aria-label="Label" value={label} onChange={(e) => setLabel(e.target.value)}
                placeholder={`${picked.label} credential`} />
            </Field>
            {needs.endpoint && (
              <Field label="Endpoint URL">
                <Input aria-label="Endpoint" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)}
                  placeholder={picked.base_url || "https://…"} className="font-mono text-[12px]" />
              </Field>
            )}
            {needs.key && (
              <Field label="Provider key">
                <Input aria-label="Provider key" type="password" value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)} placeholder="sk-…" />
              </Field>
            )}
            <Field label="Model">
              <Input aria-label="Model" value={model} onChange={(e) => setModel(e.target.value)}
                placeholder={picked.chat_model} className="font-mono text-[12px]" />
            </Field>

            {missing.length > 0 && (
              <p className="text-small text-amber-300">{picked.label} needs {missing.join(" and ")}</p>
            )}
            {error && <p className="text-small text-rose-300" role="alert">{error}</p>}

            <div className="flex gap-2">
              <Button disabled={missing.length > 0 || create.isPending} onClick={() => create.mutate()}>
                Add credential
              </Button>
              <Button variant="ghost" onClick={() => setPicked(null)}>Back</Button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

// ---- edit --------------------------------------------------------------------------------

function EditCredentialDialog({
  projectId, credential, onOpenChange, onSaved,
}: {
  projectId: string; credential: Credential | null;
  onOpenChange: (v: boolean) => void; onSaved: () => void;
}) {
  const { data: catalog } = useQuery({ queryKey: ["ai-providers"], queryFn: () => api.aiProviders() });
  const [apiKey, setApiKey] = React.useState("");
  const [model, setModel] = React.useState("");
  const [baseUrl, setBaseUrl] = React.useState("");
  const [error, setError] = React.useState("");
  const meta = catalog?.providers.find((p) => p.id === credential?.kind);
  const needs = meta ? needsOf(meta) : { endpoint: Boolean(credential?.base_url), key: true };

  React.useEffect(() => {
    setApiKey("");
    setModel(credential?.model ?? "");
    setBaseUrl(credential?.base_url ?? "");
    setError("");
  }, [credential]);

  const save = useMutation({
    mutationFn: () => api.updateCredential(projectId, credential!.id, {
      // An empty key means "leave it alone" — sending "" would erase a working credential
      // because the operator opened the dialog to change the model.
      ...(apiKey.trim() ? { api_key: apiKey } : {}),
      model, base_url: baseUrl,
    }),
    onSuccess: () => { onSaved(); onOpenChange(false); },
    onError: (e: Error) => setError(e.message),
  });

  return (
    <Dialog open={credential !== null} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>Edit {credential?.label || credential?.id}</DialogTitle>
        </DialogHeader>
        {credential && (
          <div className="flex flex-col gap-3" data-testid="edit-form">
            <Field label="Provider key">
              <Input aria-label="Provider key" type="password" value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder={credential.key_set ? "•••••••• (leave blank to keep)" : "sk-…"} />
            </Field>
            {needs.endpoint && (
              <Field label="Endpoint URL">
                <Input aria-label="Endpoint" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)}
                  placeholder={meta?.base_url || "https://…"} className="font-mono text-[12px]" />
              </Field>
            )}
            <Field label="Model">
              <Input aria-label="Model" value={model} onChange={(e) => setModel(e.target.value)}
                className="font-mono text-[12px]" />
            </Field>
            {/* Saving re-probes server-side, so a corrected credential leaves `unreachable`
                and its retry budget resets. Worth saying, or the operator wonders whether to
                press Test connection afterwards. */}
            <p className="text-[10.5px] text-faint">Saving re-checks the provider.</p>
            {error && <p className="text-small text-rose-300" role="alert">{error}</p>}
            <div className="flex gap-2">
              <Button disabled={save.isPending} onClick={() => save.mutate()}>Save</Button>
              <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

// ---- per-project overrides ------------------------------------------------------------------

function AddRuleDialog({
  open, onOpenChange, credentials, projects, onSaved, onError,
}: {
  open: boolean; onOpenChange: (v: boolean) => void;
  credentials: Credential[]; projects: Project[];
  onSaved: () => void; onError: (e: Error) => void;
}) {
  const [pid, setPid] = React.useState("");
  const [credentialId, setCredentialId] = React.useState("");
  const [model, setModel] = React.useState("");

  // Only projects WITHOUT a rule. Offering one that already has a rule would make "add"
  // silently mean "replace".
  const available = projects.filter((p) => !p.credential_id);
  const chosen = credentials.find((c) => c.id === credentialId);

  React.useEffect(() => {
    if (!open) { setPid(""); setCredentialId(""); setModel(""); }
  }, [open]);

  const save = useMutation({
    mutationFn: () => api.setProjectCredential(pid, {
      credential_id: credentialId,
      // Empty means "use the credential's own model" — not an override of "".
      ...(model.trim() && model.trim() !== chosen?.model ? { model_override: model.trim() } : {}),
    }),
    onSuccess: () => { onSaved(); onOpenChange(false); },
    onError,
  });

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader><DialogTitle>Add an override rule</DialogTitle></DialogHeader>
        <div className="flex flex-col gap-3" data-testid="rule-form">
          <Field label="Project">
            <select data-testid="rule-project" value={pid} onChange={(e) => setPid(e.target.value)}
              className="w-full rounded border border-control bg-transparent px-2 py-1.5 text-[12px]">
              <option value="">Choose a project…</option>
              {available.map((p) => <option key={p.id} value={p.id}>{p.name || p.id}</option>)}
            </select>
          </Field>

          <Field label="Credential">
            <select data-testid="rule-credential" value={credentialId}
              onChange={(e) => {
                setCredentialId(e.target.value);
                // Seed the model from the credential, so the dialog shows what this rule will
                // actually use rather than an empty box the reader has to interpret.
                setModel(credentials.find((c) => c.id === e.target.value)?.model ?? "");
              }}
              className="w-full rounded border border-control bg-transparent px-2 py-1.5 text-[12px]">
              <option value="">Choose a credential…</option>
              {credentials.map((c) => (
                // Provider AND model: two credentials can share a provider and differ only by
                // model, and a list showing just the provider cannot tell them apart.
                <option key={c.id} value={c.id}>
                  {(c.label || c.id)} — {c.kind} · {c.model}
                </option>
              ))}
            </select>
          </Field>

          <Field label="Model">
            <Input aria-label="Model" value={model} onChange={(e) => setModel(e.target.value)}
              placeholder={chosen?.model || "the credential's model"}
              className="font-mono text-[12px]" />
            <p className="mt-1 text-[10.5px] text-faint">
              Leave as the credential's model unless this project needs a different one.
            </p>
          </Field>

          <div className="flex gap-2">
            <Button disabled={!pid || !credentialId || save.isPending} onClick={() => save.mutate()}>
              Add rule
            </Button>
            <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

const TASK_ROLES: { id: string; label: string }[] = [
  { id: "grill.converse", label: "Grill conversation" },
  { id: "grill.classify", label: "Grill classify" },
  { id: "memory.judge", label: "Memory / eval judge" },
  { id: "assistant", label: "Assistant" },
  { id: "spec.critique", label: "Spec critique" },
];

function TaskRoles({
  credentials, projects, projectId, onChanged, onError,
}: {
  credentials: Credential[]; projects: Project[];
  projectId: string;
  onChanged: () => void; onError: (e: Error) => void;
}) {
  const project = projects.find((p) => p.id === projectId);
  const roles = project?.chat_roles ?? {};
  // Only credentials that serve the decider role are selectable for memory.decide (PRD-45 S2).
  // A chat credential pointed at memory adjudication would answer in prose — the exact
  // defect the decider type exists to prevent.
  const deciderCredentials = credentials.filter(servesDecide);
  const save = useMutation({
    mutationFn: (next: Record<string, { credential_id?: string; model_override?: string }>) =>
      api.setProjectRoles(projectId, next),
    onSuccess: onChanged, onError,
  });

  function setRole(id: string, credentialId: string) {
    const next = { ...roles };
    if (!credentialId) {
      delete next[id];
    } else {
      next[id] = { ...next[id], credential_id: credentialId };
    }
    save.mutate(next);
  }

  return (
    <section className="flex flex-col gap-3" data-testid="task-roles">
      <header>
        <h3 className="text-[13px] font-medium text-fg">Task models</h3>
        <p className="text-small text-faint">
          Classify, critique, and the memory judge can use a different credential. Unset inherits this project&apos;s chat.
          A named credential that cannot be used is ungraded — not a quieter model.
        </p>
      </header>
      <ul className="flex flex-col gap-2">
        {TASK_ROLES.map((r) => (
          <li key={r.id} className="flex items-center gap-2">
            <span className="w-44 flex-none text-[12px] text-fg-2">{r.label}</span>
            <select
              aria-label={r.label}
              value={roles[r.id]?.credential_id ?? ""}
              onChange={(e) => setRole(r.id, e.target.value)}
              className="min-w-0 flex-1 rounded border border-control bg-transparent px-2 py-1 text-[12px]"
            >
              <option value="">Inherit project chat</option>
              {credentials.map((c) => (
                <option key={c.id} value={c.id}>
                  {(c.label || c.id)} — {c.kind} · {c.model}
                </option>
              ))}
            </select>
          </li>
        ))}
      </ul>

      {/* memory.decide is separate because only decider credentials are selectable (PRD-45 S2).
          Mixing it into the chat roles list would offer chat credentials for a role that
          cannot use them — the same defect the decider type prevents at the protocol level. */}
      <div className="flex flex-col gap-2 border-t border-line pt-3" data-testid="decider-roles">
        <h4 className="text-[12px] font-medium text-fg">Memory adjudication</h4>
        <p className="text-[10.5px] text-faint">
          Only decider credentials. Inherit uses this project&apos;s or the deployment&apos;s
          decider. <span className="font-mono">none</span> turns the decider off for this
          project — chat judge, then similarity.
        </p>
        <div className="flex items-center gap-2">
          <span className="w-44 flex-none text-[12px] text-fg-2">memory.decide</span>
          <select
            aria-label="memory.decide"
            value={roles["memory.decide"]?.credential_id ?? ""}
            onChange={(e) => setRole("memory.decide", e.target.value)}
            className="min-w-0 flex-1 rounded border border-control bg-transparent px-2 py-1 text-[12px]"
          >
            <option value="">Inherit project / deployment decider</option>
            <option value="none">none — chat judge, then similarity</option>
            {deciderCredentials.map((c) => (
              <option key={c.id} value={c.id}>
                {(c.label || c.id)} — {c.kind} · {c.model}
              </option>
            ))}
          </select>
        </div>
      </div>
    </section>
  );
}

/** Each decider job's pointer: the head it resolves to and whether its gate has passed
 *  (GRPH-P105 S1). A role with no pointer reads "none" — it has no decider. */
function DeciderPointers({ projectId }: { projectId: string }) {
  const { data } = useDeciderRoles(projectId);
  const setScorer = useSetTierScorer(projectId);
  const roles = data?.roles ?? [];
  const scorers = data?.scorers ?? {};
  const tierCheap = data?.tier_cheap_models ?? [];
  if (roles.length === 0) return null;
  return (
    <section className="flex flex-col gap-2" data-testid="decider-pointers">
      <header>
        <h3 className="text-[13px] font-medium text-fg">Decider pointers</h3>
        <p className="text-small text-faint">
          Until a job&apos;s gate has passed, that job runs as it did before its decider.
        </p>
      </header>
      <ul className="flex flex-col gap-1">
        {roles.map((r) => {
          const none = r.source === "none" || !r.head;
          const isTier = r.role === "delegation.tier";
          const pinned = typeof r.calibration?.cheap_model === "string" ? r.calibration.cheap_model : "";
          const inert = isTier && !none && !!pinned && !tierCheap.includes(pinned);
          return (
            <li key={r.role} className="flex flex-wrap items-center gap-3" data-testid={`decider-pointer-${r.role}`}>
              <span className="w-44 flex-none font-mono text-[12px] text-fg-2">{r.role}</span>
              {none ? (
                <span className="text-[12px] text-faint">none</span>
              ) : (
                <>
                  <span className="font-mono text-[12px] text-fg">{r.head}</span>
                  <span className={cn(chip, "text-faint")}>{r.source}</span>
                  <span className={cn(chip, r.gate_passed ? "text-emerald-300" : "text-amber-300")}>
                    {r.gate_passed ? "gate passed" : "gate not passed"}
                  </span>
                </>
              )}
              {isTier && r.project && (
                <TinyButton disabled={setScorer.isPending} onClick={() => setScorer.mutate(null)}>
                  Turn off
                </TinyButton>
              )}
              {(scorers[r.role] ?? []).length > 0 && (
                <ul className="ml-auto flex flex-col gap-0.5" data-testid={`decider-scorers-${r.role}`}>
                  {(scorers[r.role] ?? []).map((sc) => (
                    <li key={sc.name} className="flex items-center gap-2" data-testid={`decider-scorer-${sc.name}`}>
                      <span className="font-mono text-small text-fg-2">{sc.name}</span>
                      <span className={cn(chip, "text-faint")}>AUC {sc.auc == null ? "—" : sc.auc.toFixed(3)}</span>
                      <span className={cn(chip, sc.gate_passed ? "text-emerald-300" : "text-amber-300")}>
                        {sc.gate_passed ? "gate passed" : "gate not passed"}
                      </span>
                      {!none && r.head === sc.name ? (
                        <span className={cn(chip, "text-emerald-300")}>in use</span>
                      ) : isTier && sc.gate_passed ? (
                        <TinyButton disabled={setScorer.isPending}
                                    onClick={() => setScorer.mutate(sc.name)}>
                          Use this scorer
                        </TinyButton>
                      ) : null}
                    </li>
                  ))}
                </ul>
              )}
              {inert && (
                <p className="basis-full text-small text-amber-300" data-testid="decider-tier-inert">
                  Inert: this scorer is pinned to {pinned}, but the tier map&apos;s cheap model is{" "}
                  {tierCheap.length > 0 ? tierCheap.join(", ") : "not set"}. Delegation falls back
                  to today&apos;s rule until they match.
                </p>
              )}
            </li>
          );
        })}
      </ul>
      {setScorer.error && (
        <p className="text-small text-red-300" role="alert">{(setScorer.error as Error).message}</p>
      )}
    </section>
  );
}

function OverrideRules({
  credentials, projects, onChanged, onError,
}: {
  credentials: Credential[]; projects: Project[];
  onChanged: () => void; onError: (e: Error) => void;
}) {
  const [adding, setAdding] = React.useState(false);

  const clear = useMutation({
    // Clearing the pointer AND the model together: a model override left behind would apply to
    // whatever the project inherits next, which is not what "remove this rule" means.
    mutationFn: (pid: string) =>
      api.setProjectCredential(pid, { credential_id: null, model_override: "" }),
    onSuccess: onChanged, onError,
  });
  const clearDecider = useMutation({
    mutationFn: (pid: string) =>
      api.setProjectCredential(pid, { decider_credential_id: null }),
    onSuccess: onChanged, onError,
  });

  // Only projects that HAVE a rule (chat or decider). Listing every project made the common
  // case — most projects inherit — into a wall of rows saying nothing.
  const rules = projects.filter((p) => p.credential_id || p.decider_credential_id);
  const byId = new Map(credentials.map((c) => [c.id, c]));

  return (
    <section className="flex flex-col gap-3" data-testid="override-rules">
      <header className="flex items-center justify-between">
        <div>
          <h3 className="text-[13px] font-medium text-fg">Override rules</h3>
          <p className="text-small text-faint">
            Projects listed here use their own credential. Everything else uses the deployment
            default, unless Offline is in effect for it.
          </p>
        </div>
        <Button onClick={() => setAdding(true)}>Add rule</Button>
      </header>

      <AddRuleDialog open={adding} onOpenChange={setAdding} credentials={credentials}
        projects={projects} onSaved={onChanged} onError={onError} />

      {rules.length === 0 ? (
        <p className="text-[12px] text-muted">
          No overrides — projects use the deployment default unless Offline is in effect.
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {rules.map((p) => {
            const chatCred = p.credential_id ? byId.get(p.credential_id) : null;
            const deciderCred = p.decider_credential_id ? byId.get(p.decider_credential_id) : null;
            return (
              <li key={p.id} data-testid={`rule-${p.id}`}
                  className="flex flex-col gap-2 rounded border border-line bg-surface-2/40 px-4 py-3">
                <div className="flex items-center gap-3">
                  <span className={cn(chip, "border-transparent")}
                    style={{ color: p.accent, boxShadow: `0 0 0 1px ${p.accent}55, 0 0 6px ${p.accent}66`,
                             background: `${p.accent}14` }}
                    title={p.name || p.id}>
                    {projectLabel(p, p.id)}
                  </span>
                  {chatCred && (
                    <>
                      <span className="text-[12px] text-muted">chat</span>
                      <span className="text-[13px] text-fg">{chatCred.label || p.credential_id}</span>
                      <span className={cn(chip, "text-faint")}>{chatCred.kind}</span>
                      <span className="font-mono text-[10.5px] text-muted-2">
                        {p.model_override || chatCred.model || ""}
                      </span>
                      {p.model_override && (
                        <span className={cn(chip, "border-amber-400/40 text-amber-300")}>model override</span>
                      )}
                      <TinyButton className="ml-auto" onClick={() => clear.mutate(p.id)}>Remove chat</TinyButton>
                    </>
                  )}
                  {!chatCred && <span className="ml-auto" />}
                </div>
                {deciderCred && (
                  <div className="flex items-center gap-3 pl-4" data-testid={`rule-decider-${p.id}`}>
                    <span className="text-[12px] text-muted">decider</span>
                    <span className="text-[13px] text-fg">{deciderCred.label || p.decider_credential_id}</span>
                    <span className={cn(chip, "text-faint")}>{deciderCred.kind}</span>
                    <span className="font-mono text-[10.5px] text-muted-2">{deciderCred.model}</span>
                    <TinyButton className="ml-auto" onClick={() => clearDecider.mutate(p.id)}>Remove decider</TinyButton>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

// ---- re-index -------------------------------------------------------------------------------

function ReindexBanner({ projectId }: { projectId: string }) {
  const { data } = useReindexStatus(projectId);
  if (!data?.running) return null;
  const done = data.tables.reduce((n, t) => n + t.done, 0);
  const total = data.tables.reduce((n, t) => n + t.total, 0);
  return (
    <div className="rounded border border-amber-500/30 bg-amber-500/10 px-3.5 py-2.5 text-[12px]" role="status">
      <p>Re-indexing, {done} of {total}.</p>
      <p className="text-[10.5px] text-amber-200/80">
        Search spans two embedding spaces until this finishes — results may be inconsistent.
      </p>
    </div>
  );
}

// ---- the panel --------------------------------------------------------------------------------

export function CredentialsPanel() {
  const { activeId: projectId } = useProjectCtx();
  const qc = useQueryClient();
  const { data, isLoading } = useCredentials(projectId);
  const { data: projects } = useProjects();
  const [adding, setAdding] = React.useState(false);
  const [editing, setEditing] = React.useState<Credential | null>(null);
  const [openRows, setOpenRows] = React.useState<Record<string, boolean>>({});
  const [failure, setFailure] = React.useState("");

  const byProject = React.useMemo(() => {
    const m: Record<string, Project> = {};
    for (const p of (projects ?? []) as Project[]) m[p.id] = p;
    return m;
  }, [projects]);

  // **Both queries, because this panel reads both.** The credential cards come from
  // `useCredentials` and the override rules from `useProjects`, and a write touches both: a
  // pointer change alters a credential's `used_by` AND the project's own `credential_id`.
  //
  // Invalidating only the first is what made "Remove" delete the tag on the card above while
  // leaving the rule in the list — the same write, half-rendered.
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["credentials", projectId] });
    qc.invalidateQueries({ queryKey: keys.projects });
  };
  const onError = (e: Error) => setFailure(e.message);

  const setDefaults = useMutation({
    mutationFn: (body: Parameters<typeof api.setScopeDefaults>[1]) => api.setScopeDefaults(projectId, body),
    onSuccess: refresh, onError,
  });
  // Set embedding is its own mutation because a 409 from the embedder probe (dimension
  // mismatch, vectors already indexed in another space, column width) must surface the
  // refusal text AND offer Re-index — not just join the generic failure banner.
  const [embedError, setEmbedError] = React.useState("");
  const setEmbedding = useMutation({
    mutationFn: (id: string) => api.setScopeDefaults(projectId, { embed_credential_id: id }),
    onSuccess: () => { setEmbedError(""); refresh(); },
    onError: (e: Error) => setEmbedError(e.message),
  });
  const retry = useMutation({
    mutationFn: (id: string) => api.retryCredential(projectId, id), onSuccess: refresh, onError,
  });
  const remove = useMutation({
    // A 409 naming every referencing project — surfaced verbatim, because it already says
    // exactly which projects to fix and rewording it would lose them.
    mutationFn: (id: string) => api.deleteCredential(projectId, id), onSuccess: refresh, onError,
  });

  const credentials = data?.credentials ?? [];

  return (
    <div className="flex flex-col gap-6">
      <ModelLoadReading projectId={projectId} />
      <LocalHarnessesPanel />
      <section className="flex flex-col gap-3">
        <header className="flex items-center justify-between">
          <div>
            <h2 className="text-[13px] font-medium text-fg">Credentials</h2>
            <p className="text-small text-faint">
              Every LLM credential configured on this deployment. Projects inherit the default unless they override it.
              These are LLM credentials — not Graphban API keys.
            </p>
          </div>
          <div className="flex items-center gap-3">
            {/* Fleet's "Looking for MCP?" / API keys' "Looking for seats?": this page is
                what the box runs on. Agent keys that call Graphban live on API keys. */}
            <Link
              to={settingsPath("project/api-keys")}
              className="text-[12px] text-muted transition-colors hover:text-fg-2"
            >
              Looking for API keys?
            </Link>
            <Button onClick={() => setAdding(true)}>Add credential</Button>
          </div>
        </header>

        <ProjectModelReading projectId={projectId} credentials={credentials}
          projects={(projects ?? []) as Project[]} />
        <ReindexBanner projectId={projectId} />
        {embedError && (
          <div className="rounded border border-rose-500/30 bg-rose-500/10 px-3.5 py-2.5 text-[12px]" role="alert" data-testid="embed-error">
            <p className="text-rose-300">{embedError}</p>
            <p className="mt-1 text-[10.5px] text-rose-200/70">
              The embedding space may need re-indexing to match this credential.
            </p>
          </div>
        )}
        <AddCredentialDialog projectId={projectId} open={adding} onOpenChange={setAdding} onAdded={refresh} />
        <EditCredentialDialog projectId={projectId} credential={editing}
          onOpenChange={(v) => !v && setEditing(null)} onSaved={refresh} />
        {failure && <p className="text-[12px] text-rose-300" role="alert">{failure}</p>}

        {isLoading && <p className="text-[12px] text-muted">Loading…</p>}
        {!isLoading && credentials.length === 0 && (
          <p className="text-[12px] text-muted">
            No credentials yet. Projects fall back to the offline stub until one is added.
          </p>
        )}

        <ul className="flex flex-col gap-2">
          {credentials.map((c) => {
            const open = !!openRows[c.id];
            return (
              <li key={c.id} data-testid={`credential-${c.id}`}
                  className="rounded border border-line bg-surface-2/40">
                <button
                  type="button"
                  aria-expanded={open}
                  aria-label={`Actions for ${c.label || c.id}`}
                  onClick={() => setOpenRows((r) => ({ ...r, [c.id]: !r[c.id] }))}
                  className="flex w-full flex-wrap items-center gap-2.5 px-4 py-3 text-left"
                >
                  <ChevronRight size={14}
                    className={cn("flex-none text-faint transition-transform", open && "rotate-90")} />
                  {/* The label leads: "anthropic" stopped being a unique name the moment two
                      keys could exist. */}
                  <span className="text-[13px] font-medium text-fg">{c.label || c.id}</span>
                  <span className={cn(chip, "text-faint")}>{c.kind}</span>

                  {/* Health sits with the model: "this thing, and whether it works" — rather
                      than as another chip among the tags saying what it is used FOR. */}
                  <span className="flex items-center gap-1.5">
                    <HealthDot c={c} />
                    <span className="font-mono text-[10.5px] text-muted-2">{c.model}</span>
                  </span>

                  <span className="ml-auto flex flex-wrap items-center gap-1.5">
                    {c.is_default && <span className={cn(chip, "border-sky-400/40 text-sky-300")}>default</span>}
                    {c.is_fallback && <span className={cn(chip, "border-violet-400/40 text-violet-300")}>fallback</span>}
                    {c.is_embed && <span className={cn(chip, "border-teal-400/40 text-teal-300")}>embedding</span>}
                    {c.is_decider && <span className={cn(chip, "border-amber-400/40 text-amber-300")}>decider</span>}
                    {c.used_by.map((p) => (
                      <ProjectTag key={p} id={p} label={projectLabel(byProject[p], p)}
                        name={byProject[p]?.name || p} accent={byProject[p]?.accent ?? "#8b8b8b"}
                        fallingBack={c.falling_back.includes(p)} />
                    ))}
                  </span>
                </button>

                {c.state === "unreachable" && c.last_error && (
                  <p className="border-t border-line px-4 py-2 text-[10.5px] text-rose-300/80">
                    {c.last_error}
                  </p>
                )}

                {open && (
                  <div className="flex flex-wrap gap-2 border-t border-line px-4 py-2.5 animate-fade">
                    {servesChat(c) && (
                      <>
                        <TinyButton disabled={c.is_default || !selectable(c)}
                          title={!selectable(c) ? "not validated yet — test the connection first" : undefined}
                          onClick={() => setDefaults.mutate({ default_credential_id: c.id })}>Set default</TinyButton>
                        <TinyButton disabled={c.is_fallback || !selectable(c)}
                          title={!selectable(c) ? "not validated yet — test the connection first" : undefined}
                          onClick={() => setDefaults.mutate({ fallback_credential_id: c.id })}>Set fallback</TinyButton>
                      </>
                    )}
                    {servesEmbed(c) && (
                      <TinyButton disabled={c.is_embed || !selectable(c)}
                        title={!selectable(c) ? "not validated yet — test the connection first" : undefined}
                        onClick={() => setEmbedding.mutate(c.id)}>Set embedding</TinyButton>
                    )}
                    {servesDecide(c) && (
                      <TinyButton disabled={c.is_decider || !selectable(c)}
                        title={!selectable(c) ? "not validated yet — test the connection first" : undefined}
                        onClick={() => setDefaults.mutate({ decider_credential_id: c.id })}>Set decider</TinyButton>
                    )}
                    <TinyButton onClick={() => setEditing(c)}>Edit</TinyButton>
                    <TinyButton onClick={() => retry.mutate(c.id)}>Test connection</TinyButton>
                    <TinyButton onClick={() => remove.mutate(c.id)}>Delete</TinyButton>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      </section>

      {credentials.length > 0 && (
        <OverrideRules credentials={credentials} projects={(projects ?? []) as Project[]}
          onChanged={refresh} onError={onError} />
      )}
      <DeciderPointers projectId={projectId} />
      {credentials.length > 0 && (
        <TaskRoles credentials={credentials} projects={(projects ?? []) as Project[]}
          projectId={projectId} onChanged={refresh} onError={onError} />
      )}
    </div>
  );
}


/** What answers this project's chat (GRPH-3320).
 *
 *  Offline is shown only when IN EFFECT: the checklist's `offline` is the server's
 *  resolution-side answer, not the bare recorded flag — a project that carries a
 *  pre-GRPH-3320 flag and runs on the default must not read as Offline here. Otherwise
 *  the row names the credential that answers: the project's own pointer, else the
 *  deployment default, else the stub. */
function ProjectModelReading({ projectId, credentials, projects }: {
  projectId: string; credentials: Credential[]; projects: Project[];
}) {
  const { data: setup } = useProjectSetup(projectId);
  if (!setup) return null;
  if (setup.offline) {
    return (
      <p className="text-[12px] text-muted" data-testid="project-model-reading">
        Offline is in effect for this project — chat, grill, the PRD judge and lesson
        extraction use the offline stub; no model is called. Choosing a credential turns it off.
      </p>
    );
  }
  const own = projects.find((p) => p.id === projectId)?.credential_id;
  const answering = credentials.find((c) => c.id === own) ?? credentials.find((c) => c.is_default);
  return (
    <p className="text-[12px] text-muted" data-testid="project-model-reading">
      {answering ? (
        <>
          Answers for this project: <span className="text-fg">{answering.label || answering.id}</span>{" "}
          <span className="font-mono text-[10.5px]">{answering.model}</span>
          {!own && " (deployment default)"}.
        </>
      ) : (
        "No credential is configured — the offline stub answers this project."
      )}
    </p>
  );
}

/** Is this box paying to reload models between calls?
 *
 *  This panel is where an operator decides how their instance talks to its models, so it
 *  is where the cost of NOT keeping one resident belongs. `OLLAMA_KEEP_ALIVE` is
 *  deliberately not a field here: how long a 15GB model is pinned is the box's RAM
 *  budget, one credential's setting would silently contradict another pointed at the same
 *  host, and — the reason that decided it — nobody can choose 30m over 5m without this
 *  number. A knob nobody can set well is worse than no knob.
 *
 *  Silent when nothing can measure a load. Zero reloads out of zero measurable calls is
 *  not a clean bill of health, and printing "no reloads" there would be a claim about a
 *  box nobody has looked at.
 */
function ModelLoadReading({ projectId }: { projectId: string }) {
  const { data } = useModelLoads(projectId);
  if (!data || data.reporting === 0) return null;

  const seconds = (ms: number) => `${(ms / 1000).toFixed(1)}s`;
  const paying = data.reloads > 0;
  const models = namedModels(data.models);
  return (
    <section
      className={cn("rounded-[11px] border px-3 py-2.5",
                    paying ? "border-[#4a3a12] bg-[rgba(224,179,74,0.07)]" : "border-line-2 bg-surface-2/60")}
    >
      <div className="font-mono text-[10px] uppercase tracking-wide text-faint">Model loading</div>
      {paying ? (
        <p className="mt-1.5 text-[11.5px] leading-relaxed text-fg-2">
          <span className="font-medium text-[#e0b34a]">
            {data.reloads} of the last {data.reporting} measured calls waited for a model to
            load
          </span>{" "}
          — {seconds(data.reload_ms_total)} in total, worst {seconds(data.worst_ms)}
          {models.length > 0 && <> ({models.join(", ")})</>}. Set{" "}
          <code className="font-mono text-[10.5px] text-fg">OLLAMA_KEEP_ALIVE</code> (say{" "}
          <code className="font-mono text-[10.5px] text-fg">30m</code>) to keep it resident
          between calls; it costs that model&rsquo;s full weight in RAM for as long as you ask
          for.
        </p>
      ) : (
        <p className="mt-1.5 text-[11.5px] leading-relaxed text-muted">
          None of the last {data.reporting} measured calls waited for a model to load — the
          model is resident when work arrives. Nothing to tune.
        </p>
      )}
    </section>
  );
}
