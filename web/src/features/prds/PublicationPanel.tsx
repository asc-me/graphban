import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { PublicationFact, PublishDestination, PublishResult, SyncStorageStatus } from "@/lib/api";
import { useSaveDestination, useSetPublishing } from "@/lib/queries";

/** Each last-result word, readable from its words alone. Only the failures are red. A failure
 * names its reason; `not_run` and `nothing_earned` are absences, not a published record. */
export const PUBLISH_RESULT_META: Record<PublishResult, { label: string; failure: boolean }> = {
  not_run: { label: "not run — no push has finished on this box", failure: false },
  nothing_earned: { label: "nothing earned — nothing was committed; this is not a published empty policy", failure: false },
  already_published: { label: "already published — the remote already holds this tree", failure: false },
  published: { label: "published", failure: false },
  remote_changed: { label: "remote changed — the push stopped", failure: true },
  version_differs: { label: "version differs — the push stopped", failure: true },
  no_credential: { label: "no credential — the credential file could not be read; no fetch ran", failure: true },
  rejected: { label: "rejected — the remote refused authentication", failure: true },
  rules_unknown: { label: "rules unknown — the rule pull failed; specs wait until a pull succeeds", failure: true },
  render_failed: { label: "render failed — nothing was pushed", failure: true },
  unknown: { label: "unknown — the fetch failed after the credential was read", failure: true },
};

function resultMeta(word: string) {
  return PUBLISH_RESULT_META[word as PublishResult] ?? { label: word, failure: true };
}

const FIELD_NAME: Record<string, string> = { url: "URL", path: "path", branch: "branch" };

interface Props {
  projectId: string;
  data: SyncStorageStatus | undefined;
  isLoading: boolean;
  isError: boolean;
}

/** Publication, a panel on Specs beside the folder facts (GRPH-1765, GRPH-P90). Four facts:
 * destination, publishing, credential, last result. The folder and the repo are different
 * facts: a folder conflict is resolved in Sync storage; this panel offers no take-file or
 * take-ledger, and its one control — the publishing switch — never writes a body. */
export function PublicationPanel({ projectId, data, isLoading, isError }: Props) {
  const saveDestination = useSaveDestination(projectId);
  const setPublishing = useSetPublishing();
  const pub = data?.publication;
  const destination = pub?.destination ?? data?.destination;

  return (
    <section
      aria-labelledby="publication-title"
      className="mx-4 mb-4 rounded-[12px] border border-line-2 bg-surface-2 p-4"
    >
      <h2 id="publication-title" className="text-[13.5px] font-medium text-fg">
        Publication
      </h2>
      <p className="mt-2 text-small text-muted">
        The git repo publishes what the ledger has already earned. It is not the spec: a draft can sit in the folder
        and not in the repo. A failed publish leaves every ledger row as it was.
      </p>

      {isLoading ? (
        <p className="mt-3 text-small text-faint">Reading publication…</p>
      ) : isError || !data ? (
        <p className="mt-3 text-small text-faint">Publication was not read. The documents above are unaffected.</p>
      ) : (
        <>
          <dl className="mt-3 grid gap-3">
            <DestinationFact
              destination={destination}
              saving={saveDestination.isPending}
              onSave={(path, branch) => saveDestination.mutateAsync({ path, branch })}
            />
            <PublishingFact
              pub={pub}
              fallbackOn={destination?.publishing}
              pending={setPublishing.isPending}
              onToggle={(on) => setPublishing.mutate(on)}
            />
            <CredentialFact pub={pub} />
            <LastResultFact pub={pub} />
          </dl>
          {saveDestination.isError && (
            <p className="mt-2 text-small text-danger" role="alert">
              Destination not saved: {(saveDestination.error as Error).message}
            </p>
          )}
          {setPublishing.isError && (
            <p className="mt-2 text-small text-danger" role="alert">
              Publishing not changed: {(setPublishing.error as Error).message}
            </p>
          )}
        </>
      )}
    </section>
  );
}

function PublishingFact({
  pub,
  fallbackOn,
  pending,
  onToggle,
}: {
  pub: PublicationFact | undefined;
  fallbackOn: boolean | undefined;
  pending: boolean;
  onToggle: (on: boolean) => void;
}) {
  const on = pub ? pub.publishing.on : fallbackOn;
  return (
    <div data-testid="fact-publishing">
      <dt className="text-small font-medium text-fg-2">Publishing</dt>
      <dd className="mt-0.5 text-small">
        {on == null ? (
          <span className="text-faint">Publishing was not reported.</span>
        ) : (
          <span className="text-fg-2">{on ? "Publishing is on." : "Publishing is off."}</span>
        )}
        <span className="block text-faint">
          {pub?.publishing.linked
            ? "Only the box admin can change this. The org names the destination; it cannot turn publishing on for this box."
            : "Only the box admin can change this."}
        </span>
        {pub?.publishing.can_change && (
          <Button
            className="mt-2"
            size="sm"
            variant="outline"
            disabled={pending}
            onClick={() => onToggle(!pub.publishing.on)}
          >
            {pub.publishing.on ? "Turn publishing off" : "Turn publishing on"}
          </Button>
        )}
      </dd>
    </div>
  );
}

