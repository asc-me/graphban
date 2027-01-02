/** "Try it out" on a story card (GRPH-3769): when the button shows, and where it goes.
 * The pages a story may name are the app's own list, `appPages.json`, an equal copy of the list the
 * server checks a story against (`backend/app/services/app_pages.py`). */
import pagesFile from "./appPages.json";
import { projectPath, settingsPath } from "@/lib/routes";

interface PageRule { path: string; roles?: string[]; hosted_only?: boolean; self_host_only?: boolean }
const PAGES: Record<string, PageRule> = Object.fromEntries(
  (pagesFile.pages as PageRule[]).map((p) => [p.path, p]));

/** Numeric dot-segments of a release tag, `v` stripped: "v2027.01.1" → [2027, 1, 1]. */
function parts(v: string): number[] {
  return v.trim().replace(/^v/i, "").split(/[.\-+]/).map((s) => parseInt(s, 10)).filter((n) => !Number.isNaN(n));
}

/** -1, 0 or 1. Null when either side has no number in it — "unknown" is not "older". */
export function compareVersions(a: string, b: string): -1 | 0 | 1 | null {
  const x = parts(a);
  const y = parts(b);
  if (!x.length || !y.length) return null;
  for (let i = 0; i < Math.max(x.length, y.length); i++) {
    const d = (x[i] ?? 0) - (y[i] ?? 0);
    if (d) return d < 0 ? -1 : 1;
  }
  return 0;
}

export type TryIt =
  | { kind: "none" }
  | { kind: "later" }
  | { kind: "go"; to: string }
  | { kind: "command"; text: string }
  | { kind: "blocked"; reason: string };

export function parseTryIt(value: string): { kind: "command" | "page"; target: string } {
  const v = value.trim();
  if (v.startsWith("command:")) return { kind: "command", target: v.slice("command:".length).trim() };
  const page = (v.startsWith("page:") ? v.slice("page:".length) : v).trim().replace(/^\/+/, "");
  return { kind: "page", target: page };
}

export function tryItState(o: {
  tryIt: string | null; release: string; running: string | null | undefined;
  role: string | null | undefined; hosted: boolean; projectTag: string | null;
}): TryIt {
  if (!o.tryIt) return { kind: "none" };
  const { kind, target } = parseTryIt(o.tryIt);
  if (!target) return { kind: "none" };
  if (kind === "page" && !PAGES[target]) return { kind: "none" };
  // Only a server that runs this release or a later one has the feature. Unknown is not "later".
  const cmp = o.running ? compareVersions(o.running, o.release) : null;
  if (cmp === null || cmp < 0) return { kind: "later" };
  if (kind === "command") return { kind: "command", text: target };
  const page = PAGES[target]!;
  if (page.hosted_only && !o.hosted) {
    return { kind: "blocked", reason: "This page is only on Graphban Cloud, so it is switched off on this server." };
  }
  if (page.self_host_only && o.hosted) {
    return { kind: "blocked", reason: "This page is only on a self-hosted server, so it is switched off here." };
  }
  if (page.roles?.length && !(o.role && page.roles.includes(o.role))) {
    return { kind: "blocked",
      reason: `This page needs the ${page.roles.join(" or ")} role in this project. Ask an owner or admin to change your role.` };
  }
  const to = target.startsWith("settings/")
    ? settingsPath(target.slice("settings/".length))
    : o.hosted && o.projectTag ? projectPath(o.projectTag, target) : `/${target}`;
  return { kind: "go", to };
}
