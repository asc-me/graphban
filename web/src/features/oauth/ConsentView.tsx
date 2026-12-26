import * as React from "react";
import { useLocation } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { messageFor } from "@/features/auth/LoginPage";
import type { OAuthAccess, OAuthAuthorizeRequest } from "@/lib/api";
import { useOAuthConsent, useOAuthDecision } from "@/lib/queries";

/** The client's authorization request, read from the web address it sent the person to. */
export function readAuthorizeRequest(search: string): OAuthAuthorizeRequest {
  const q = new URLSearchParams(search);
  return {
    client_id: q.get("client_id") ?? "",
    redirect_uri: q.get("redirect_uri") ?? "",
    response_type: q.get("response_type") ?? "code",
    scope: q.get("scope") ?? "",
    state: q.get("state"),
    code_challenge: q.get("code_challenge"),
    code_challenge_method: q.get("code_challenge_method"),
    resource: q.get("resource"),
  };
}

/** Where the browser goes after a decision. A seam so tests can watch it. */
export const leave = { to: (url: string) => window.location.assign(url) };

/**
 * Is this page inside a frame? A `top` that cannot be compared counts as framed: the answer
 * that shows no button is the safe one.
 */
export function isFramed(win: { top: unknown; self: unknown } = window): boolean {
  try {
    return win.top !== win.self;
  } catch {
    return true;
  }
}

/** A seam so tests can put the page in a frame; jsdom's `window.top` cannot be replaced. */
export const frame = { inside: () => isFramed() };

/**
 * Approve an MCP client (GRPH-3070, P148 Approval). The signed-in person sees the client's
 * name — said plainly to be the client's own, unverified — the address it returns to and
 * what it asks for, then picks one project and read-only (the starting choice) or read and
 * write. Write is offered only on projects the person can write to; the server refuses it
 * anywhere else too.
 *
 * Inside a frame it shows no approve or decline control and asks nothing of the server. The
 * server already serves this address with `frame-ancestors 'none'`, but that header rides on
 * the document: a framed page of the app that navigates here on the client loads no new
 * document and gets no new header. This guard does not depend on the address.
 */
export function ConsentView() {
  return frame.inside() ? <FramedNotice /> : <ConsentForm />;
}

function FramedNotice() {
  const here = typeof window === "undefined" ? "" : window.location.href;
  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <div className="w-full max-w-md rounded-[16px] border border-line bg-surface-3/70 p-6">
        <h1 className="mb-3 text-[16px] font-semibold">Connect an MCP client</h1>
        <p className="mb-3 text-body text-st-blocked" role="alert">
          This page must be opened in its own window. It is shown inside another page here, so
          it cannot approve or decline anything.
        </p>
        <a href={here} target="_blank" rel="noreferrer" className="text-body text-accent hover:underline">
          Open it in its own window
        </a>
      </div>
    </div>
  );
}

function ConsentForm() {
  const { search } = useLocation();
  const req = React.useMemo(() => readAuthorizeRequest(search), [search]);
  const consent = useOAuthConsent(req);
  const decide = useOAuthDecision(req);
  const [projectId, setProjectId] = React.useState("");
  const [access, setAccess] = React.useState<OAuthAccess>("read");
  const [error, setError] = React.useState("");

  const data = consent.data;
  React.useEffect(() => {
    if (data && !projectId && data.projects.length) setProjectId(data.projects[0].id);
  }, [data, projectId]);
  const project = data?.projects.find((p) => p.id === projectId);
  const canWrite = !!data?.write_offered && !!project?.can_write;
  React.useEffect(() => {
    if (!canWrite && access === "write") setAccess("read");
  }, [canWrite, access]);

  async function onApprove() {
    setError("");
    try {
      const r = await decide.approve.mutateAsync({ projectId, access });
      leave.to(r.redirect_to);
    } catch (err) {
      setError(messageFor(err, "Could not approve this client."));
    }
  }

  async function onDeny() {
    setError("");
    try {
      const r = await decide.deny.mutateAsync();
      leave.to(r.redirect_to);
    } catch (err) {
      setError(messageFor(err, "Could not decline this client."));
    }
  }

  const busy = decide.approve.isPending || decide.deny.isPending;

  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <div className="w-full max-w-md rounded-[16px] border border-line bg-surface-3/70 p-6">
        <h1 className="mb-3 text-[16px] font-semibold">Connect an MCP client</h1>
        {consent.isLoading && <p className="text-body text-muted">Reading the request…</p>}
        {consent.isError && (
          <p className="text-[12px] text-st-blocked" role="alert">
            {messageFor(consent.error, "This sign-in request cannot be approved.")}
          </p>
        )}
        {data && (
          <>
            <dl className="mb-4 space-y-2 text-body">
              <div>
                <dt className="text-[12px] text-muted">Client</dt>
                <dd className="font-medium" data-testid="client-name">{data.client_name}</dd>
                <dd className="text-[12px] text-muted" data-testid="client-name-note">
                  {data.client_name_note}
                </dd>
              </div>
              <div>
                <dt className="text-[12px] text-muted">Returns to</dt>
                <dd className="break-all font-mono text-[12px]" data-testid="redirect-uri">
                  {data.redirect_uri}
                </dd>
              </div>
              <div>
                <dt className="text-[12px] text-muted">Asks for</dt>
                <dd data-testid="scopes">
                  {data.scopes_requested.length ? data.scopes_requested.join(", ") : "nothing named"}
                </dd>
              </div>
            </dl>

            {data.projects.length === 0 ? (
              <p className="mb-4 text-[12px] text-st-blocked" role="alert">
                You are not a member of any project, so there is nothing to connect this client to.
              </p>
            ) : (
              <>
                <label className="mb-1 block text-[12px] text-muted" htmlFor="oauth-project">
                  Project
                </label>
                <select
                  id="oauth-project"
                  className="mb-4 w-full rounded-md border border-control bg-surface-2 p-1.5 text-body focus:border-control-hover focus:outline-none"
                  value={projectId}
                  onChange={(e) => setProjectId(e.target.value)}
                >
                  {data.projects.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                      {p.can_write ? "" : " (read-only for you)"}
                    </option>
                  ))}
                </select>

                <fieldset className="mb-4">
                  <legend className="mb-1 text-[12px] text-muted">Access</legend>
                  <label className="flex items-center gap-2 text-body">
                    <input
                      type="radio"
                      name="oauth-access"
                      value="read"
                      checked={access === "read"}
                      onChange={() => setAccess("read")}
                    />
                    Read-only
                  </label>
                  {canWrite && (
                    <label className="flex items-center gap-2 text-body">
                      <input
                        type="radio"
                        name="oauth-access"
                        value="write"
                        checked={access === "write"}
                        onChange={() => setAccess("write")}
                      />
                      Read and write
                    </label>
                  )}
                </fieldset>
              </>
            )}

            {error && (
              <p className="mb-4 text-[12px] text-st-blocked" role="alert">
                {error}
              </p>
            )}
            <div className="flex gap-2">
              <Button
                className="flex-1"
                disabled={busy || !projectId}
                onClick={onApprove}
              >
                Approve
              </Button>
              <Button className="flex-1" variant="ghost" disabled={busy} onClick={onDeny}>
                Decline
              </Button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
