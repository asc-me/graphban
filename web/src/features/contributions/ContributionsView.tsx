import { useState } from "react";
import { Link } from "react-router-dom";

import { useProjectCtx } from "@/features/ProjectContext";
import {
  hasSendingRepository,
  useContributionReady,
  useContributionRequests,
  useContributions,
  useCreateContributionRequest,
  useSendContributionRequest,
} from "@/lib/queries";
import type {
  ContributionReadyGroup,
  ContributionReadyItem,
  ContributionRequest,
} from "@/lib/types";

/** What is ready to send to a target: finished tickets still `not_sent`, grouped by PRD or
 * line (GRPH-3565, P170). A person picks some and the watcher prepares the branch and
 * preview (GRPH-3566); a ticket that is not done, already sent, or building in an `own` or
 * `follow` repository is not here — the server decides. */
function GroupHeading({ group }: { group: ContributionReadyGroup }) {
  if (!group.id) return <>{group.title}</>;
  return (
    <>
      <span className="font-mono">{group.id}</span>
      {": "}
      {group.title}
    </>
  );
}

function RequestCard({
  request,
  onSend,
  sending,
}: {
  request: ContributionRequest;
  onSend: (request: ContributionRequest) => void;
  sending: boolean;
}) {
  const preview = request.preview;
  return (
    <section
      data-testid={`contribution-request-${request.id}`}
      className="rounded border p-4"
    >
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-base font-medium">
          {preview
            ? preview.title
            : request.status === "failed"
              ? "Contribution could not be prepared"
              : "Contribution requested"}
        </h2>
        <span className="font-mono text-xs text-muted">{request.repo}</span>
      </div>
      {request.status === "failed" ? (
        <p
          data-testid={`contribution-request-${request.id}-failed`}
          className="text-sm text-red-600"
        >
          {request.failure_reason || "The watcher could not prepare this branch."}
        </p>
      ) : !preview ? (
        <p data-testid={`contribution-request-${request.id}-waiting`} className="text-sm text-muted">
          Waiting for the watcher to prepare this branch.
        </p>
      ) : (
        <>
          {preview.description && (
            <p className="whitespace-pre-wrap break-words text-sm">{preview.description}</p>
          )}
          <div className="mt-3">
            <h3 className="text-sm font-medium">Files changed</h3>
            <ul
              data-testid={`contribution-preview-files-${request.id}`}
              className="mt-1 space-y-1"
            >
              {preview.files.map((file) => (
                <li key={file.path} className="break-words font-mono text-xs">
                  {file.path}{" "}
                  <span className="text-muted">
                    +{file.additions} -{file.deletions}
                  </span>
                </li>
              ))}
            </ul>
            <p data-testid={`contribution-preview-size-${request.id}`} className="mt-2 text-sm">
              {preview.size} changed {preview.size === 1 ? "line" : "lines"}
            </p>
          </div>
          <p className="mt-2 font-mono text-xs text-muted">{preview.branch}</p>
          <p
            data-testid={`contribution-preview-target-repo-${request.id}`}
            className="mt-1 text-xs text-muted"
          >
            Target repository:{" "}
            <span className="font-mono">
              {preview.target_repo || request.target_repo || ""}
            </span>
          </p>
          <p
            data-testid={`contribution-preview-target-${request.id}`}
            className="mt-1 text-xs text-muted"
          >
            Target branch:{" "}
            <span className="font-mono">
              {preview.target_branch || request.target_branch || ""}
            </span>
          </p>
          {request.status === "prepared" && !request.approved && request.approval && request.target_problem && (
            <p
              role="alert"
              data-testid={`contribution-target-changed-${request.id}`}
              className="mt-3 text-sm text-red-600"
            >
              {request.target_problem}
            </p>
          )}
          {request.status === "prepared" &&
            !request.approved &&
            !(request.approval && request.target_problem) && (
            <button
              type="button"
              data-testid={`send-contribution-${request.id}`}
              className="mt-3 rounded border px-3 py-1 text-sm disabled:opacity-50"
              disabled={sending}
              onClick={() => onSend(request)}
            >
              {sending ? "Sending…" : "Send to target"}
            </button>
          )}
          {request.status === "prepared" && request.approved && request.opening_problem && (
            <p
              role="alert"
              data-testid={`contribution-opening-problem-${request.id}`}
              className="mt-3 text-sm text-red-600"
            >
              {request.opening_problem}
            </p>
          )}
          {request.status === "prepared" && request.approved && !request.opening_problem && (
            <p
              data-testid={`contribution-sent-${request.id}`}
              className="mt-3 text-sm text-muted"
            >
              Sent to the watcher; waiting for the target pull request.
            </p>
          )}
        </>
      )}
      {request.status === "opened" && request.pr_url && (
        <p data-testid={`contribution-opened-${request.id}`} className="mt-3 text-sm">
          Opened as{" "}
          <a className="text-accent underline" href={request.pr_url} target="_blank" rel="noreferrer">
            pull request #{request.pr_number ?? ""}
          </a>
        </p>
      )}
      {request.dependencies.length > 0 && (
        <div
          data-testid={`contribution-preview-dependencies-${request.id}`}
          className="mt-3 text-sm"
        >
          <span className="font-medium">Needs unpicked tickets: </span>
          {request.dependencies.map((dep, index) => (
            <span key={dep.id} className="break-words">
              {index > 0 ? ", " : ""}
              <span className="font-mono">{dep.id}</span> {dep.title}
            </span>
          ))}
        </div>
      )}
    </section>
  );
}

