/**
 * Local-harness model choices (GRPH-P106 "Setup wizard", D5), shared by the Quick start's
 * Model step and the New project wizard (GRPH-2096). One module so the two never drift:
 * the same offer read, the same choice rows, the same one-click writer.
 *
 * - An `available` harness is selectable as "Local · <label>".
 * - One installed but not signed in, or with its bridge down, is shown but not selectable,
 *   with the reason and the command that fixes it.
 * - With no offer (empty, or a failed read) there are no rows, and nothing preselects one.
 */
import { api } from "@/lib/api";
import { useHarnessOffer } from "@/lib/queries";
import type { HarnessOffer } from "@/lib/types";

export { useHarnessOffer };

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
