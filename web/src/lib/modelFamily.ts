/**
 * An agent's face: the model family and the vendor a `harness : model` pair is filed under,
 * and the vendor's default face colour. Nothing here is served — it is derived from the
 * pair's names, the same way on every page (PRD-144 "Kit tokens and motion"). Moved out of
 * `features/harness/look.ts` so the kit and every page share one derivation.
 */

/** What an empty or `undeclared` vendor and model read as. Two unknowns are not a company. */
export const UNDECLARED = "undeclared";

/**
 * The model family a pair belongs to: the model name's leading word, digits kept when they
 * are part of the name (`qwen3-coder:30b` → qwen3, `sonnet-4.5` → sonnet, `grok-4` → grok).
 * A leading `claude-` is the vendor, not the family. No model → the harness name. Nothing
 * at all → "undeclared".
 */
export function modelFamily(vendor: string, model: string): string {
  const name = (model || vendor || "").trim().toLowerCase().replace(/^claude-/, "");
  if (!name || name === UNDECLARED) return UNDECLARED;
  const m = /^[a-z]+\d*(?=[^a-z0-9]|$)|^[a-z]+/.exec(name);
  return m ? m[0] : name;
}

const VENDOR_BY_FAMILY: [RegExp, string][] = [
  [/^(sonnet|opus|haiku|fable|claude|anthropic)/, "Anthropic"],
  [/^(gpt|o\d|codex|openai)/, "OpenAI"],
  [/^(grok|xai)/, "xAI"],
  [/^(gemini|google)/, "Google"],
  [/^(qwen|alibaba)/, "Alibaba"],
  [/^deepseek/, "DeepSeek"],
  [/^(composer|auto|cursor)/, "Cursor"],
  [/^(llama)/, "Meta"],
  [/^(mistral|codestral|devstral)/, "Mistral"],
];

/**
 * Harness and company spellings, lower-cased: every key of the backend's
 * `_CANONICAL_VENDOR` (`backend/app/services/fleet.py`, behind `canonical_vendor()`).
 * A new pair there is an entry here, or that harness's agents lose their face.
 */
export const VENDOR_BY_HARNESS: Record<string, string> = {
  grok: "xAI",
  xai: "xAI",
  claude: "Anthropic",
  anthropic: "Anthropic",
  agy: "Google",
  google: "Google",
  "qwen-code": "Alibaba",
  alibaba: "Alibaba",
  dsh: "DeepSeek",
  deepseek: "DeepSeek",
  "cursor-agent": "Cursor",
  cursor: "Cursor",
  codex: "OpenAI",
  openai: "OpenAI",
  gbagent: "Graphban",
};

/**
 * Who makes the model: from the model family first, then the harness, else the harness
 * name. An empty or `undeclared` pair is "undeclared" — a missing field is not a company.
 */
export function modelVendor(vendor: string, model: string): string {
  const fam = modelFamily(vendor, model);
  for (const [re, name] of VENDOR_BY_FAMILY) if (re.test(fam)) return name;
  const key = (vendor || "").trim().toLowerCase();
  if (!key || key === UNDECLARED) return UNDECLARED;
  if (key.startsWith("grok-")) return "xAI";
  if (key.startsWith("gemini-")) return "Google";
  return VENDOR_BY_HARNESS[key] ?? vendor.trim();
}

/**
 * Default face colour per vendor, as references to `--color-face-*` in `index.css` — never
 * a hex here. No face may equal an `st-*` state token (`__tests__/kit-colors.test.ts`).
 */
export const FACE_BY_VENDOR: Record<string, string> = {
  Anthropic: "var(--color-face-anthropic)",
  OpenAI: "var(--color-face-openai)",
  xAI: "var(--color-face-xai)",
  Google: "var(--color-face-google)",
  Alibaba: "var(--color-face-alibaba)",
  DeepSeek: "var(--color-face-deepseek)",
  Cursor: "var(--color-face-cursor)",
  Meta: "var(--color-face-meta)",
  Mistral: "var(--color-face-mistral)",
  Graphban: "var(--color-face-graphban)",
  [UNDECLARED]: "var(--color-face-undeclared)",
};

/** The default face colour for a pair; a vendor with no face of its own reads as undeclared. */
export function faceColor(vendor: string, model: string): string {
  return FACE_BY_VENDOR[modelVendor(vendor, model)] ?? FACE_BY_VENDOR[UNDECLARED]!;
}