function contributionError(exc: unknown): string {
  const raw = exc instanceof Error ? exc.message : String(exc);
  try {
    const parsed = JSON.parse(raw) as { detail?: unknown };
    if (typeof parsed.detail === "string" && parsed.detail) return parsed.detail;
  } catch {
    // Plain text or a network error; show it as it is.
  }
  return raw;
}

export function ContributionsView() {
  const { activeId } = useProjectCtx();
  const { data, isLoading, error } = useContributionReady(activeId);
  const contributionsQ = useContributions(activeId);
  const requestsQ = useContributionRequests(activeId);
  const createRequest = useCreateContributionRequest(activeId);
  const sendRequest = useSendContributionRequest(activeId);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [actionError, setActionError] = useState<string | null>(null);
  const [sendingId, setSendingId] = useState<string | null>(null);

  const sendsAnywhere = contributionsQ.isSuccess
    && hasSendingRepository(contributionsQ.data?.contributions);
  const groups = data?.groups ?? [];
  const requests = requestsQ.data?.requests ?? [];
  const itemsById = new Map<string, ContributionReadyItem>();
  for (const group of groups) {
    for (const item of group.items) itemsById.set(item.id, item);
  }

  const toggle = (id: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const prepare = async () => {
    setActionError(null);
    const byRepo = new Map<string, string[]>();
    for (const id of selected) {
      const item = itemsById.get(id);
      if (!item) continue;
      const list = byRepo.get(item.repo) ?? [];
      list.push(id);
      byRepo.set(item.repo, list);
    }
    try {
      for (const [repo, items] of byRepo) {
        await createRequest.mutateAsync({ repo, items });
      }
      setSelected(new Set());
    } catch (exc) {
      setActionError((exc as Error).message);
    }
  };

  const send = async (request: ContributionRequest) => {
    const commit = request.preview?.commit;
    const previewId = request.preview?.preview_id;
    if (!commit || !previewId) return;
    setActionError(null);
    setSendingId(request.id);
    try {
      await sendRequest.mutateAsync({
        contributionId: request.id,
        repo: request.repo,
        commit,
        previewId,
      });
    } catch (exc) {
      const status = (exc as { status?: number } | null)?.status;
      if (status === 409) {
        await requestsQ.refetch();
        setActionError(contributionError(exc) || "the preview changed; check it again");
      } else {
        setActionError(contributionError(exc));
      }
    } finally {
      setSendingId(null);
    }
  };

  return (
    <div className="p-6 max-w-4xl">
      <div className="mb-4">
        <h1 className="text-lg font-semibold">Contributions</h1>
        <p className="text-sm text-muted">
          Finished tickets that have not been sent to a target yet.
        </p>
      </div>
      {actionError && (
        <p role="alert" className="mb-4 text-sm text-red-600">
          {actionError}
        </p>
      )}
      {isLoading ? (
        <p>Loading…</p>
      ) : error ? (
        <p role="alert">Could not load contributions: {(error as Error).message}</p>
      ) : groups.length === 0 ? (
        <p data-testid="contributions-empty" className="text-muted">
          {contributionsQ.isSuccess && !sendsAnywhere
            ? "No repository in this project sends work to another one."
            : "Nothing is ready to send."}
        </p>
      ) : (
        <div className="space-y-6">
          {groups.map((group) => (
            <section
              key={`${group.kind}-${group.id ?? "none"}`}
              data-testid={`contribution-group-${group.id ?? "none"}`}
              className="mb-6"
            >
              <h2 className="text-base font-medium">
                <GroupHeading group={group} />
              </h2>
              <ul className="mt-2 space-y-1">
                {group.items.map((item) => (
                  <li
                    key={item.id}
                    data-testid={`contribution-item-${item.id}`}
                    className="break-words"
                  >
                    <input
                      type="checkbox"
                      className="mr-2"
                      aria-label={`Select ${item.id}`}
                      data-testid={`contribution-select-${item.id}`}
                      checked={selected.has(item.id)}
                      onChange={() => toggle(item.id)}
                    />
                    <Link
                      to={`/tracker?select=${encodeURIComponent(item.id)}`}
                      className="font-mono text-sm text-accent underline"
                    >
                      {item.id}
                    </Link>{" "}
                    <span>{item.title}</span>
                  </li>
                ))}
              </ul>
            </section>
          ))}
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              data-testid="prepare-contribution"
              className="rounded border px-3 py-1 text-sm disabled:opacity-50"
              disabled={selected.size === 0 || createRequest.isPending}
              onClick={() => void prepare()}
            >
              {createRequest.isPending ? "Preparing…" : "Prepare contribution"}
            </button>
          </div>
        </div>
      )}
      {requests.length > 0 && (
        <div className="mt-8 space-y-4">
          <h2 className="text-base font-medium">Prepared contributions</h2>
          {requests.map((request) => (
            <RequestCard
              key={request.id}
              request={request}
              onSend={(picked) => void send(picked)}
              sending={sendingId === request.id}
            />
          ))}
        </div>
      )}
    </div>
  );
}
