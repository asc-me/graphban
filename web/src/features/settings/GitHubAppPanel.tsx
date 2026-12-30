/**
 * This box → GitHub: the org's own GitHub App (GRPH-2631, PRD-134).
 *
 * Four rules this page holds:
 * - the App is created in the OPERATOR's org, by GitHub, from a manifest this box prepared.
 *   The box never holds a key someone else owns, and it never shows the key it does hold;
 * - the permissions listed are the ones the manifest asked for, read from the server, so the
 *   page cannot claim a narrower App than the one it created;
 * - "Can't tell" is not "Not installed". A repository GitHub could not be asked about and one
 *   GitHub said no about lead a person to different acts, so they are different answers;
 * - an API error is an error, never an empty repository list.
 */
import * as React from "react";

import { BoxAdminOnly, isBoxAdminRefusal } from "@/features/settings/BoxAdminOnly";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import {
  useGitHubApp,
  useGitHubAppCheckReach,
  useGitHubAppDisconnect,
  useGitHubAppManifest,
  useGitHubAppRotateKey,
} from "@/lib/queries";
import type { GitHubAppManifest, GitHubAppProject, GitHubAppView } from "@/lib/api";
import { useSearchParams } from "react-router-dom";

const REACH_LABEL: Record<GitHubAppProject["state"], string> = {
  reachable: "Reaches it",
  not_installed: "Not installed",
  unknown: "Can't tell",
  no_repository: "No repository",
  not_github: "Not GitHub",
};

const PERMISSION_LABEL: Record<string, string> = {
  contents: "Contents",
  pull_requests: "Pull requests",
  checks: "Checks",
  actions: "Actions",
  metadata: "Metadata",
};

export function permissionLine(key: string, level: string): string {
  const name = PERMISSION_LABEL[key] ?? key;
  return level === "write" ? `${name} — read and write` : `${name} — read`;
}

export function GitHubAppPanel() {
  const { data, error, isLoading, refetch } = useGitHubApp();
  if (isLoading) return <p className="text-[13px] text-muted">Loading GitHub settings…</p>;
  if (isBoxAdminRefusal(error)) return <BoxAdminOnly />;
  if (error || !data) {
    return (
      <div role="alert" className="max-w-2xl space-y-2">
        <p className="text-lead font-semibold">Couldn't load the GitHub settings</p>
        <p className="text-[13px] text-fg-2">{error instanceof Error ? error.message : "Unknown error"}</p>
        <Button onClick={() => refetch()}>Try again</Button>
      </div>
    );
  }
  return <GitHubAppBody data={data} />;
}

function GitHubAppBody({ data }: { data: GitHubAppView }) {
  const [params] = useSearchParams();
  const outcome = params.get("app");
  const reason = params.get("reason") ?? "";
  return (
    <div className="max-w-2xl space-y-6">
      {outcome === "connected" ? (
        <p data-testid="app-connected" className="text-[13px] text-fg-2">
          The App is connected. Install it on the repositories below, then check reach.
        </p>
      ) : null}
      {outcome === "refused" ? (
        <div role="alert" data-testid="app-refused" className="space-y-1">
          <p className="text-lead font-semibold">GitHub did not create the App</p>
          <p className="text-[13px] text-fg-2">{reason || "The flow was refused."}</p>
        </div>
      ) : null}
      {data.state === "connected" && data.app ? <Connected data={data} /> : <CreateFlow data={data} />}
      <Reach data={data} />
    </div>
  );
}

function Permissions({ permissions }: { permissions: Record<string, string> }) {
  return (
    <ul data-testid="permissions" className="list-disc space-y-0.5 pl-5 text-[13px] text-fg-2">
      {Object.entries(permissions).map(([key, level]) => (
        <li key={key}>{permissionLine(key, level)}</li>
      ))}
    </ul>
  );
}

function CreateFlow({ data }: { data: GitHubAppView }) {
  const manifest = useGitHubAppManifest();
  const [org, setOrg] = React.useState(data.manifest?.org ?? "");
  const [name, setName] = React.useState("Graphban drains");
  const [prepared, setPrepared] = React.useState<GitHubAppManifest | null>(null);
  const formRef = React.useRef<HTMLFormElement>(null);

  // The manifest is a form POST to github.com, not a link: GitHub reads the `manifest` field
  // and creates the App in the operator's org. It runs once the prepared manifest is in the
  // form, which is the render after the API answered.
  React.useEffect(() => {
    if (prepared) formRef.current?.submit();
  }, [prepared]);

  // mutate, not mutateAsync: a refusal belongs to the mutation's error state, and an
  // awaited rejection here would escape the click handler as an unhandled rejection.
  const create = () => {
    manifest.mutate({ org: org.trim(), name: name.trim() }, { onSuccess: setPrepared });
  };
  const err = manifest.error as Error | null;

  return (
    <section aria-label="Create the App" className="space-y-2">
      <h2 className="text-lead font-semibold">Connect your org's GitHub App</h2>
      <p className="text-[13px] text-fg-2">
        Drains open PRs, read CI and merge as one person today, so every host shares that
        person's GitHub allowance. An App your org owns has its own. GitHub creates it in your
        org from a manifest this box prepares, and sends the key back here — the App belongs to
        you, not to Graphban.
      </p>
      <form
        ref={formRef}
        method="POST"
        action={prepared?.url ?? ""}
        data-testid="manifest-form"
        className="hidden"
      >
        <input type="hidden" name="manifest" value={prepared ? JSON.stringify(prepared.manifest) : ""} />
      </form>
      <div className="flex flex-col gap-2">
        <label className="text-[13px] text-fg-2" htmlFor="gh-org">GitHub organization</label>
        <Input id="gh-org" value={org} onChange={(e) => setOrg(e.target.value)} placeholder="acme" />
        <label className="text-[13px] text-fg-2" htmlFor="gh-name">App name</label>
        <Input id="gh-name" value={name} onChange={(e) => setName(e.target.value)} />
      </div>
      <p className="text-[13px] text-fg-2">It will ask for exactly these permissions:</p>
      <Permissions permissions={data.permissions} />
      <Button onClick={create} disabled={!org.trim() || !name.trim() || manifest.isPending}>
        Create the App on GitHub
      </Button>
      {data.state === "pending" ? (
        <p className="text-[12px] text-muted" data-testid="flow-pending">
          A flow is already open for {data.manifest?.org}. Finish it on GitHub, or start another.
        </p>
      ) : null}
      {err ? <p role="alert" className="text-[13px] text-danger">{err.message}</p> : null}
    </section>
  );
}

