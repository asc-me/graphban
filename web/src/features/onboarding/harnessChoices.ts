/**
 * Local-harness model choices (GRPH-P106 "Setup wizard", D5), shared by the Quick start's
 * Model step and the New project wizard (GRPH-2096). One module so the two never drift:
 * the same offer read, the same choice rows, the same one-click writer.
 *
 * - An `available` harness is selectable as "Local · <label>".
 * - One installed but not signed in, or with its bridge down, is shown but not selectable,
 *   with the reason and the command that fixes it.
 * - With no offer there are no harness rows, and nothing preselects one. Instead one
 *   non-selectable status row says why (GRPH-2120): still checking, none detected (with the
 *   commands that make one appear), or the read failed — a failed read never reads as "none".
 *
 * It also holds the "Deployment default" choice (GRPH-2119): when the caller's scope has a
 * default chat credential, a project with no credential of its own resolves to it, so both
 * Model steps show it FIRST and preselect it. Choosing it writes nothing — the project
 * inherits. An unusable default is still shown and preselected (resolution still returns
 * it), with its state as the reason.
 */
import { api } from "@/lib/api";
import { useHarnessOffer, useScopeDefaultCredential } from "@/lib/queries";
import type { HarnessOffer, ScopeDefaultCredential } from "@/lib/types";

export { useHarnessOffer, useScopeDefaultCredential };

/** The choice id for "inherit the scope's default credential". */
export const DEFAULT_CHOICE = "default";
export type DefaultId = typeof DEFAULT_CHOICE;

export type DefaultModelChoice = {
  id: DefaultId;
  title: string;
  sub: string;
  desc: string;
  /** The default's state when it is not `valid` — shown, never used to hide or disable it. */
  reason?: string;
};

/** How a scope default names itself: its label, else `kind/model`, else its kind. */
export function defaultCredentialName(d: ScopeDefaultCredential): string {
  if (d.label.trim()) return d.label.trim();
  return d.model ? `${d.kind}/${d.model}` : d.kind;
}

/** The "Deployment default" choice, or null when the scope has no default. */
export function deploymentDefaultChoice(d: ScopeDefaultCredential | null | undefined): DefaultModelChoice | null {
  if (!d) return null;
  return {
    id: DEFAULT_CHOICE,
    title: "Deployment default",
    sub: defaultCredentialName(d),
    desc: "What this deployment already uses. Nothing to store: the project inherits it.",
    reason: d.state === "valid" ? undefined : d.state.replace(/_/g, " "),
  };
}

/** The Review / summary label for the default choice. */
export function deploymentDefaultLabel(d: ScopeDefaultCredential | null | undefined): string {
  return d ? `Deployment default · ${defaultCredentialName(d)}` : "Deployment default";
}

export const HARNESS_PREFIX = "harness:";
/** Where `gban harness install` stores the bridge token (`gban.harness.state_path`). */
export const HARNESS_TOKEN_PATH = "~/.graphban/harness.json";

/** A harness choice is `harness:<name>`, `<name>` being the offer's harness (`claude`, `grok`). */
export type HarnessId = `${typeof HARNESS_PREFIX}${string}`;

export type HarnessChoice = {
  id: HarnessId;
  title: string;
  sub: string;
  desc: string;
  disabled?: boolean;
  reason?: string;
  command?: string;
};

/** The harness a choice id names, or "" for a non-harness choice. */
export const harnessName = (m: string) => (m.startsWith(HARNESS_PREFIX) ? m.slice(HARNESS_PREFIX.length) : "");

/** One choice per offered harness. Only an `available` one selects. */
export function harnessChoices(offers: HarnessOffer[] | undefined): HarnessChoice[] {
  return (offers ?? []).map((h) => ({
    id: `${HARNESS_PREFIX}${h.name}` as HarnessId,
    title: "Local",
    sub: h.label,
    desc: h.available ? `${h.label} on this machine, through its harness bridge. No API key.` : `${h.label} is installed but can’t answer yet.`,
    disabled: !h.available,
    reason: h.available ? undefined : h.detail || h.state.replace(/_/g, " "),
    command: h.available ? undefined : h.command || undefined,
  }));
}

/** The commands that make a harness appear in the offer, run on this server's computer. */
export const HARNESS_SETUP_COMMANDS = ["gban harness install", "gban harness serve"] as const;

/** A non-selectable row explaining why no harness is offered (GRPH-2120). */
export type HarnessStatusRow = {
  kind: "loading" | "empty" | "error";
  title: string;
  desc: string;
  commands?: readonly string[];
};

/**
 * The status row for the harness offer read, or null when it offered at least one harness.
 * Loading, empty and failed are three distinct rows: a failed read must not look like none.
 */
export function harnessStatusRow(offer: {
  data?: HarnessOffer[];
  isLoading?: boolean;
  isError?: boolean;
}): HarnessStatusRow | null {
  if (offer.data && offer.data.length > 0) return null;
  if (offer.isError)
    return {
      kind: "error",
      title: "Couldn't check for a locally installed harness",
      desc: "The harness check on this server failed. Try again later, or pick another model.",
    };
  if (!offer.data)
    return offer.isLoading
      ? { kind: "loading", title: "Checking for a locally installed harness…", desc: "Looking for Claude Code or Grok on this server's computer." }
      : null;
  return {
    kind: "empty",
    title: "No locally installed harness detected",
    desc: "On this server's computer, run these to make Claude Code or Grok appear here:",
    commands: HARNESS_SETUP_COMMANDS,
  };
}

/** The server holds this harness's bridge token from `gban`'s report (GRPH-2084): no paste needed. */
export function harnessTokenHeld(offers: HarnessOffer[] | undefined, m: string): boolean {
  const name = harnessName(m);
  return !!name && !!offers?.find((h) => h.name === name)?.token_held;
}

/** Store a provider credential and point the project at it. */
export async function saveModelCredential(
  projectId: string,
  kind: "ollama" | "anthropic" | "local_harness",
  body: { base_url?: string; api_key?: string; model?: string; label?: string },
) {
  const created = await api.createCredential(projectId, {
    kind,
    label: kind === "ollama" ? "Ollama (quick start)" : kind === "anthropic" ? "Claude (quick start)" : "Local harness",
    ...body,
  });
  await api.setProjectCredential(projectId, { credential_id: created.id });
  return created;
}

/**
 * Store a `local_harness` credential for a harness choice and point the project at it. When
 * the server holds the bridge token this is the one-click `use`; otherwise the pasted token
 * is the credential's key (the bridge refuses any call without it). Returns the stored state.
 */
export async function storeLocalHarness(
  projectId: string,
  m: string,
  offers: HarnessOffer[] | undefined,
  bridgeToken: string,
): Promise<{ state: string }> {
  const name = harnessName(m);
  if (harnessTokenHeld(offers, m)) return api.useHarness(projectId, name);
  const label = offers?.find((h) => h.name === name)?.label ?? name;
  return saveModelCredential(projectId, "local_harness", {
    model: name,
    label: `${label} (local harness)`,
    api_key: bridgeToken.trim(),
  });
}
