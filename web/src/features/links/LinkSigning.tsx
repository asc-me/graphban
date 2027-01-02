import * as React from "react";

import { Button } from "@/components/ui/button";
import type { LinkNegotiationRead, LinkPage } from "@/lib/api";

/** What changed in the text since this person signed: clauses added, removed and reworded. */
export function ChangeSummary({ changes }: { changes: NonNullable<LinkNegotiationRead["changed_since_signed"][number]["changes"]> }) {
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
 */
export function LinkSigning({
  page, read, ownsAny, ownsBoth, mineProjectIds, onSign, onSendBack, onAskChange, pending, error,
}: {
  page: LinkPage;
  read: LinkNegotiationRead | undefined;
  ownsAny: boolean;
  ownsBoth: boolean;
  /** Projects this person owns that are an end of the link. */
  mineProjectIds: string[];
  onSign: (hash: string) => void;
  onSendBack: (note: string) => void;
  onAskChange: (note: string) => void;
  pending: boolean;
  error: string | null;
}) {
  const [box, setBox] = React.useState<"back" | "change" | null>(null);
  const [note, setNote] = React.useState("");
  const tag = (id: string) => (id === page.from_project.id ? page.from_project : page.to_project).tag;
  const signed = read?.signatures.map((s) => s.project_id) ?? [];
  const missing = [page.from_project.id, page.to_project.id].filter((id) => !signed.includes(id));
  const mineChanged = read?.changed_since_signed.filter((c) => mineProjectIds.includes(c.project_id) && c.changes) ?? [];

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
        <ol className="list-decimal space-y-0.5 pl-5 text-[13px] text-fg" data-testid="signing-text">
          {read.clauses.filter((c) => c.state !== "dropped").map((c) => <li key={c.id}>{c.text}</li>)}
        </ol>
        {ownsAny ? (
          <div className="flex flex-wrap gap-2">
            <Button type="button" disabled={pending} onClick={() => onSign(read.contract_hash)}>
              Sign version {page.contract ? String(page.contract.version) : "1"}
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
        {ownsAny && (
          <Button type="button" variant="outline" disabled={pending} onClick={() => setBox(box === "change" ? null : "change")}>
            {inForce ? "Ask for a change" : "Start a contract"}
          </Button>
        )}
        {box === "change" && noteBox("Contract text", onAskChange)}
        {error && <p role="alert" className="text-[13px] text-red-500">{error}</p>}
      </section>
    );
  }
  return null;
}
