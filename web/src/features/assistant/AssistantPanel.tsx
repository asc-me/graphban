import { ArrowUp, Check, Sparkles, User as UserIcon, X } from "lucide-react";
import * as React from "react";

import { api } from "@/lib/api";
import { DiagramBaselineRefusal } from "@/lib/diagram-baseline";
import { Markdown } from "@/lib/markdown";
import type { AssistantProvider, ProposedAction } from "@/lib/types";

/** AL-175: the in-app assistant, scoped to one item or PRD. Streams a turn over SSE and
 *  surfaces the writes it proposes as approve/reject cards — nothing mutates until you
 *  approve (the AL-177 propose-then-approve guarantee). */
type ShownAction = ProposedAction & { refusal?: string };
type Msg = { role: "user" | "assistant"; content: string; proposed: ShownAction[] };

// Per-surface one-tap prompts that seed the conversation (AL-178) — preset opening
// messages, not new backend logic. Items split by whether they're tagged a bug.
const INTENTS = {
  bug: [
    ["Triage", "Triage this bug: likely severity, probable cause, and the next step."],
    ["Find duplicates", "Search for duplicate or closely related items and list them."],
    ["Propose repro", "Propose a minimal, concrete reproduction for this bug."],
  ],
  ticket: [
    ["Refine", "Refine this into a crisp, buildable spec — clarify scope and acceptance criteria."],
    ["Estimate", "Estimate the effort and flag the main risks."],
    ["Split", "Split this into smaller, independently shippable tasks."],
  ],
  prd: [
    ["Brainstorm", "Brainstorm what's missing or underspecified in this PRD."],
    ["Draft risks", "Draft a 'Risks & Open Questions' section for this PRD."],
    ["Decompose", "Decompose this PRD into implementable tasks."],
  ],
} as const;

function fence(lang: string, source: string): string {
  return "```" + lang + "\n" + source + "\n```";
}

/** A diagram proposal is an approve/reject card with the drawing before, the drawing after,
 *  and the text diff. A missing field is said, not drawn as a blank diagram. */
/** The chat writes that change a spec draft's text. Only these can be undone, and only on
 *  a spec draft: the server refuses a draft undo when the draft was saved again since. An
 *  item or PRD edit has no such check, so its card has no Undo (GRPH-3389). */
const DRAFT_WRITES = new Set(["update_spec_draft", "edit_diagram"]);

function canUndo(entityType: "item" | "prd" | "document", a: ProposedAction): boolean {
  return entityType === "document" && a.status === "applied" && DRAFT_WRITES.has(a.tool);
}

function isDiagramProposal(a: ProposedAction): boolean {
  return a.tool === "edit_diagram" || a.before !== undefined || a.after !== undefined || a.diff !== undefined;
}

function DiagramSide({ which, lang, source }: { which: "before" | "after"; lang?: string; source?: string }) {
  if (source === undefined || lang === undefined) {
    const missing = which === "before"
      ? "The proposal did not include the diagram before the change."
      : "The proposal did not include the diagram after the change.";
    return <p data-testid={`diagram-${which}-missing`} className="text-[12px] text-muted">{missing}</p>;
  }
  if (source === "") {
    const empty = which === "before" ? "No diagram in the body yet." : "The proposal's diagram is empty.";
    return <p data-testid={`diagram-${which}-empty`} className="text-[12px] text-muted">{empty}</p>;
  }
  return <Markdown source={fence(lang, source)} />;
}

function DiagramProposal({ action }: { action: ProposedAction }) {
  return (
    <div data-testid="diagram-proposal" className="mt-2 space-y-2">
      <div data-testid="diagram-before">
        <div className="font-mono text-[9px] uppercase tracking-wide text-faint">Before</div>
        <DiagramSide which="before" lang={action.before_lang} source={action.before} />
      </div>
      <div data-testid="diagram-after">
        <div className="font-mono text-[9px] uppercase tracking-wide text-faint">After</div>
        <DiagramSide which="after" lang={action.after_lang} source={action.after} />
      </div>
      <div>
        <div className="font-mono text-[9px] uppercase tracking-wide text-faint">Diff</div>
        <pre
          data-testid="diagram-diff"
          className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap rounded-md border border-line-2 bg-surface-2 p-2 font-mono text-small text-fg-2"
        >
          {action.diff ? action.diff : "The proposal did not include a text diff."}
        </pre>
      </div>
    </div>
  );
}

