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

function Bars({ values }: { values: Record<string, unknown> }) {
  const { before, after } = pair(values);
  const b = asNumber(before) ?? 0;
  const a = asNumber(after) ?? 0;
  const max = Math.max(b, a, 1);
  const unit = flat(values.unit);
  const rows = [
    { key: "before", label: labelOf(before, "Before"), n: b, tone: "bg-muted" },
    { key: "after", label: labelOf(after, "After"), n: a, tone: "bg-accent" },
  ];
  return (
    <div data-draw="bars" className="flex h-full w-full flex-col justify-center gap-4 px-2">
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

function Screens({ values }: { values: Record<string, unknown> }) {
  const { before, after } = pair(values);
  const cells = [
    { key: "before", label: labelOf(before, "Before"), text: flat(before), fill: "h-1/5 bg-danger" },
    { key: "after", label: labelOf(after, "After"), text: flat(after), fill: "h-4/5 bg-accent" },
  ];
  return (
    <div data-draw="screens" className="grid h-full w-full grid-cols-2 gap-4 px-2">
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
    <ol data-draw="steps" className="flex h-full w-full flex-col justify-center gap-2 px-2">
      {steps.map((s, i) => (
        <li key={`${s}-${i}`} data-step={i + 1}
          className="flex min-h-10 min-w-0 items-center gap-3 rounded-full border border-control px-3 text-body text-fg">
          <span className="font-mono text-accent">{i + 1}</span>
          <span className="min-w-0 flex-1 truncate">{s}</span>
        </li>
      ))}
    </ol>
  );
}

function AllowedRefused({ values }: { values: Record<string, unknown> }) {
  const allowed = texts(values.allowed ?? values.allow);
  const refused = texts(values.refused ?? values.deny ?? values.blocked);
  return (
    <div data-draw="allowed-refused" className="grid h-full w-full grid-cols-1 content-center gap-3 px-2 sm:grid-cols-2">
      {allowed.length ? (
        <ul data-allowed="" className="space-y-2">
          {allowed.map((x) => (
            <li key={x} className="flex items-center gap-2 text-body text-fg">
              <span aria-hidden className="text-accent">✓</span>{x}
            </li>
          ))}
        </ul>
      ) : null}
      {refused.length ? (
        <ul data-refused="" className="space-y-2">
          {refused.map((x) => (
            <li key={x} className="flex items-center gap-2 text-body text-fg">
              <span aria-hidden className="text-danger">✗</span>{x}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function ListStates({ values }: { values: Record<string, unknown> }) {
  const rows = rowsOf(values);
  return (
    <ul data-draw="list-states" className="flex h-full w-full flex-col justify-center gap-2 px-2">
      {rows.map((r, i) => (
        <li key={`${r.label}-${i}`} data-row={i + 1}
          className="flex min-w-0 items-center justify-between gap-2 rounded-[7px] border border-line-2 bg-bg px-3 py-2">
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
    <div data-draw="page-outline" className="flex h-full min-h-[160px] w-full overflow-hidden rounded-[9px] border border-line bg-surface">
      <ol data-outline="" className="w-1/3 space-y-1.5 border-r border-line-2 p-3">
        {heads.map((h, i) => (
          <li key={`${h}-${i}`} className={`truncate text-small ${i === 0 ? "text-accent" : "text-faint"}`}>{h}</li>
        ))}
      </ol>
      <div className="flex min-w-0 flex-1 flex-col gap-2 p-3">
        {body ? <span className="truncate text-body font-semibold text-fg">{body}</span> : null}
        <span className="h-1.5 w-4/5 rounded-sm bg-fg-2" />
        <span className="h-1.5 w-full rounded-sm bg-line-2" />
        <span className="h-1.5 w-3/4 rounded-sm bg-line-2" />
      </div>
    </div>
  );
}

function Drawing({ picture }: { picture: Picture }) {
  const values = asRecord(picture.values) ?? {};
  switch (picture.template) {
    case "before_after_bars": return <Bars values={values} />;
    case "before_after_screens": return <Screens values={values} />;
    case "steps": return <Steps values={values} />;
    case "allowed_refused": return <AllowedRefused values={values} />;
    case "list_with_states": return <ListStates values={values} />;
    case "page_outline": return <PageOutline values={values} />;
  }
}

export function ReleaseStoryPicture({ picture }: { picture: Picture }) {
  if (!pictureUsable(picture)) return null;
  const text = describePicture(picture);
  return (
    <figure data-testid="story-picture" data-template={picture.template} className="m-0 flex h-full w-full min-w-0 flex-col">
      <div aria-hidden className="flex h-full min-h-[220px] w-full flex-1 items-stretch rounded-[8px] bg-bg p-3">
        <Drawing picture={picture} />
      </div>
      <figcaption className="sr-only" data-testid="story-picture-text">{text}</figcaption>
    </figure>
  );
}
