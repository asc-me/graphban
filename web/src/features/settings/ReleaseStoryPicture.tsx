/** A card's picture: a fixed template filled with real values, plus the same facts as text
 * (GRPH-3767). The text is what a screen reader gets; the drawing is `aria-hidden`. */
import type { StoryCard } from "@/lib/types";

type Picture = NonNullable<StoryCard["picture"]>;

function flat(v: unknown): string {
  if (v === null || v === undefined) return "";
  if (Array.isArray(v)) return v.map(flat).filter(Boolean).join(", ");
  if (typeof v === "object") {
    return Object.entries(v as Record<string, unknown>)
      .map(([k, x]) => `${k.replace(/_/g, " ")} ${flat(x)}`.trim()).join("; ");
  }
  return String(v);
}

const LEAD: Record<Picture["template"], string> = {
  before_after_bars: "Before and after",
  before_after_screens: "Before and after screens",
  steps: "Steps",
  allowed_refused: "Allowed and refused",
  list_with_states: "List with states",
  page_outline: "Page outline",
};

/** The picture in words, with every value it shows. */
export function describePicture(p: Picture): string {
  const body = Object.entries(p.values ?? {})
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${flat(v)}`).join(". ");
  return `${LEAD[p.template]}. ${body}`.trim();
}

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? v as Record<string, unknown> : null;
}

function asList(v: unknown): unknown[] {
  if (Array.isArray(v)) return v;
  if (v === null || v === undefined || v === "") return [];
  return [v];
}

function asNumber(v: unknown): number | null {
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim() && Number.isFinite(Number(v))) return Number(v);
  const rec = asRecord(v);
  if (rec) return asNumber(rec.value ?? rec.n ?? rec.amount);
  return null;
}

function labelOf(v: unknown, fallback: string): string {
  const rec = asRecord(v);
  if (rec && (rec.label || rec.name || rec.title)) return String(rec.label ?? rec.name ?? rec.title);
  return fallback;
}

function pair(values: Record<string, unknown>): { before: unknown; after: unknown } {
  return {
    before: values.before ?? values.from ?? values.was,
    after: values.after ?? values.to ?? values.now,
  };
}

function texts(v: unknown): string[] {
  return asList(v).map(flat).filter(Boolean);
}

function rowsOf(values: Record<string, unknown>): { label: string; state: string }[] {
  return asList(values.items ?? values.rows ?? values.list ?? values.states).map((x) => {
    const rec = asRecord(x);
    if (rec) return { label: flat(rec.label ?? rec.name ?? rec.title), state: flat(rec.state ?? rec.status ?? rec.value) };
    return { label: flat(x), state: "" };
  }).filter((r) => r.label);
}

/** True only when the picture's own values can be drawn; nothing is filled in for a gap. */
export function pictureUsable(p: Picture | null | undefined): boolean {
  if (!p) return false;
  const v = asRecord(p.values) ?? {};
  const { before, after } = pair(v);
  switch (p.template) {
    case "before_after_bars": return asNumber(before) !== null && asNumber(after) !== null;
    case "before_after_screens": return !!flat(before) && !!flat(after);
    case "steps": return texts(v.steps ?? v.items ?? v.list).length > 0;
    case "allowed_refused":
      return texts(v.allowed ?? v.allow).length + texts(v.refused ?? v.deny ?? v.blocked).length > 0;
    case "list_with_states": return rowsOf(v).length > 0;
    case "page_outline": return texts(v.outline ?? v.sections ?? v.headings ?? v.items).length > 0;
    default: return false;
  }
}

function Bars({ values, better }: { values: Record<string, unknown>; better?: boolean }) {
  const { before, after } = pair(values);
  const b = asNumber(before) ?? 0;
  const a = asNumber(after) ?? 0;
  const max = Math.max(b, a, 1);
  const unit = flat(values.unit);
  const rows = [
    { key: "before", label: labelOf(before, "Before"), n: b, tone: "bg-muted" },
    { key: "after", label: labelOf(after, "After"), n: a, tone: better ? "bg-op-accent" : "bg-accent" },
  ];
  return (
    <div data-draw="bars" className="flex w-full min-w-0 flex-col justify-center gap-4 self-stretch px-2">
      {rows.map((r) => (
        <div key={r.key} className="flex min-w-0 flex-col gap-1">
          <span className="text-small text-faint">{r.label}</span>
          <div className="flex min-w-0 items-center gap-3">
            <div className="h-12 min-w-0 flex-1 rounded-sm bg-bg">
              <div data-bar={r.key} className={`h-12 rounded-sm ${r.tone}`}
                style={{ width: `${(r.n / max) * 100}%` }} />
            </div>
            <span className="shrink-0 font-mono text-lead text-fg">{r.n}{unit ? ` ${unit}` : ""}</span>
          </div>
        </div>
      ))}
    </div>
  );
}

function Screens({ values, better }: { values: Record<string, unknown>; better?: boolean }) {
  const { before, after } = pair(values);
  const cells = [
    { key: "before", label: labelOf(before, "Before"), text: flat(before), fill: "h-1/5 bg-danger" },
    { key: "after", label: labelOf(after, "After"), text: flat(after), fill: better ? "h-4/5 bg-op-accent" : "h-4/5 bg-accent" },
  ];
  return (
    <div data-draw="screens" className="grid w-full min-w-0 grid-cols-2 gap-4 self-stretch px-2">
      {cells.map((c) => (
        <div key={c.key} className="flex min-h-0 min-w-0 flex-col items-stretch gap-1">
          <span className="text-small text-faint">{c.label}</span>
          <div data-screen={c.key}
            className="flex min-h-[120px] flex-1 flex-col justify-end rounded-[10px] border border-control bg-surface p-2">
            <div className={`w-full rounded-sm ${c.fill}`} />
          </div>
          <span className="truncate text-small text-fg">{c.text}</span>
        </div>
      ))}
    </div>
  );
}

function Steps({ values }: { values: Record<string, unknown> }) {
  const steps = texts(values.steps ?? values.items ?? values.list);
  return (
    <ol data-draw="steps" className="flex w-full min-w-0 flex-col justify-center gap-2 self-stretch px-2">
      {steps.map((s, i) => (
        <li key={`${s}-${i}`} data-step={i + 1}
          className="flex max-h-16 min-h-10 min-w-0 flex-1 items-center gap-3 rounded-full border border-control px-4 text-lead text-fg">
          <span className="font-mono text-accent">{i + 1}</span>
          <span className="min-w-0 flex-1 truncate">{s}</span>
        </li>
      ))}
    </ol>
  );
}

/** One side of allowed and refused: a large mark, the side's name, then the story's own entries. */
function Side({ side, entries }: { side: "allowed" | "refused"; entries: string[] }) {
  const ok = side === "allowed";
  return (
    <div {...{ [`data-${side}`]: "" }}
      className={`flex min-w-0 flex-col items-center justify-center gap-2 rounded-[10px] border px-3 py-4 ${
        ok ? "border-accent/40 bg-accent/5" : "border-danger/40 bg-danger/5"}`}>
      <span data-mark={side}
        className={`flex h-14 w-14 shrink-0 items-center justify-center rounded-full border-2 text-[28px] leading-none ${
          ok ? "border-accent text-accent" : "border-danger text-danger"}`}>
        {ok ? "✓" : "✗"}
      </span>
      <span className={`font-mono text-small ${ok ? "text-accent" : "text-danger"}`}>{ok ? "Allowed" : "Refused"}</span>
      <ul className="w-full min-w-0 space-y-1">
        {entries.map((x, i) => (
          <li key={`${x}-${i}`} className="break-words text-center text-title font-semibold text-fg">{x}</li>
        ))}
      </ul>
    </div>
  );
}

function AllowedRefused({ values }: { values: Record<string, unknown> }) {
  const allowed = texts(values.allowed ?? values.allow);
  const refused = texts(values.refused ?? values.deny ?? values.blocked);
  // A side the story does not hold is not drawn; the other takes the whole width.
  const both = allowed.length > 0 && refused.length > 0;
  return (
    <div data-draw="allowed-refused"
      className={`grid w-full min-w-0 gap-3 self-stretch px-2 ${both ? "grid-cols-2" : "grid-cols-1"}`}>
      {allowed.length ? <Side side="allowed" entries={allowed} /> : null}
      {refused.length ? <Side side="refused" entries={refused} /> : null}
    </div>
  );
}

function ListStates({ values }: { values: Record<string, unknown> }) {
  const rows = rowsOf(values);
  return (
    <ul data-draw="list-states" className="flex w-full min-w-0 flex-col justify-center gap-2 self-stretch px-2">
      {rows.map((r, i) => (
        <li key={`${r.label}-${i}`} data-row={i + 1}
          className="flex max-h-16 min-h-11 min-w-0 flex-1 items-center justify-between gap-2 rounded-[7px] border border-line-2 bg-bg px-3 py-2">
          <span className="truncate text-body text-fg">{r.label}</span>
          {r.state ? <span className="shrink-0 font-mono text-small text-accent">{r.state}</span> : null}
        </li>
      ))}
    </ul>
  );
}

function PageOutline({ values }: { values: Record<string, unknown> }) {
  const heads = texts(values.outline ?? values.sections ?? values.headings ?? values.items);
  const body = flat(values.body ?? values.title ?? values.page);
  return (
    <div data-draw="page-outline" className="flex min-h-[160px] w-full min-w-0 self-stretch overflow-hidden rounded-[9px] border border-line bg-surface">
      <ol data-outline="" className="w-1/3 space-y-2 border-r border-line-2 p-4">
        {heads.map((h, i) => (
          <li key={`${h}-${i}`} className={`truncate text-body ${i === 0 ? "text-accent" : "text-faint"}`}>{h}</li>
        ))}
      </ol>
      <div className="flex min-w-0 flex-1 flex-col gap-2.5 p-4">
        {body ? <span className="truncate text-lead font-semibold text-fg">{body}</span> : null}
        <span className="h-2 w-4/5 rounded-sm bg-fg-2" />
        {["w-full", "w-3/4", "w-full", "w-5/6", "w-2/3"].map((w, i) => (
          <span key={i} className={`h-2 rounded-sm bg-line-2 ${w}`} />
        ))}
      </div>
    </div>
  );
}

function Drawing({ picture, better }: { picture: Picture; better?: boolean }) {
  const values = asRecord(picture.values) ?? {};
  switch (picture.template) {
    case "before_after_bars": return <Bars values={values} better={better} />;
    case "before_after_screens": return <Screens values={values} better={better} />;
    case "steps": return <Steps values={values} />;
    case "allowed_refused": return <AllowedRefused values={values} />;
    case "list_with_states": return <ListStates values={values} />;
    case "page_outline": return <PageOutline values={values} />;
  }
}

export function ReleaseStoryPicture({ picture, better }: { picture: Picture; better?: boolean }) {
  if (!pictureUsable(picture)) return null;
  const text = describePicture(picture);
  return (
    <figure data-testid="story-picture" data-template={picture.template} className="m-0 flex w-full min-w-0 flex-col">
      <div aria-hidden data-picture-area="" className="flex min-h-[220px] w-full flex-1 items-center justify-center rounded-[8px] bg-bg p-3">
        <Drawing picture={picture} better={better} />
      </div>
      <figcaption className="sr-only" data-testid="story-picture-text">{text}</figcaption>
    </figure>
  );
}
