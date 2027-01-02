import * as React from "react";

import { Button } from "@/components/ui/button";
import type { LinkNegotiationRead, LinkPage } from "@/lib/api";

type ClauseText = { id: number; text: string; state: string };
type Changes = NonNullable<LinkNegotiationRead["changed_since_signed"][number]["changes"]>;

/** Clauses added, removed and reworded between two texts of the same contract. */
export function diffClauses(was: ClauseText[], now: ClauseText[]): Changes {
  const kept = (cs: ClauseText[]) => cs.filter((c) => c.state !== "dropped");
  const then = Object.fromEntries(kept(was).map((c) => [c.id, c.text]));
  const cur = Object.fromEntries(kept(now).map((c) => [c.id, c.text]));
  return {
    added: Object.keys(cur).filter((k) => !(k in then)).map((k) => cur[Number(k)] ?? cur[k]),
    removed: Object.keys(then).filter((k) => !(k in cur)).map((k) => then[Number(k)] ?? then[k]),
    reworded: Object.keys(cur)
      .filter((k) => k in then && then[k] !== cur[k])
      .map((k) => ({ was: then[k], now: cur[k] })),
  };
}

function hasChanges(c: Changes): boolean {
  return (c.added?.length ?? 0) + (c.removed?.length ?? 0) + (c.reworded?.length ?? 0) > 0;
}

/** The version the signatures will put in force: one past the one that is in force now. */
export function signingVersion(page: LinkPage): string {
  const v = page.contract?.version;
  if (typeof v === "number") return String(v + 1);
  if (typeof v === "string" && /^\d+$/.test(v)) return String(Number(v) + 1);
  return "1";
}

/** What changed in the text since this person signed: clauses added, removed and reworded. */
export function ChangeSummary({ changes }: { changes: Changes }) {
  const { added = [], removed = [], reworded = [] } = changes;
  return (
    <ul data-testid="signing-changes" className="list-disc space-y-0.5 pl-5 text-[13px] text-fg-2">
      {added.map((t) => <li key={`a-${t}`}>Added: {t}</li>)}
      {removed.map((t) => <li key={`r-${t}`}>Removed: {t}</li>)}
      {reworded.map((t) => <li key={`w-${t.now}`}>Reworded: “{t.was}” → “{t.now}”</li>)}
    </ul>
  );
}

/**
 * Signing and the contract in force (GRPH-3679). `read` is the text as the page last fetched it;
 * signing sends its hash, and the server refuses (409) when the text has moved on. Then the page
 * refetches and shows the new text and what changed, and nothing is signed unseen.
 *
 * "Ask for a change" / "Start a contract" are not offered here: PUT /contract still writes a
 * version at once (GRPH-3674). A button that overwrites the in-force contract is worse than none.
 */
export function LinkSigning({
  page, read, ownsAny, ownsBoth, mineProjectIds, onSign, onSendBack, pending, error,
}: {
  page: LinkPage;
  read: LinkNegotiationRead | undefined;
  ownsAny: boolean;
  ownsBoth: boolean;
  /** Projects this person owns that are an end of the link. */
  mineProjectIds: string[];
  onSign: (hash: string) => void;
  onSendBack: (note: string) => void;
  pending: boolean;
  error: string | null;
}) {
  const [box, setBox] = React.useState<"back" | null>(null);
  const [note, setNote] = React.useState("");
  const seen = React.useRef<ClauseText[] | undefined>(undefined);
  const [refusedDiff, setRefusedDiff] = React.useState<Changes | null>(null);
  const tag = (id: string) => (id === page.from_project.id ? page.from_project : page.to_project).tag;
  const signed = read?.signatures.map((s) => s.project_id) ?? [];
  const missing = [page.from_project.id, page.to_project.id].filter((id) => !signed.includes(id));
  const mineChanged = read?.changed_since_signed.filter((c) => mineProjectIds.includes(c.project_id) && c.changes) ?? [];

  React.useEffect(() => {
    if (!read) return;
    if (error && seen.current) {
      const d = diffClauses(seen.current, read.clauses);
      setRefusedDiff(hasChanges(d) ? d : null);
    } else if (!error) {
      seen.current = read.clauses;
      setRefusedDiff(null);
    }
  }, [read, error]);

  const noteBox = (label: string, send: (n: string) => void) => (
    <div className="space-y-1.5">
      <textarea aria-label={label} value={note} onChange={(e) => setNote(e.target.value)} rows={3}
        className="w-full rounded-md border border-control bg-surface p-2 text-[13px] text-fg" />
      <Button type="button" size="sm" disabled={pending || !note.trim()}
        onClick={() => { send(note.trim()); setNote(""); setBox(null); }}>
        Send
      </Button>
    </div>
  );

  if (page.state === "ready_to_sign" && read) {
    return (
      <section data-testid="link-signing" className="space-y-2 rounded-[11px] border border-line-2 bg-surface-2 p-3">
        <p className="text-[13px] text-fg-2" data-testid="signing-who">
          {signed.length ? `Signed: ${signed.map(tag).join(", ")}. ` : "Nobody has signed yet. "}
          {missing.length ? `Still to sign: ${missing.map(tag).join(", ")}.` : ""}
          {ownsBoth && " You own both projects, so one signature is enough."}
        </p>
        {mineChanged.map((c) => (
          <div key={c.user_id} data-testid="signing-since">
            <p className="text-[13px] font-medium text-fg">You signed an earlier text. Since then:</p>
            <ChangeSummary changes={c.changes!} />
          </div>
        ))}
        {error && (
          <div role="alert" data-testid="signing-refused" className="text-[13px] text-red-500">
            {error} The text below is the current one; read it, then sign again.
          </div>
        )}
        {error && refusedDiff && (
          <div data-testid="signing-refused-changes">
            <p className="text-[13px] font-medium text-fg">What changed:</p>
            <ChangeSummary changes={refusedDiff} />
          </div>
        )}
        <ol className="list-decimal space-y-0.5 pl-5 text-[13px] text-fg" data-testid="signing-text">
          {read.clauses.filter((c) => c.state !== "dropped").map((c) => <li key={c.id}>{c.text}</li>)}
        </ol>
        {ownsAny ? (
          <div className="flex flex-wrap gap-2">
            <Button type="button" disabled={pending} onClick={() => onSign(read.contract_hash)}>
              Sign version {signingVersion(page)}
            </Button>
            <Button type="button" variant="outline" disabled={pending} onClick={() => setBox(box === "back" ? null : "back")}>
              Send back with a note
            </Button>
          </div>
        ) : (
          <p data-testid="signing-owner-decides" className="text-[13px] text-muted">An owner of one of the two projects signs this.</p>
        )}
        {box === "back" && noteBox("Note for both agents", onSendBack)}
      </section>
    );
  }

  if (page.state === "in_force" || page.state === "linked_no_contract") {
    const inForce = page.state === "in_force" && page.contract;
    return (
      <section data-testid="link-signing" className="space-y-2 rounded-[11px] border border-line-2 bg-surface-2 p-3">
        <p className="text-[13px] text-fg-2" data-testid="signing-in-force">
          {inForce
            ? page.contract!.signed
              ? `Version ${String(page.contract!.version)} stays in force until both owners sign the next one.`
              : `Version ${String(page.contract!.version)} is in force (not signed). It stays until both owners sign the next one.`
            : "This link has no contract."}
        </p>
      </section>
    );
  }
  return null;
}