function CredentialFact({ pub }: { pub: PublicationFact | undefined }) {
  return (
    <div data-testid="fact-credential">
      <dt className="text-small font-medium text-fg-2">Credential</dt>
      <dd className="mt-0.5 text-small">
        {!pub ? (
          <span className="text-faint">Credential was not reported.</span>
        ) : pub.credential.set ? (
          <>
            <span className="text-fg-2">set</span>
            {pub.credential.mode === "git" && <span className="text-faint"> · the box's own git credential</span>}
            {pub.credential.path && (
              <span className="block font-mono text-meta text-faint">{pub.credential.path}</span>
            )}
          </>
        ) : (
          <span className="text-fg-2">not set</span>
        )}
      </dd>
    </div>
  );
}

function LastResultFact({ pub }: { pub: PublicationFact | undefined }) {
  if (!pub) {
    return (
      <div data-testid="fact-last-result">
        <dt className="text-small font-medium text-fg-2">Last result</dt>
        <dd className="mt-0.5 text-small text-faint">Last result was not reported.</dd>
      </div>
    );
  }
  const { last, last_published: commit } = pub;
  const meta = resultMeta(last.result);
  const justPublished = last.result === "published" || last.result === "already_published";
  return (
    <div data-testid="fact-last-result">
      <dt className="text-small font-medium text-fg-2">Last result</dt>
      <dd className="mt-0.5 text-small">
        <span className={meta.failure ? "text-danger" : "text-fg-2"} data-result={last.result}>
          {meta.label}
        </span>
        {last.reason && (
          <span className={meta.failure ? "block text-danger" : "block text-faint"}>Reason: {last.reason}</span>
        )}
        {last.at && <span className="block text-faint">At {new Date(last.at).toLocaleString()}</span>}
        {commit ? (
          <span className="block text-muted" data-testid="last-commit">
            {justPublished ? "Commit" : "Last published commit"}{" "}
            <span className="font-mono text-meta">{commit.commit}</span> on{" "}
            <span className="font-mono text-meta">{commit.remote}</span> ·{" "}
            <span className="font-mono text-meta">{commit.branch}</span>
            {last.result === "rules_unknown" && " — its rules/decisions.json stays as published"}
          </span>
        ) : (
          <span className="block text-faint">No commit has been published from this box.</span>
        )}
      </dd>
    </div>
  );
}

function DestinationFact({
  destination,
  saving,
  onSave,
}: {
  destination: PublishDestination | undefined;
  saving: boolean;
  onSave: (path: string, branch: string) => Promise<unknown>;
}) {
  const [path, setPath] = React.useState(destination?.path ?? "");
  const [branch, setBranch] = React.useState(destination?.branch ?? "");

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    try {
      await onSave(path.trim(), branch.trim());
    } catch {
      // The panel shows the refusal; keep what was typed.
    }
  }

  return (
    <div data-testid="fact-destination">
      <dt className="text-small font-medium text-fg-2">Destination</dt>
      <dd className="mt-0.5 text-small">
        {destination == null ? (
          <span className="text-faint">Destination was not reported.</span>
        ) : (
          <>
            {destination.state === "unconfigured" ? (
              <span className="text-fg-2">
                unconfigured
                {destination.missing ? ` — the ${FIELD_NAME[destination.missing] ?? destination.missing} is empty` : ""}.
                {" "}No commit is attempted until both a destination and a branch are set.
              </span>
            ) : destination.source === "org" ? (
              <span className="font-mono text-meta text-fg-2">
                {destination.url} · {destination.branch}
              </span>
            ) : (
              <span className="font-mono text-meta text-fg-2">
                {destination.path} · {destination.branch}
              </span>
            )}
            {destination.source === "org" && (
              <span className="block text-faint">From the org. The org admin owns this destination.</span>
            )}
            {destination.previous?.url ? (
              <span className="block text-faint">
                Previous destination, not used: {destination.previous.url}
                {destination.previous.branch ? ` · ${destination.previous.branch}` : ""}
              </span>
            ) : destination.previous?.path ? (
              <span className="block text-faint">Previous path, not used: {destination.previous.path}</span>
            ) : null}
            {destination.pull.state === "unknown" && (
              <span className="block text-danger" role="status">
                Pull unknown: {destination.pull.reason}
              </span>
            )}
            {destination.pull.state === "refused" && (
              <span className="block text-danger" role="status">
                Pull refused: {destination.pull.reason}
              </span>
            )}
            {destination.code_remote_match.checked && destination.code_remote_match.projects.length > 0 && (
              <span className="block text-muted">
                Matches the code remote of {destination.code_remote_match.projects.map((p) => p.project_id).join(", ")}.
              </span>
            )}
            {destination.editable ? (
              <form onSubmit={submit} className="mt-2 flex flex-wrap gap-2">
                <Input
                  aria-label="Destination path"
                  value={path}
                  placeholder="Absolute path on this box"
                  onChange={(e) => setPath(e.target.value)}
                />
                <Input
                  aria-label="Destination branch"
                  value={branch}
                  placeholder="Branch"
                  onChange={(e) => setBranch(e.target.value)}
                />
                <Button type="submit" size="sm" disabled={saving}>
                  Save destination
                </Button>
              </form>
            ) : null}
          </>
        )}
      </dd>
    </div>
  );
}