function Connected({ data }: { data: GitHubAppView }) {
  const app = data.app!;
  const rotate = useGitHubAppRotateKey();
  const disconnect = useGitHubAppDisconnect();
  const [pem, setPem] = React.useState("");
  const err = (rotate.error ?? disconnect.error) as Error | null;
  return (
    <section aria-label="The connected App" className="space-y-2">
      <h2 className="text-lead font-semibold">{app.name || app.slug}</h2>
      <p className="text-[13px] text-fg-2">
        Owned by <code className="font-mono">{app.owner}</code> · App id{" "}
        <code className="font-mono">{app.app_id}</code>
      </p>
      {app.html_url ? (
        <a className="text-[13px] underline" href={app.html_url} target="_blank" rel="noreferrer">
          Open the App on GitHub
        </a>
      ) : null}
      <div className="space-y-1">
        <p className="text-[13px] text-fg-2">Private key fingerprint</p>
        <code data-testid="key-fingerprint" className="block break-all font-mono text-[12px] text-fg">
          {app.key_fingerprint || "none stored"}
        </code>
        <p className="text-[12px] text-muted">
          The key itself stays on this box, encrypted. It is never shown here and no API returns it.
          {app.key_updated_at ? ` Last replaced ${new Date(app.key_updated_at).toLocaleString()}.` : ""}
        </p>
      </div>
      <Permissions permissions={data.permissions} />
      {app.install_url ? (
        <a className="text-[13px] underline" href={app.install_url} target="_blank" rel="noreferrer">
          Install the App on repositories
        </a>
      ) : null}

      <details className="space-y-2">
        <summary className="cursor-pointer text-[13px] font-semibold">Rotate the private key</summary>
        <p className="mt-2 text-[13px] text-fg-2">
          Generate a new private key on the App's GitHub page, then paste the whole file here.
          The App id does not change. Delete the old key on GitHub once this one is stored.
        </p>
        <Textarea
          aria-label="New private key"
          value={pem}
          onChange={(e) => setPem(e.target.value)}
          rows={5}
          placeholder="-----BEGIN RSA PRIVATE KEY-----"
        />
        <Button
          onClick={() => rotate.mutate(pem, { onSuccess: () => setPem("") })}
          disabled={!pem.trim() || rotate.isPending}
        >
          Store the new key
        </Button>
      </details>

      <Button variant="danger" size="sm" onClick={() => disconnect.mutate()} disabled={disconnect.isPending}>
        Disconnect the App from this box
      </Button>
      <p className="text-[12px] text-muted">
        Disconnecting forgets the key here. The App keeps existing in your org — deleting it there
        is your act on GitHub.
      </p>
      {err ? <p role="alert" className="text-[13px] text-danger">{err.message}</p> : null}
    </section>
  );
}

function Reach({ data }: { data: GitHubAppView }) {
  const check = useGitHubAppCheckReach();
  const err = check.error as Error | null;
  const connected = data.state === "connected";
  return (
    <section aria-label="Repositories" className="space-y-2">
      <div className="flex items-baseline justify-between">
        <h3 className="text-lead font-semibold">Repositories</h3>
        <span className="text-[12px] text-muted" data-testid="reach-checked">
          {data.reach_checked_at
            ? `Checked ${new Date(data.reach_checked_at).toLocaleString()}`
            : "Not checked yet"}
        </span>
      </div>
      <p className="text-[13px] text-fg-2">
        Each project's repository, and whether the App's installation reaches it. Install the App
        on the ones it does not.
      </p>
      <ul className="divide-y divide-line" data-testid="reach-list">
        {data.projects.map((p) => (
          <li key={p.project_id} className="flex items-start justify-between gap-3 py-1.5 text-[13px]">
            <span>
              <span className="font-mono text-small text-muted">{p.tag}</span> {p.name}
              <span className="block font-mono text-[12px] text-fg-2">
                {p.repository || "no repository recorded"}
              </span>
            </span>
            <span className="text-right">
              <span
                data-testid="reach-chip"
                data-state={p.state}
                className="rounded border border-line px-2 py-0.5 text-[12px]"
              >
                {REACH_LABEL[p.state]}
              </span>
              {p.detail ? <span className="block text-[12px] text-muted">{p.detail}</span> : null}
            </span>
          </li>
        ))}
      </ul>
      {data.projects.length === 0 ? (
        <p className="text-[13px] text-muted">No projects on this box yet.</p>
      ) : null}
      <Button onClick={() => check.mutate()} disabled={!connected || check.isPending}>
        Check reach
      </Button>
      {!connected ? (
        <p className="text-[12px] text-muted">Connect an App first — there is nothing to ask as.</p>
      ) : null}
      {data.reach_problem ? (
        <p role="alert" className="text-[13px] text-danger">{data.reach_problem}</p>
      ) : null}
      {err ? <p role="alert" className="text-[13px] text-danger">{err.message}</p> : null}
    </section>
  );
}
