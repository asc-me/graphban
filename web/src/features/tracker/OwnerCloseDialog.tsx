import * as React from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/cn";
import { errorDetail } from "@/lib/errors";
import { useItem, useItems, useOwnerClose, usePrds, useResolveItem } from "@/lib/queries";
import type { EvidenceReceipt, Item } from "@/lib/types";

/** Same markers as `items.is_pr_url`: an issue link is not a pull request. */
const PR_MARKERS = ["/pull/", "/pull-requests/", "/merge_requests/"];

export function isPullRequestUrl(url: string): boolean {
  const u = (url || "").toLowerCase();
  return PR_MARKERS.some((marker) => u.includes(marker));
}

function existingPrUrl(item: Item, evidence: EvidenceReceipt[] = []): string {
  if (item.github_url) return item.github_url;
  for (const e of evidence) {
    if (e.url && isPullRequestUrl(e.url)) return e.url;
  }
  return "";
}

function storedPrUrl(item: Item): string {
  const url = (item.pr as { url?: string } | null)?.url;
  return typeof url === "string" ? url : "";
}

function prOnRecord(item: Item, evidence: EvidenceReceipt[]): boolean {
  if (isPullRequestUrl(item.github_url) || isPullRequestUrl(storedPrUrl(item))) return true;
  return evidence.some((e) => !!e.url && isPullRequestUrl(e.url));
}

type ReceiptWithPredicates = EvidenceReceipt & {
  predicates?: { name?: string; passed?: boolean }[] | null;
};

function onBaseRecorded(e: EvidenceReceipt): boolean {
  if (e.kind !== "attestation" || e.adapter !== "owner.close") return false;
  const preds = (e as ReceiptWithPredicates).predicates;
  return Array.isArray(preds) && preds.some((p) => p?.name === "on_base" && p?.passed === true);
}

/** A Merger url row that carries the merge commit, or an owner.close on_base (GRPH-2582). */
export function mergeRecorded(evidence: EvidenceReceipt[] | null | undefined): boolean {
  for (const e of evidence || []) {
    if (
      e.kind === "url" &&
      String(e.commit || "").trim() &&
      String(e.detail || "").startsWith("merged by gbfleet")
    ) {
      return true;
    }
    if (onBaseRecorded(e)) return true;
  }
  return false;
}

/**
 * A done item whose pull request has no merge receipt yet (GRPH-2582).
 * Evidence that has not been read is not "no receipt": pass the detail read, and a
 * missing array stays false so the board does not offer an action it has not checked.
 * A resolution delivered nothing, so there is no merge to record.
 */
export function needsMergeRecord(item: Item, evidence: EvidenceReceipt[] | null | undefined): boolean {
  if (item.status !== "done" || item.resolution || !Array.isArray(evidence)) return false;
  return prOnRecord(item, evidence) && !mergeRecorded(evidence);
}

/** How the owner is closing it. `merged` records the merge (GRPH-1030); the other two close
 * it as done with nothing delivered, pointing at the work that replaced it (GRPH-1671). */
type Mode = "merged" | "verified" | "duplicate" | "superseded";

const MODES: { id: Mode; label: string }[] = [
  { id: "merged", label: "Merged" },
  { id: "verified", label: "Verified" },
  { id: "duplicate", label: "Duplicate" },
  { id: "superseded", label: "Superseded" },
];

const TITLES: Record<Mode, string> = {
  merged: "Close as merged",
  verified: "Close as verified",
  duplicate: "Close as duplicate",
  superseded: "Close as superseded",
};

type Suggestion = {
  key: string;
  title: string;
  status: string;
  pickable: boolean;
};

const SUGGEST_LIMIT = 8;

function matchesQuery(query: string, key: string, title: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return false;
  const hayKey = key.toLowerCase();
  const hayTitle = title.toLowerCase();
  if (hayKey.includes(q) || hayTitle.includes(q)) return true;
  const words = q.split(/\s+/).filter(Boolean);
  return words.length > 1 && words.every((word) => hayTitle.includes(word) || hayKey.includes(word));
}

