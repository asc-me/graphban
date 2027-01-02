import { cn } from "@/lib/cn";

/** The eight things agents may do over a link, in display order (GRPH-P174). Mirrors
 *  `backend/app/services/link_actions.py`, which is the one place the server spells them out. */
export interface LinkActionDef {
  key: string;
  name: string;
  about: string;
  needs: string | null;
  group: "Read" | "Open" | "Change";
}

export const LINK_ACTIONS: LinkActionDef[] = [
  { key: "read_prds", name: "Read PRDs", about: "See the other project's PRDs and their sections.", needs: null, group: "Read" },
  { key: "read_tickets", name: "Read tickets", about: "See the other project's tickets and their status.", needs: null, group: "Read" },
  { key: "read_specs", name: "Read specs", about: "See the other project's specs and contracts.", needs: null, group: "Read" },
  { key: "open_prds", name: "Open PRDs", about: "Start a PRD in the other project.", needs: null, group: "Open" },
  { key: "open_tickets", name: "Open tickets", about: "File a ticket in the other project.", needs: null, group: "Open" },
  { key: "wait_on_tickets", name: "Make tickets wait", about: "Make one of their own tickets wait on a ticket there.", needs: "read_tickets", group: "Open" },
  { key: "edit_prds", name: "Edit PRDs", about: "Change the PRDs they opened.", needs: "open_prds", group: "Change" },
  { key: "edit_tickets", name: "Edit tickets", about: "Change the tickets they opened.", needs: "open_tickets", group: "Change" },
];

export const ALL_LINK_ACTIONS: string[] = LINK_ACTIONS.map((a) => a.key);

const NAME = Object.fromEntries(LINK_ACTIONS.map((a) => [a.key, a.name])) as Record<string, string>;

export const linkActionName = (key: string) => NAME[key] ?? key;

/** `actions` with `action` off and everything that needs it off too. */
export function turnOff(actions: string[], action: string): string[] {
  const on = new Set(actions.filter((a) => a !== action));
  let changed = true;
  while (changed) {
    changed = false;
    for (const def of LINK_ACTIONS) {
      if (def.needs && on.has(def.key) && !on.has(def.needs)) {
        on.delete(def.key);
        changed = true;
      }
    }
  }
  return ALL_LINK_ACTIONS.filter((a) => on.has(a));
}

/** `actions` with `action` on. Its own need must already be on, or it stays off. */
function turnOn(actions: string[], action: string): string[] {
  const def = LINK_ACTIONS.find((a) => a.key === action);
  if (!def || (def.needs && !actions.includes(def.needs))) return actions;
  return ALL_LINK_ACTIONS.filter((a) => a === action || actions.includes(a));
}

export type LinkLists = { forward: string[]; back: string[] };

function Switch({
  on, disabled, label, onToggle, testId,
}: { on: boolean; disabled: boolean; label: string; onToggle: () => void; testId: string }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={label}
      disabled={disabled}
      data-testid={testId}
      onClick={onToggle}
      className={cn(
        "relative h-5 w-9 shrink-0 rounded-full border border-control transition-colors",
        "disabled:cursor-not-allowed disabled:opacity-50",
        on ? "bg-st-done/70" : "bg-surface-3",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "absolute top-0.5 h-3.5 w-3.5 rounded-full bg-fg transition-all",
          on ? "left-[18px]" : "left-0.5",
        )}
      />
    </button>
  );
}

/**
 * The action table: grouped Read, Open, Change, a name and one line for each action, and a switch
 * for each direction (GRPH-3677). The link page and Triage both render it.
 *
 * - Turning an action off turns off and disables what needs it.
 * - `asked` is the request being answered: an action not asked for is off and disabled, so the
 *   answering owner can trim but never widen.
 * - `heldOff` names the rule that holds an action off; it is off, disabled and says so.
 * Wide tables do not scroll sideways: below `sm` each row stacks its name above its two switches,
 * and each switch keeps its direction label.
 */
export function LinkActionsList({
  value, onChange, forwardLabel, backLabel, asked, heldOff, locked, disabled = false,
}: {
  value: LinkLists;
  onChange: (next: LinkLists) => void;
  /** Column head for the forward list, e.g. "CORE in LEDG". */
  forwardLabel: string;
  backLabel: string;
  asked?: LinkLists;
  heldOff?: { forward?: Record<string, string>; back?: Record<string, string> };
  /** Switches this person may not change, with the line that says who can (GRPH-3679). */
  locked?: { forward?: Record<string, string>; back?: Record<string, string> };
  disabled?: boolean;
}) {
  const sides = [
    { side: "forward" as const, label: forwardLabel },
    { side: "back" as const, label: backLabel },
  ];
  const groups = ["Read", "Open", "Change"] as const;
  return (
    <div data-testid="link-actions" className="w-full max-w-full rounded-[11px] border border-line-2 bg-surface-2">
      <div className="hidden grid-cols-[minmax(0,1fr)_7rem_7rem] gap-x-3 border-b border-line-2 px-3 py-2 text-small font-medium uppercase tracking-wide text-faint sm:grid">
        <span>Action</span>
        {sides.map((s) => <span key={s.side} className="break-words">{s.label}</span>)}
      </div>
      {groups.map((group) => (
        <section key={group} aria-label={group} className="border-b border-line-2 last:border-b-0">
          <h3 className="px-3 pt-2 text-small font-medium uppercase tracking-wide text-faint">{group}</h3>
          <ul>
            {LINK_ACTIONS.filter((a) => a.group === group).map((a) => (
              <li
                key={a.key}
                data-testid={`link-action-${a.key}`}
                className="grid grid-cols-1 gap-x-3 gap-y-1.5 px-3 py-2 sm:grid-cols-[minmax(0,1fr)_7rem_7rem] sm:items-center"
              >
                <div className="min-w-0">
                  <div className="text-body font-medium text-fg">{a.name}</div>
                  <div className="text-[12px] text-faint">{a.about}</div>
                </div>
                {sides.map(({ side, label }) => {
                  const list = value[side];
                  const on = list.includes(a.key);
                  const rule = heldOff?.[side]?.[a.key];
                  const notAsked = !!asked && !asked[side].includes(a.key);
                  const needsOff = !!a.needs && !list.includes(a.needs);
                  const lockedWhy = locked?.[side]?.[a.key];
                  const off = disabled || !!rule || notAsked || needsOff || !!lockedWhy;
                  const why = rule
                    ? `Held off by the rule ${rule}`
                    : notAsked
                      ? "Not asked for"
                      : needsOff
                        ? `Needs ${NAME[a.needs!]}`
                        : lockedWhy ?? "";
                  return (
                    <div key={side} className="min-w-0">
                      <label className="flex items-center gap-2 text-[12px] text-muted">
                        <Switch
                          on={on && !rule && !notAsked}
                          disabled={off}
                          testId={`switch-${a.key}-${side}`}
                          label={`${a.name}, ${label}`}
                          onToggle={() =>
                            onChange({
                              ...value,
                              [side]: on ? turnOff(list, a.key) : turnOn(list, a.key),
                            })
                          }
                        />
                        <span className="min-w-0 break-words sm:sr-only">{label}</span>
                      </label>
                      {why && off && !disabled && (
                        <div className="mt-0.5 text-[11.5px] text-faint">{why}</div>
                      )}
                    </div>
                  );
                })}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
