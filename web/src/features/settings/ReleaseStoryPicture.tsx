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

function rows(p: Picture): { label: string; value: string }[] {
  return Object.entries(p.values ?? {}).flatMap(([k, v]) =>
    Array.isArray(v)
      ? v.map((x, i) => ({ label: `${k.replace(/_/g, " ")} ${i + 1}`, value: flat(x) }))
      : [{ label: k.replace(/_/g, " "), value: flat(v) }]);
}

export function ReleaseStoryPicture({ picture }: { picture: Picture }) {
  const text = describePicture(picture);
  return (
    <figure data-testid="story-picture" data-template={picture.template} className="m-0">
      <div aria-hidden className="grid gap-1 rounded-[8px] border border-line-2 bg-bg p-2 text-[11px]">
        {rows(picture).map((r, i) => (
          <div key={i} className="flex min-w-0 justify-between gap-2">
            <span className="truncate text-faint">{r.label}</span>
            <span className="truncate font-mono text-fg">{r.value}</span>
          </div>
        ))}
      </div>
      <figcaption className="sr-only" data-testid="story-picture-text">{text}</figcaption>
    </figure>
  );
}