/** Exact key, then a key that ends in the typed number (`2596` → `GRPH-2596` ahead of `GRPH-12596`). */
function rankQuery(query: string, key: string): number {
  const q = query.trim().toLowerCase();
  const hay = key.toLowerCase();
  if (hay === q) return 0;
  if (hay.endsWith(`-${q}`)) return 1;
  if (hay.includes(q)) return 2;
  return 3;
}

function ResolutionTargetField({
  mode,
  item,
  value,
  onChange,
  open,
  onOpenChange,
}: {
  mode: "duplicate" | "superseded";
  item: Item | null;
  value: string;
  onChange: (next: string) => void;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const listId = React.useId();
  const hintId = React.useId();
  const [hi, setHi] = React.useState(0);
  const projectId = item?.project_id;
  // The tracker already reads these. Filtering them here is the search: there is no
  // item-search route, and search_items does not match a key or a number.
  const itemsQ = useItems(projectId);
  const wantPrds = mode === "superseded";
  const prdsQ = usePrds(wantPrds ? projectId : undefined);
  const query = value.trim();
  const suggestions = React.useMemo(() => {
    const rows: Suggestion[] = [];
    for (const it of itemsQ.data ?? []) {
      if (item && it.id === item.id) continue;
      if (!matchesQuery(query, it.id, it.title || "")) continue;
      rows.push({
        key: it.id,
        title: it.title,
        status: it.status,
        pickable: mode === "superseded" || it.status === "done",
      });
    }
    if (wantPrds) {
      for (const prd of prdsQ.data ?? []) {
        if (!matchesQuery(query, prd.id, prd.title || "")) continue;
        rows.push({ key: prd.id, title: prd.title, status: prd.status, pickable: true });
      }
    }
    rows.sort(
      (a, b) => rankQuery(query, a.key) - rankQuery(query, b.key) || a.key.localeCompare(b.key),
    );
    return rows;
  }, [itemsQ.data, prdsQ.data, item, query, mode, wantPrds]);
  const shown = suggestions.slice(0, SUGGEST_LIMIT);
  const active = shown.length === 0 ? 0 : Math.min(hi, shown.length - 1);
  const showList = open && query.length > 0;
  const label = mode === "duplicate" ? "Duplicate of" : "Superseded by";
  const hint =
    mode === "duplicate"
      ? "A number is this project's item. Only a finished item can be picked."
      : "A number is this project's item. P75 is this project's PRD.";

  function pick(suggestion: Suggestion) {
    if (!suggestion.pickable) return;
    onChange(suggestion.key);
    onOpenChange(false);
    setHi(0);
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (!showList) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setHi(Math.min(shown.length - 1, active + 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setHi(Math.max(0, active - 1));
    } else if (e.key === "Enter") {
      const suggestion = shown[active];
      if (suggestion) {
        e.preventDefault();
        pick(suggestion);
      }
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      onOpenChange(false);
    }
  }

  const looking = !!projectId && (itemsQ.isLoading || (wantPrds && prdsQ.isLoading));
  const itemsFailed = !!projectId && itemsQ.isError;
  const prdsFailed = wantPrds && !!projectId && prdsQ.isError;
  const settled = !looking && !itemsFailed && !(wantPrds && prdsQ.isLoading);

  return (
    <div className="space-y-1">
      <label className="block space-y-1">
        <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">{label}</span>
        <Input
          role="combobox"
          aria-expanded={showList}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={showList && shown[active] ? `${listId}-opt-${active}` : undefined}
          aria-describedby={hintId}
          placeholder={mode === "duplicate" ? "2596 or GRPH-1668" : "2596, GRPH-1668, or P75"}
          value={value}
          onChange={(e) => {
            onChange(e.target.value);
            onOpenChange(true);
            setHi(0);
          }}
          onFocus={() => {
            if (value.trim()) onOpenChange(true);
          }}
          onBlur={() => onOpenChange(false)}
          onKeyDown={onKeyDown}
          autoFocus
          required
        />
      </label>
      <p id={hintId} className="font-mono text-[10.5px] text-faint">
        {hint}
      </p>
      {showList && (
        <div
          id={listId}
          role="listbox"
          aria-label={wantPrds ? "Items and PRDs" : "Items"}
          className="max-h-48 overflow-y-auto rounded-(--radius-control) border border-line bg-surface-2"
        >
          {!projectId && (
            <p className="px-2 py-2 text-[12px] text-muted">
              This item has no project, so there is nothing to suggest.
            </p>
          )}
          {itemsFailed && (
            <p className="px-2 py-2 text-[12px] text-st-blocked" role="alert">
              Could not load items.
            </p>
          )}
          {prdsFailed && (
            <p className="px-2 py-2 text-[12px] text-st-blocked" role="alert">
              Could not load PRDs.
            </p>
          )}
          {itemsQ.isLoading && (
            <p className="px-2 py-2 text-[12px] text-muted">Looking up items…</p>
          )}
          {wantPrds && prdsQ.isLoading && (
            <p className="px-2 py-2 text-[12px] text-muted">Looking up PRDs…</p>
          )}
          {shown.map((suggestion, i) => (
            <div
              key={suggestion.key}
              id={`${listId}-opt-${i}`}
              role="option"
              aria-selected={i === active}
              aria-disabled={suggestion.pickable ? undefined : true}
              onMouseEnter={() => setHi(i)}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => pick(suggestion)}
              className={cn(
                "flex items-baseline gap-2 px-2 py-1.5 text-[13px]",
                i === active && "bg-surface-3",
                suggestion.pickable ? "cursor-pointer" : "cursor-not-allowed opacity-60",
              )}
            >
              <span className="font-mono text-[12px] text-fg">{suggestion.key}</span>
              <span className="min-w-0 flex-1 truncate text-muted">{suggestion.title}</span>
              <span className="font-mono text-[10px] uppercase text-faint">{suggestion.status}</span>
            </div>
          ))}
          {settled && shown.length === 0 && (
            <p className="px-2 py-2 text-[12px] text-muted">Nothing matches “{query}”.</p>
          )}
          {suggestions.length > shown.length && (
            <p className="px-2 py-1 font-mono text-[10px] text-faint">
              Showing {shown.length} of {suggestions.length}
            </p>
          )}
        </div>
      )}
    </div>
  );
}

const DESCRIPTIONS: Record<Mode, string> = {
  merged:
    "Records the merge commit and who closed it. This is an owner close, not a reviewer sign-off.",
  verified: "Records the revision you checked and where. Nothing is recorded as merged.",
  duplicate:
    "Points at the finished item that already did this work. Nothing is counted as delivered here.",
  superseded:
    "Points at the item or PRD that replaced this one. Nothing is counted as delivered here.",
};

export function OwnerCloseDialog({
  item,
  open,
  onClose,
}: {
  item: Item | null;
  open: boolean;
  onClose: () => void;
}) {
  const close = useOwnerClose();
  const resolve = useResolveItem();
  // The list row carries no evidence (GRPH-1228); a PR link may sit in a receipt.
  const { data: detail } = useItem(item?.id, open);
  // Sign-off already moved this item to done. The dialog records the merge; it does not close again (GRPH-2582).
  const recording = item?.status === "done";
  const [mode, setMode] = React.useState<Mode>("merged");
  const [commit, setCommit] = React.useState("");
  const [prUrl, setPrUrl] = React.useState("");
  const [of, setOf] = React.useState("");
  const [listOpen, setListOpen] = React.useState(false);
  const [reason, setReason] = React.useState("");
  const [note, setNote] = React.useState("");
  const [url, setUrl] = React.useState("");
  const [error, setError] = React.useState("");

  React.useEffect(() => {
    if (!open || !item) return;
    setMode("merged");
    setCommit("");
    setPrUrl(existingPrUrl(item));
    setOf("");
    setListOpen(false);
    setReason("");
    setNote("");
    setUrl("");
    setError("");
    close.reset();
    resolve.reset();
  }, [open, item?.id]); // eslint-disable-line react-hooks/exhaustive-deps -- reset only on open/item

  React.useEffect(() => {
    if (!open || !item || !detail) return;
    const url = existingPrUrl(item, detail.evidence);
    setPrUrl((cur) => cur || url);
  }, [open, item?.id, detail]); // eslint-disable-line react-hooks/exhaustive-deps -- fill only an empty field

  const ready =
    mode === "merged" || recording
      ? !!commit.trim()
      : mode === "verified"
      ? !!commit.trim() && !!note.trim()
      : !!of.trim() && (mode === "duplicate" || !!reason.trim());
  const pending = close.isPending || resolve.isPending;
  const heading = recording ? "Record the merge" : TITLES[mode];
  const blurb = recording
    ? "Records the merge on this done item. This is not a close."
    : DESCRIPTIONS[mode];
  const modes = recording ? MODES.filter((m) => m.id === "merged") : MODES;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!item || !ready) return;
    setError("");
    try {
      if (mode === "merged" || recording) {
        await close.mutateAsync({
          id: item.id,
          commit: commit.trim(),
          pr_url: prUrl.trim() || undefined,
        });
      } else if (mode === "verified") {
        await close.mutateAsync({
          id: item.id,
          kind: "verified",
          commit: commit.trim(),
          note: note.trim(),
          url: url.trim() || undefined,
        });
      } else {
        await resolve.mutateAsync({
          id: item.id,
          kind: mode,
          of: of.trim(),
          reason: reason.trim() || undefined,
        });
      }
      onClose();
    } catch (err) {
      setError(errorDetail(err, `Could not ${heading.toLowerCase()}.`));
    }
  }

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent
        onEscapeKeyDown={(e) => {
          if (!listOpen) return;
          e.preventDefault();
          setListOpen(false);
        }}
      >
        <DialogHeader>
          <DialogTitle>{heading}</DialogTitle>
          <DialogDescription>
            {blurb}
            {item ? ` ${item.id}` : ""}
          </DialogDescription>
        </DialogHeader>
        <div role="radiogroup" aria-label={recording ? "Merge record" : "How it closed"} className="flex gap-1.5">
          {modes.map((m) => (
            <Button
              key={m.id}
              type="button"
              role="radio"
              aria-checked={mode === m.id}
              variant={mode === m.id ? "default" : "outline"}
              size="sm"
              onClick={() => {
                setMode(m.id);
                setError("");
                if (m.id === "merged" || m.id === "verified") setListOpen(false);
              }}
            >
              {m.label}
            </Button>
          ))}
        </div>
        <form onSubmit={submit} className="space-y-3">
          {mode === "merged" || recording ? (
            <>
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  Merge commit
                </span>
                <Input
                  placeholder="sha that landed on the base"
                  value={commit}
                  onChange={(e) => setCommit(e.target.value)}
                  autoFocus
                  required
                />
              </label>
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  PR url
                </span>
                <Input
                  placeholder="https://github.com/org/repo/pull/123"
                  value={prUrl}
                  onChange={(e) => setPrUrl(e.target.value)}
                />
              </label>
            </>
          ) : mode === "verified" ? (
            <>
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  Commit
                </span>
                <Input
                  placeholder="the revision you verified"
                  value={commit}
                  onChange={(e) => setCommit(e.target.value)}
                  autoFocus
                  required
                />
              </label>
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  Note
                </span>
                <Input
                  placeholder="where you checked it"
                  value={note}
                  maxLength={200}
                  onChange={(e) => setNote(e.target.value)}
                  required
                />
              </label>
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  URL (optional)
                </span>
                <Input
                  placeholder="walk log or artifact"
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                />
              </label>
            </>
          ) : (
            <>
              <ResolutionTargetField
                mode={mode}
                item={item}
                value={of}
                onChange={setOf}
                open={listOpen}
                onOpenChange={setListOpen}
              />
              <label className="block space-y-1">
                <span className="font-mono text-[10.5px] uppercase tracking-wide text-faint">
                  {mode === "duplicate" ? "Note (optional)" : "Why"}
                </span>
                <Input
                  placeholder={mode === "duplicate" ? "" : "what replaced it, in one line"}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  required={mode === "superseded"}
                />
              </label>
            </>
          )}
          {error && (
            <p className="text-small text-st-blocked" role="alert">
              {error}
            </p>
          )}
          <div className="flex justify-end gap-2 pt-1">
            <Button type="button" variant="outline" size="sm" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={!ready || pending}>
              {heading}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
