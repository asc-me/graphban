import { useMutation, useQuery } from "@tanstack/react-query";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input, Textarea } from "@/components/ui/input";
import { api, type UpstreamComponent } from "@/lib/api";
import { cn } from "@/lib/cn";

const TYPES = [
  { key: "bug", label: "Bug" },
  { key: "feature", label: "Feature" },
  { key: "enhancement", label: "Enhancement" },
  { key: "feedback", label: "Feedback" },
] as const;

// What the report is about. No default: the sender picks one, and the dialog cannot be
// sent until they do (GRPH-P87, Maintainer intake).
const COMPONENTS: { key: UpstreamComponent; label: string }[] = [
  { key: "grph", label: "Graphban" },
  { key: "gbc", label: "Graphban Control" },
  { key: "gbr", label: "Rules pack" },
];

/**
 * "Report an issue with Graphban" — the in-app, user-initiated side of the upstream
 * feedback channel. Forwards a bug/idea about the tool itself to the maintainer's intake,
 * showing where it goes (transparency — never silent).
 */
export function ReportIssueDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  const { data: cfg } = useQuery({
    queryKey: ["upstream-config"],
    queryFn: () => api.upstreamConfig(),
    enabled: open,
  });
  const [component, setComponent] = React.useState<UpstreamComponent | null>(null);
  const [type, setType] = React.useState<string>("bug");
  const [title, setTitle] = React.useState("");
  const [detail, setDetail] = React.useState("");
  const [done, setDone] = React.useState<{ request_id: string | null } | null>(null);

  const submit = useMutation({
    mutationFn: (c: UpstreamComponent) =>
      api.upstreamReport({ component: c, type, title: title.trim(), detail: detail.trim() }),
    onSuccess: (r) => setDone({ request_id: r.request_id }),
  });

  function close(o: boolean) {
    onOpenChange(o);
    if (!o) {
      setTitle("");
      setDetail("");
      setType("bug");
      setComponent(null);
      setDone(null);
      submit.reset();
    }
  }

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Report an issue with Graphban</DialogTitle>
          <DialogDescription>A bug or idea about Graphban itself — not your project's work.</DialogDescription>
        </DialogHeader>

        {done ? (
          <div className="space-y-3">
            <div className="rounded-[11px] border border-accent/40 bg-[rgba(198,242,78,0.06)] p-3 text-body text-fg-2">
              Thanks — your report was sent{done.request_id ? ` (${done.request_id})` : ""}.
            </div>
            <div className="flex justify-end">
              <Button size="sm" onClick={() => close(false)}>Done</Button>
            </div>
          </div>
        ) : cfg && !cfg.enabled ? (
          <p className="text-body text-muted">Upstream reporting is turned off on this deployment.</p>
        ) : (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (component && title.trim() && !submit.isPending) submit.mutate(component);
            }}
            className="space-y-3"
          >
            <div role="radiogroup" aria-label="Component" className="flex flex-wrap items-center gap-1.5">
              <span className="text-small text-faint">About</span>
              {COMPONENTS.map((c) => (
                <button
                  key={c.key}
                  type="button"
                  role="radio"
                  aria-checked={component === c.key}
                  onClick={() => setComponent(c.key)}
                  className={cn(
                    "rounded-lg border px-2.5 py-1 text-[11.5px] transition-colors",
                    component === c.key
                      ? "border-accent/50 bg-surface-2 text-fg"
                      : "border-control bg-surface-2 text-muted hover:text-fg-2",
                  )}
                >
                  {c.label}
                </button>
              ))}
            </div>
            <div className="flex flex-wrap gap-1.5">
              {TYPES.map((t) => (
                <button
                  key={t.key}
                  type="button"
                  onClick={() => setType(t.key)}
                  className={cn(
                    "rounded-lg border px-2.5 py-1 text-[11.5px] transition-colors",
                    type === t.key
                      ? "border-accent/50 bg-surface-2 text-fg"
                      : "border-control bg-surface-2 text-muted hover:text-fg-2",
                  )}
                >
                  {t.label}
                </button>
              ))}
            </div>
            <Input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Short summary" autoFocus />
            <Textarea
              rows={4}
              value={detail}
              onChange={(e) => setDetail(e.target.value)}
              placeholder="What happened, or what you'd want. Include repro steps for a bug."
            />
            {submit.isError && (
              <p className="text-[11.5px] text-st-blocked">Couldn't send — the upstream intake may be unreachable.</p>
            )}
            <div className="flex items-center justify-between gap-2">
              <span className="text-small text-faint">
                {!component ? (
                  "Pick what this is about to send"
                ) : cfg?.target ? (
                  <>Sends to <span className="font-mono text-muted">{cfg.target}</span></>
                ) : (
                  "Sends to the Graphban maintainers"
                )}
              </span>
              <Button size="sm" type="submit" disabled={!component || !title.trim() || submit.isPending}>
                {submit.isPending ? "Sending…" : "Send report"}
              </Button>
            </div>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