export function AssistantPanel({
  entityType,
  entityId,
  projectId,
  entityTags = [],
  onApplied,
}: {
  entityType: "item" | "prd" | "document";
  entityId: string;
  projectId: string;
  entityTags?: string[];
  /** Called after the person approves and the write lands (a spec draft saves a new version). */
  onApplied?: () => void;
}) {
  const [threadId, setThreadId] = React.useState<string | null>(null);
  const [messages, setMessages] = React.useState<Msg[]>([]);
  const [providers, setProviders] = React.useState<AssistantProvider[]>([]);
  const [provider, setProvider] = React.useState<string>("");
  const [model, setModel] = React.useState<string>("");
  const [draft, setDraft] = React.useState("");
  const [streaming, setStreaming] = React.useState(false);
  const scrollRef = React.useRef<HTMLDivElement>(null);

  // Load the model catalog + the most recent thread for this entity (if any).
  React.useEffect(() => {
    let alive = true;
    api.assistantProviders(projectId).then((r) => alive && setProviders(r.providers)).catch(() => {});
    api.assistantThreads(projectId, entityType, entityId).then(async (threads) => {
      if (!alive || threads.length === 0) return;
      const t = threads[0];
      setThreadId(t.id);
      setProvider(t.provider);
      setModel(t.model);
      const detail = await api.getAssistantThread(t.id);
      if (!alive) return;
      setMessages(detail.messages
        .filter((m) => m.role !== "tool")
        .map((m) => ({ role: m.role as "user" | "assistant", content: m.content, proposed: m.proposed_actions })));
    }).catch(() => {});
    return () => { alive = false; };
  }, [projectId, entityType, entityId]);

  React.useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight });
  }, [messages, streaming]);

  async function ensureThread(): Promise<string> {
    if (threadId) return threadId;
    const t = await api.createAssistantThread({
      project_id: projectId, entity_type: entityType, entity_id: entityId, provider: provider || undefined });
    setThreadId(t.id);
    setProvider(t.provider);
    return t.id;
  }

  const intents = entityType === "prd" || entityType === "document"
    ? INTENTS.prd
    : entityTags.map((t) => t.toLowerCase()).includes("bug") ? INTENTS.bug : INTENTS.ticket;

  async function send(override?: string) {
    const text = (override ?? draft).trim();
    if (!text || streaming) return;
    setDraft("");
    setMessages((m) => [...m, { role: "user", content: text, proposed: [] },
                              { role: "assistant", content: "", proposed: [] }]);
    setStreaming(true);
    const patchLast = (fn: (m: Msg) => Msg) =>
      setMessages((m) => m.map((msg, i) => (i === m.length - 1 ? fn(msg) : msg)));
    try {
      const id = await ensureThread();
      await api.assistantStream(id, text, {
        onDelta: (d) => patchLast((m) => ({ ...m, content: m.content + d })),
        onProposed: (a) => patchLast((m) => ({ ...m, proposed: [...m.proposed, a] })),
        onError: (msg) => patchLast((m) => ({ ...m, content: m.content + `\n\n_Error: ${msg}_` })),
      });
    } finally {
      setStreaming(false);
    }
  }

  async function decide(mi: number, pi: number, approve: boolean) {
    const action = messages[mi].proposed[pi];
    const res = approve ? await api.applyAction(action.id) : await api.rejectAction(action.id);
    // `"result" in res` leaves the property unknown: rejectAction's type may still have one.
    const result = "result" in res && typeof res.result === "string" ? res.result : "";
    // A refused apply leaves the proposal pending. Show the server's reason for any
    // refusal (locked draft, stale base, frozen baseline); a silent pending card is not one.
    const refusal = approve && res.status !== "applied" && result ? result : "";
    if (approve && res.status === "applied") onApplied?.();
    setMessages((m) => m.map((msg, i) => i !== mi ? msg : {
      ...msg,
      proposed: msg.proposed.map((p, j) => j !== pi ? p : {
        ...p,
        status: res.status as ProposedAction["status"],
        refusal,
      }),
    }));
  }

  async function undo(mi: number, pi: number) {
    const action = messages[mi].proposed[pi];
    const res = await api.revertAction(action.id);
    const result = typeof res.result === "string" ? res.result : "";
    // A refused undo leaves the change in place. Show the server's reason.
    const refusal = res.status !== "reverted" && result ? result : "";
    if (res.status === "reverted") onApplied?.();
    setMessages((m) => m.map((msg, i) => i !== mi ? msg : {
      ...msg,
      proposed: msg.proposed.map((p, j) => j !== pi ? p : {
        ...p,
        status: res.status as ProposedAction["status"],
        refusal,
      }),
    }));
  }

  async function pickModel(value: string) {
    const [id, mdl] = value.split("::");
    setProvider(id);
    setModel(mdl);
    const tid = threadId ?? (await ensureThread());
    await api.setThreadModel(tid, id, mdl);
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex flex-none items-center gap-2 pb-2">
        <Sparkles size={13} className="flex-none text-[#a78bfa]" />
        <span className="flex-none text-[12px] font-medium text-fg-2">Assistant</span>
        <select
          value={`${provider}::${model || providers.find((p) => p.id === provider)?.chat_model || ""}`}
          onChange={(e) => pickModel(e.target.value)}
          className="ml-auto min-w-0 max-w-full flex-1 truncate rounded-md border border-control bg-surface-2 px-2 py-1 text-small text-muted"
        >
          {providers.length === 0 && <option value="::">no provider configured</option>}
          {providers.flatMap((p) =>
            (p.models.length ? p.models : [p.chat_model]).map((mdl) => (
              <option key={`${p.id}::${mdl}`} value={`${p.id}::${mdl}`} disabled={!p.configured}>
                {p.label}{mdl ? ` — ${mdl}` : ""}{p.configured ? "" : " (configure in Settings)"}
              </option>
            )),
          )}
        </select>
      </div>

      <div ref={scrollRef} className="min-h-0 flex-1 space-y-3 overflow-y-auto pr-1">
        {messages.length === 0 && (
          <div className="mt-6 text-center">
            <p className="text-body text-faint">
              Brainstorm or review this {entityType === "document" ? "spec draft" : entityType}. The assistant can propose changes — you approve them.
            </p>
            <div className="mt-3 flex flex-wrap justify-center gap-1.5">
              {intents.map(([label, prompt]) => (
                <button
                  key={label}
                  onClick={() => send(prompt)}
                  disabled={streaming}
                  className="rounded-full border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted transition-colors hover:border-control-hover hover:text-fg-2 disabled:opacity-50"
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        )}
        {messages.map((m, mi) => (
          <div key={mi} className="flex gap-2">
            <div className="mt-0.5 flex-none">
              {m.role === "user"
                ? <UserIcon size={13} className="text-faint" />
                : <Sparkles size={13} className="text-[#a78bfa]" />}
            </div>
            <div className="min-w-0 flex-1">
              {m.role === "assistant"
                ? <div className="text-[13px] leading-relaxed text-fg-2"><Markdown source={m.content || "…"} /></div>
                : <p className="whitespace-pre-wrap text-[13px] leading-relaxed text-ink">{m.content}</p>}
              {m.proposed.map((a, pi) => (
                <div key={a.id} className="mt-2 rounded-[10px] border border-[#3a2f1a] bg-[rgba(224,179,74,0.06)] p-2.5">
                  <div className="mb-1 flex items-center gap-1.5">
                    <span className="font-mono text-[9px] uppercase tracking-wide text-[#e0b34a]">proposed · {a.tool}</span>
                  </div>
                  {isDiagramProposal(a) && <DiagramProposal action={a} />}
                  {a.text_diff !== undefined && (
                    <pre
                      data-testid="text-diff"
                      className="mb-2 max-h-48 overflow-auto whitespace-pre-wrap rounded-md border border-line-2 bg-surface-2 p-2 font-mono text-small text-fg-2"
                    >
                      {a.text_diff}
                    </pre>
                  )}
                  <p className="text-[12px] text-fg-2">{a.summary}</p>
                  {a.refusal && (
                    <div className="mt-2">
                      <p data-testid="diagram-proposal-refusal" className="text-[12px] text-fg-2">{a.refusal}</p>
                      {entityType === "prd" && <DiagramBaselineRefusal prdId={entityId} />}
                    </div>
                  )}
                  {a.status === "pending" ? (
                    <div className="mt-2 flex items-center gap-2">
                      <button onClick={() => decide(mi, pi, true)} data-testid="proposal-approve"
                        className="inline-flex items-center gap-1 rounded-lg border border-[#1c2620] bg-[rgba(95,208,122,0.1)] px-2 py-1 text-[11.5px] text-st-done hover:bg-[rgba(95,208,122,0.16)]">
                        <Check size={12} /> Approve
                      </button>
                      <button onClick={() => decide(mi, pi, false)} data-testid="proposal-reject"
                        className="inline-flex items-center gap-1 rounded-lg border border-control px-2 py-1 text-[11.5px] text-muted hover:text-ink">
                        <X size={12} /> Reject
                      </button>
                    </div>
                  ) : (
                    <div className="mt-1.5 flex items-center gap-2">
                      <div className="font-mono text-[10px] uppercase tracking-wide text-faint">{a.status}</div>
                      {canUndo(entityType, a) && (
                        <button onClick={() => undo(mi, pi)} data-testid="proposal-undo"
                          className="rounded-lg border border-control px-2 py-1 text-[11.5px] text-muted hover:text-ink">
                          Undo
                        </button>
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>

      <div className="flex flex-none items-end gap-2 pt-2">
        <textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }}
          rows={2}
          placeholder={`Ask about this ${entityType === "document" ? "spec draft" : entityType}, or propose a change…`}
          className="min-h-0 flex-1 resize-none rounded-[10px] border border-control bg-surface-2 px-3 py-2 text-body text-fg-2 outline-none focus:border-control-hover"
        />
        <button
          onClick={() => send()}
          disabled={streaming || !draft.trim()}
          className="flex-none rounded-lg bg-accent p-2 text-ink disabled:opacity-40"
        >
          <ArrowUp size={15} />
        </button>
      </div>
    </div>
  );
}
