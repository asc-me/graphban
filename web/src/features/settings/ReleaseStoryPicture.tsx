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

function Bars({ values }: { values: Record<string, unknown> }) {
  const { before, after } = pair(values);
  const b = asNumber(before) ?? 0;
  const a = asNumber(after) ?? 0;
  const max = Math.max(b, a, 1);
  const unit = flat(values.unit);
  const rows = [
    { key: "before", label: labelOf(before, "Before"), n: b, tone: "bg-muted" },
    { key: "after", label: labelOf(after, "Now"), n: a, tone: "bg-accent" },
  ];
  return (
    <div data-draw="bars" className="flex w-full flex-col gap-2 px-1">
      {rows.map((r) => (
        <div key={r.key} className="flex min-w-0 flex-col gap-0.5">
          <span className="text-small text-faint">{r.label}</span>
          <div className="flex min-w-0 items-center gap-2">
            <div className="h-6 min-w-0 flex-1 rounded-sm bg-bg">
              <div data-bar={r.key} className={`h-6 rounded-sm ${r.tone}`}
                style={{ width: `${Math.max(8, (r.n / max) * 100)}%` }} />
            </div>
            <span className="shrink-0 font-mono text-small text-fg">{r.n}{unit ? ` ${unit}` : ""}</span>
          </div>
        </div>
      ))}
    </div>
  );
}

function Screens({ values }: { values: Record<string, unknown> }) {
  const { before, after } = pair(values);
  const cells = [
    { key: "before", label: labelOf(before, "Before"), text: flat(before) || "Before", fill: "h-2 bg-danger" },
    { key: "after", label: labelOf(after, "Now"), text: flat(after) || "Now", fill: "h-10 bg-accent" },
  ];
  return (
    <div data-draw="screens" className="flex w-full items-end justify-center gap-6">
      {cells.map((c) => (
        <div key={c.key} className="flex flex-col items-center gap-1">
          <span className="text-small text-faint">{c.label}</span>
          <div data-screen={c.key}
            className="flex h-28 w-16 flex-col justify-end rounded-[10px] border border-control bg-surface p-1">
            <div className={`w-full rounded-sm ${c.fill}`} />
          </div>
          <span className="max-w-[7rem] truncate text-small text-fg">{c.text}</span>
        </div>
      ))}
    </div>
  );
}

function Steps({ values }: { values: Record<string, unknown> }) {
  const steps = asList(values.steps ?? values.items ?? values.list).map((s, i) => flat(s) || `Step ${i + 1}`);
  const shown = steps.length ? steps : ["Start", "Done"];
  return (
    <ol data-draw="steps" className="flex w-full flex-wrap items-center justify-center gap-1 px-1">
      {shown.map((s, i) => (
        <li key={`${s}-${i}`} className="flex items-center gap-1">
          {i > 0 ? <span aria-hidden className="h-px w-4 bg-accent" data-step-link="" /> : null}
          <span data-step={i + 1}
            className="inline-flex min-h-7 items-center gap-1 rounded-full border border-control px-2 text-small text-fg">
            <span className="font-mono text-accent">{i + 1}</span>
            <span className="max-w-[8rem] truncate">{s}</span>
          </span>
        </li>
      ))}
    </ol>
  );
}

function AllowedRefused({ values }: { values: Record<string, unknown> }) {
  const allowed = asList(values.allowed ?? values.allow).map(flat).filter(Boolean);
  const refused = asList(values.refused ?? values.deny ?? values.blocked).map(flat).filter(Boolean);
  return (
    <div data-draw="allowed-refused" className="grid w-full grid-cols-2 gap-2 px-1">
      <ul data-allowed="" className="space-y-1">
        {(allowed.length ? allowed : ["allowed"]).map((x) => (
          <li key={x} className="flex items-center gap-1 text-small text-fg">
            <span aria-hidden className="text-accent">✓</span>{x}
          </li>
        ))}
      </ul>
      <ul data-refused="" className="space-y-1">
        {(refused.length ? refused : ["refused"]).map((x) => (
          <li key={x} className="flex items-center gap-1 text-small text-fg">
            <span aria-hidden className="text-danger">✗</span>{x}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ListStates({ values }: { values: Record<string, unknown> }) {
  const raw = asList(values.items ?? values.rows ?? values.list ?? values.states);
  const rows = (raw.length ? raw : Object.entries(values).map(([k, v]) => ({ label: k, state: v })))
    .map((x, i) => {
      const rec = asRecord(x);
      if (rec) return { label: flat(rec.label ?? rec.name ?? rec.title) || `Item ${i + 1}`,
        state: flat(rec.state ?? rec.status ?? rec.value) };
      return { label: flat(x) || `Item ${i + 1}`, state: "" };
    });
  return (
    <ul data-draw="list-states" className="w-full space-y-1 px-1">
      {rows.map((r, i) => (
        <li key={`${r.label}-${i}`} data-row={i + 1}
          className="flex min-w-0 items-center justify-between gap-2 rounded-[7px] border border-line-2 bg-bg px-2 py-1">
          <span className="truncate text-small text-fg">{r.label}</span>
          <span className="shrink-0 font-mono text-small text-accent">{r.state}</span>
        </li>
      ))}
    </ul>
  );
}

function PageOutline({ values }: { values: Record<string, unknown> }) {
  const outline = asList(values.outline ?? values.sections ?? values.headings ?? values.items)
    .map(flat).filter(Boolean);
  const heads = outline.length ? outline : ["Outline"];
  const body = flat(values.body ?? values.title ?? values.page) || heads[0];
  return (
    <div data-draw="page-outline" className="flex h-32 w-full overflow-hidden rounded-[9px] border border-line bg-surface">
      <ol data-outline="" className="w-1/3 space-y-1 border-r border-line-2 p-2">
        {heads.map((h, i) => (
          <li key={`${h}-${i}`} className={`truncate text-small ${i === 0 ? "text-accent" : "text-faint"}`}>{h}</li>
        ))}
      </ol>
      <div className="flex min-w-0 flex-1 flex-col gap-1 p-2">
        <span className="truncate text-small font-semibold text-fg">{body}</span>
        <span className="h-1 w-4/5 rounded-sm bg-fg-2" />
        <span className="h-1 w-full rounded-sm bg-line-2" />
        <span className="h-1 w-3/4 rounded-sm bg-line-2" />
      </div>
    </div>
  );
}

function Drawing({ picture }: { picture: Picture }) {
  const values = picture.values ?? {};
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
  const text = describePicture(picture);
  return (
    <figure data-testid="story-picture" data-template={picture.template} className="m-0 w-full">
      <div aria-hidden className="flex h-[168px] w-full items-center justify-center rounded-[8px] bg-bg p-2">
        <Drawing picture={picture} />
      </div>
      <figcaption className="sr-only" data-testid="story-picture-text">{text}</figcaption>
    </figure>
  );
}
