import { Activity, BarChart3, BookOpen, Brain, Building2, ChartLine, ChevronDown, ChevronsUpDown, ClipboardCheck, Gauge, GitBranch, GitFork, Hammer, History, Layers, LayoutGrid, Link as LinkIcon, ListChecks, Map, MessageSquare, PanelLeftClose, PanelLeftOpen, Plug, PlayCircle, Radar, Radio, Server, Settings, ShieldCheck, Star, Timer, Users, UsersRound, Workflow } from "lucide-react";
import * as React from "react";
import { Link, NavLink, useLocation, useNavigate, useSearchParams } from "react-router-dom";

import { ProjectSwitcher, ProjectTile } from "@/components/shell/ProjectSwitcher";
import { useProjectCtx } from "@/features/ProjectContext";
import { LEVELS } from "@/features/rules/levels";
import { CloudOrgLinkDialog, onOrgWindowRequested } from "@/features/settings/CloudOrgLinkDialog";
import { cn } from "@/lib/cn";
import {
  hasSendingRepository,
  useContributions,
  useCounts,
  useGitops,
  useIsPlatformAdmin,
  useLive,
  useOrgs,
  useSyncStatus,
  useWaitingOnYou,
} from "@/lib/queries";
import type { CountsInclude, ShellCounts } from "@/lib/types";
import { adminPath, consoleHref, orgPath, projectPath, settingsPath, tagFromPath, usableHttpUrl, viewSegment } from "@/lib/routes";
import { formatCount } from "@/lib/format";

/**
 * The counts a badge reads: the shell's `/counts` (GRPH-P59 §D4, GRPH-1132, GRPH-2143), plus
 * `review_unsigned` from `GET /projects/{id}/waiting-on-you` (GRPH-2342) — the items in review
 * that a sign-off moves on, which `/counts` does not carry.
 */
type BadgeCounts = Partial<ShellCounts> & { review_unsigned?: number; rule_proposals?: number };
/** The field each page's badge restates. */
type CountKey = Extract<keyof BadgeCounts,
  "triage_waiting" | "agents_online" | "live_agents" | "memory_to_review" | "review" | "review_unsigned" | "rule_proposals">;
type Page = {
  view: string;
  icon: React.ReactNode;
  label: string;
  /** One line under the label in a flyout (`Sidebar Nav.dc.html`). */
  desc: string;
  count?: CountKey;
  /** Read when `count` is absent from the payload: a server that predates GRPH-2143. */
  fallback?: CountKey;
  /** What the badge counts, for its tooltip and `aria-label` ("open items"). Required with
   *  `count`: a bare number in a sidebar does not say what it is (GRPH-2143). */
  measure?: string;
  /** `measure` for a count of exactly 1 ("1 agent online", not "1 agents online"). */
  measureOne?: string;
  /** Shown after the number ("2 online"). */
  suffix?: string;
  /** The count reads as presence ("2 live"), so it is green. */
  live?: boolean;
  hostedOnly?: boolean;
  /** Shown only when a repository in the project sends work to another one (GRPH-3565). */
  contributionsOnly?: boolean;
  /** A muted dot when this count is above zero, never a number (Live). */
  dot?: CountKey;
  dotFallback?: CountKey;
};

/**
 * The only pages allowed a numeric badge: counts that ask a person to act (GRPH-2326).
 * Adding a page with `count` that is not listed here fails nav-badges.test.tsx.
 *
 * Triage reads `triage_waiting`: the Triage page's own "waiting" number (requests + blockers +
 * collisions), the same integer Home's Triage tile shows (GRPH-2352). It read `triage_new`
 * (untriaged requests) before, and so said 0 above a page with 112 blockers and collisions
 * waiting. The server holds the blocker and collision part between changes, so asking for it
 * on every route stays a bounded read (GRPH-431). A null (a source failed) draws no badge.
 *
 * Review-unsigned sits on Tracker, whose Review column those items are in — the same place
 * Home's "Waiting on you" entry links to. It is the only number Tracker carries.
 *
 * Rules counts open recommendations: an agent files them, and only a person decides them.
 */
export const NUMERIC_BADGE_PAGES: readonly string[] = ["triage", "tracker", "rules", "memory"];
/** What the sidebar's counts read asks for beyond the plain read: Triage's number. */
const SHELL_COUNTS: readonly CountsInclude[] = ["triage_waiting"];
type Section = "plan" | "build" | "observe";
type SectionDef = { key: Section; label: string; icon: React.ReactNode; pages: Page[] };

/**
 * Plan / Build / Observe (GRPH-940), one list for hosted and self-host (GRPH-1141), grouped
 * and ordered as decided in GRPH-P59 §D2 (GRPH-1142). A view is the path segment after the
 * project: `/p/GRPH/tracker` hosted, `/tracker` self-host. Dashboard is not one of them: it
 * is the project home, rendered above the sections (GRPH-1066). MCP Tools is hosted only —
 * self-host keeps it under Settings.
 */
export const SECTIONS: SectionDef[] = [
  {
    key: "plan", label: "Plan", icon: <ClipboardCheck size={16} />, pages: [
      { view: "triage", icon: <Radar size={15} />, label: "Triage", desc: "Overlaps and duplicates before work starts", count: "triage_waiting", measure: "items waiting in Triage", measureOne: "item waiting in Triage" },
      { view: "tracker", icon: <ListChecks size={15} />, label: "Tracker", desc: "One linear stream of work", count: "review_unsigned", measure: "items in Review waiting for a sign-off", measureOne: "item in Review waiting for a sign-off" },
      { view: "requests", icon: <Star size={15} />, label: "Requests", desc: "Submissions from the public form" },
      { view: "prds", icon: <BarChart3 size={15} />, label: "Specs", desc: "Specs, the preamble and set constraints" },
      { view: "roadmap", icon: <Map size={15} />, label: "Roadmap", desc: "MVP → Post-MVP → Later" },
    ],
  },
  {
    key: "build", label: "Build", icon: <Hammer size={16} />, pages: [
      { view: "links", icon: <LinkIcon size={15} />, label: "Links", desc: "Typed relations between items and requests" },
      { view: "code", icon: <Workflow size={15} />, label: "Code graph", desc: "Modules, files and symbols agents changed" },
      { view: "stack", icon: <Layers size={15} />, label: "Stack", desc: "Languages, frameworks and services" },
      { view: "rules", icon: <GitBranch size={15} />, label: "Rules", desc: "What may move work, and what holds each rule", count: "rule_proposals", measure: "rule recommendations to decide", measureOne: "rule recommendation to decide" },
      { view: "mcp-tools", icon: <Plug size={15} />, label: "MCP Tools", desc: "How agents connect and call tools", hostedOnly: true },
      { view: "fleet", icon: <Users size={15} />, label: "Fleet", desc: "Who works here and what they spawn as" },
      { view: "outposts", icon: <Server size={15} />, label: "Outposts", desc: "Machines your agents run on" },
      { view: "contributions", icon: <GitFork size={15} />, label: "Contributions", desc: "Finished tickets ready to send to a target", contributionsOnly: true },
    ],
  },
  {
    key: "observe", label: "Observe", icon: <Activity size={16} />, pages: [
      { view: "memory", icon: <Brain size={15} />, label: "Memory", desc: "Candidates waiting to be published", count: "memory_to_review", fallback: "review", measure: "memories to decide in Memory", measureOne: "memory to decide in Memory" },
      { view: "lessons", icon: <BookOpen size={15} />, label: "Lessons", desc: "Published memory, scored for usefulness" },
      { view: "activity", icon: <History size={15} />, label: "Activity", desc: "Every accepted mutation, attributed" },
      { view: "live", icon: <Radio size={15} />, label: "Live", desc: "Who is on the project right now", dot: "agents_online", dotFallback: "live_agents", measure: "agents live", measureOne: "agent live" },
      { view: "runs", icon: <PlayCircle size={15} />, label: "Runs", desc: "Every supervisor drain on this box" },
      { view: "harness", icon: <Gauge size={15} />, label: "Harness", desc: "Which agent can review which change" },
      { view: "impact", icon: <ChartLine size={15} />, label: "Impact", desc: "What the gates caught and what got fixed" },
      { view: "flow", icon: <Timer size={15} />, label: "Flow", desc: "Where build time goes, ready to merged" },
    ],
  },
];

/** The section that owns the current page, in either URL shape. Null on Dashboard, Settings, … */
export function sectionFromPath(pathname: string): Section | null {
  const view = viewSegment(pathname);
  return SECTIONS.find((s) => s.pages.some((p) => p.view === view))?.key ?? null;
}

/** Remembered per browser until the per-user server store (GRPH-1133) exists. */
export const SIDEBAR_STORAGE_KEY = "gb.sidebar.collapsed";

export function readSidebarCollapsed(): boolean {
  try {
    return localStorage.getItem(SIDEBAR_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

/** `[` belongs to whatever is being typed into, never to the sidebar. */
function isTypingTarget(t: EventTarget | null): boolean {
  if (!(t instanceof HTMLElement)) return false;
  return /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable;
}

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** Below this the sidebar opens over the page instead of beside it (GRPH-3609). */
const PHONE_QUERY = "(max-width: 767px)";

function usePhoneWidth(): boolean {
  const [phone, setPhone] = React.useState(
    () => typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(PHONE_QUERY).matches,
  );
  React.useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia(PHONE_QUERY);
    const on = () => setPhone(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return phone;
}

const EASE = "cubic-bezier(.2,.8,.2,1)";

function badgeCount(page: Page, counts: BadgeCounts | undefined): number | undefined {
  const key = page.count ?? page.dot;
  if (!key || !counts) return undefined;
  const fb = page.count ? page.fallback : page.dotFallback;
  const n = counts[key] ?? (fb ? counts[fb] : undefined);
  return typeof n === "number" ? n : undefined;
}

/**
 * A page's badge text, or undefined when there is no number to show. Absent is not zero:
 * while the counts load, after a failed read, or from a server without the field, nothing
 * renders — a `0` is drawn only when a read succeeded and said 0.
 *
 * A badge is only ever a number that needs attention — open items, people waiting, who is
 * online now — never a lifetime total like every agent ever registered (GRPH-2143).
 */
export function badgeText(page: Page, counts: BadgeCounts | undefined): string | undefined {
  const n = badgeCount(page, counts);
  if (n === undefined) return undefined;
  // Live: a muted dot when anything is live, never a number.
  if (page.dot) return n > 0 ? "•" : undefined;
  const text = formatCount(n);
  return page.suffix ? `${text} ${page.suffix}` : text;
}

/** The badge's tooltip and `aria-label`: the number and what it counts ("12 open items"). */
export function badgeLabel(page: Page, counts: BadgeCounts | undefined): string | undefined {
  const n = badgeCount(page, counts);
  if (n === undefined) return undefined;
  const measure = n === 1 && page.measureOne ? page.measureOne : page.measure;
  return `${formatCount(n)} ${measure ?? page.label.toLowerCase()}`;
}

/** The sidebar's counts with `review_unsigned` (GRPH-2342's read) added when it was read. */
export function withReviewUnsigned(counts: BadgeCounts | undefined, reviewUnsigned: number | undefined): BadgeCounts | undefined {
  if (typeof reviewUnsigned !== "number") return counts;
  return { ...(counts ?? {}), review_unsigned: reviewUnsigned };
}

/** The same read's `rule_proposals`. An older server does not send it: no number, never a 0. */
export function withRuleProposals(counts: BadgeCounts | undefined, open: number | undefined): BadgeCounts | undefined {
  if (typeof open !== "number") return counts;
  return { ...(counts ?? {}), rule_proposals: open };
}

/**
 * The sidebar's counts, with `agents_online` restated from the page on screen when that page
 * shows its own online number (GRPH-2209). Live polls its own read on its own clock, and
 * `/counts` is a second read on a second clock — so the walk saw "ONLINE 2" beside a badge
 * reading "1 live". On Live the dot reads the very query the page renders from (same React
 * Query key, so the same cached payload in the same render); everywhere else `/counts`.
 */
export function withPageOnline(counts: ShellCounts | undefined, pageOnline: number | undefined): BadgeCounts | undefined {
  if (typeof pageOnline !== "number") return counts;
  return { ...(counts ?? {}), agents_online: pageOnline };
}

type Tip = { group?: string; label: string; meta?: string; live?: boolean; top: number };
type Fly = { key: Section; top: number; trigger: HTMLElement };

/**
 * The sidebar: 216px expanded or a 60px icon rail, toggled from its footer or with `[`
 * (GRPH-P59 §D1). One component for hosted and self-host and every route.
 *
 * The Admin row renders for `owner` and `admin` only, and for a `member` it is **absent** —
 * not greyed, not a permission error (PRD-21 rev2). `authz.require_org_admin` is the same
 * gate server-side, so this hides nothing the API would have allowed. Self-host has no org
 * to administer and so no Admin row.
 */
export function LeftNav({ hosted = false }: { hosted?: boolean }) {
  const { active, activeId } = useProjectCtx();
  // Badge numbers only — never the collections (GRPH-431). The review count is candidates
  // PLUS anything auto-published without them (AL-287), summed server-side.
  // `triage_waiting` is the Triage badge's number (GRPH-2352); asking for it shares Home's
  // cache entry, so the badge and Home's tile are one payload.
  const countsQ = useCounts(activeId, SHELL_COUNTS);
  // A failed refetch keeps the last data; a failed read still shows no number.
  const shellCounts = countsQ.isError ? undefined : countsQ.data;
  // Live shows its own online number; on that page the Live dot reads it from the page's own
  // query, not from `/counts` (GRPH-2209). Fleet carries no badge (GRPH-2326). Disabled (no
  // project id) elsewhere, so no route pays for a read it does not render.
  const { pathname } = useLocation();
  const [search] = useSearchParams();
  const onView = viewSegment(pathname);
  const liveQ = useLive(onView === "live" ? activeId : undefined, search.get("user"));
  const pageOnline = onView === "live" ? liveQ.data?.online_agents : undefined;
  // Review-unsigned (GRPH-2326): the same read and cache key as Home's "Waiting on you" row,
  // so the two cannot show different numbers. A failed read shows no number, never a 0.
  const waitQ = useWaitingOnYou(activeId);
  const reviewUnsigned = waitQ.isError ? undefined : waitQ.data?.review_unsigned;
  const counts = withRuleProposals(
    withReviewUnsigned(withPageOnline(shellCounts, pageOnline), reviewUnsigned),
    waitQ.isError ? undefined : waitQ.data?.rule_proposals,
  );
  const contributionsQ = useContributions(activeId);
  const showContributions = contributionsQ.isSuccess
    && hasSendingRepository(contributionsQ.data?.contributions);
  const { data: orgs = [] } = useOrgs(hosted);
  const org = hosted ? (orgs[0] ?? null) : null;
  const canAdminister = org?.role === "owner" || org?.role === "admin";
  // 404 (the non-admin case) resolves as an error, so this is false for tenants.
  const { data: adminMe } = useIsPlatformAdmin();
  const isPlatformAdmin = !!adminMe?.is_platform_admin;
  const [orgDialogOpen, setOrgDialogOpen] = React.useState(false);
  // The tour's Link to an org → opens this window (GRPH-1564).
  React.useEffect(() => onOrgWindowRequested(() => setOrgDialogOpen(true)), []);
  // The URL is the project, and it is known before the project list answers.
  const homeTag = hosted ? (active?.tag ?? tagFromPath(pathname)) : null;
  const current = sectionFromPath(pathname);
  const view = viewSegment(pathname);

  // On a phone the sidebar starts collapsed whatever was saved for a wide screen, and a
  // toggle there is not saved: a person's wide-screen choice stays theirs (GRPH-3609).
  const phone = usePhoneWidth();
  const phoneRef = React.useRef(phone);
  phoneRef.current = phone;
  const [collapsed, setCollapsed] = React.useState(() => phone || readSidebarCollapsed());
  const firstWidth = React.useRef(true);
  React.useEffect(() => {
    if (firstWidth.current) {
      firstWidth.current = false;
      return;
    }
    setCollapsed(phone || readSidebarCollapsed());
  }, [phone]);
  // Expanded, the sections are an accordion: one folded out at a time, or none.
  const [open, setOpen] = React.useState<Section | null>(current);
  const [tip, setTip] = React.useState<Tip | null>(null);
  // The project switcher's menu suppresses rail labels, as an open flyout does.
  const [menus, setMenus] = React.useState(0);
  // Collapsed rail only. One flyout at a time: the section it lists, where it sits, and what opened it.
  const [fly, setFly] = React.useState<Fly | null>(null);
  // Kept after close so the flyout fades out with its content rather than emptying first.
  const [flyShown, setFlyShown] = React.useState<Fly | null>(null);
  const asideRef = React.useRef<HTMLElement>(null);
  const flyRef = React.useRef<HTMLDivElement>(null);
  const reduce = prefersReducedMotion();

  // Landing in a section folds it out, and the others up. Dashboard leaves the accordion as it was.
  React.useEffect(() => {
    if (current) setOpen(current);
  }, [current]);

  const closeFly = React.useCallback(() => setFly(null), []);

  const openFly = (key: Section, trigger: HTMLElement) => {
    setTip(null);
    if (fly?.key === key) return closeFly();
    const box = asideRef.current?.getBoundingClientRect();
    const r = trigger.getBoundingClientRect();
    const next = { key, trigger, top: Math.max(8, r.top - (box?.top ?? 0) - 8) };
    setFly(next);
    setFlyShown(next);
  };

  // Keep the open flyout inside the sidebar and the viewport.
  React.useLayoutEffect(() => {
    if (!fly || !flyRef.current || !asideRef.current) return;
    const box = asideRef.current.getBoundingClientRect();
    const room = Math.min(box.height, window.innerHeight - box.top);
    const h = flyRef.current.offsetHeight;
    const top = Math.max(8, Math.min(fly.top, room - h - 8));
    if (top !== fly.top) {
      const next = { ...fly, top };
      setFly(next);
      setFlyShown(next);
    }
  }, [fly]);

  // Esc or a press anywhere outside the sidebar closes it.
  React.useEffect(() => {
    if (!fly) return;
    function onKey(e: KeyboardEvent) {
      if (e.key !== "Escape" || !fly) return;
      // Back to the row or icon that opened it, so the keyboard does not lose its place.
      fly.trigger.focus();
      closeFly();
    }
    function onDown(e: MouseEvent) {
      if (!asideRef.current?.contains(e.target as Node)) closeFly();
    }
    window.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onDown);
    };
  }, [fly, closeFly]);

  const toggle = React.useCallback(() => {
    setTip(null);
    setFly(null);
    setCollapsed((c) => {
      const next = !c;
      try {
        if (!phoneRef.current) localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? "1" : "0");
      } catch {
        // Private mode: the toggle still works for this page.
      }
      return next;
    });
  }, []);

  React.useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key !== "[" || e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented) return;
      if (isTypingTarget(e.target)) return;
      toggle();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [toggle]);

  // Phone: Escape closes the open overlay.
  const overlay = phone && !collapsed;
  React.useEffect(() => {
    if (!overlay) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape" && !e.defaultPrevented) toggle();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [overlay, toggle]);

  const meta = (p: Page) => badgeText(p, counts);
  const metaLabel = (p: Page) => badgeLabel(p, counts);
  const viewPath = (v: string) =>
    hosted ? (homeTag ? projectPath(homeTag, v) : `/${v}`) : `/${v}`;
  const dashboardPath = hosted ? (homeTag ? projectPath(homeTag) : null) : "/home";
  const sections = SECTIONS.map((s) => ({
    ...s,
    pages: s.pages.filter(
      (p) => (hosted || !p.hostedOnly) && (!p.contributionsOnly || showContributions),
    ),
  }));
  const onMenu = (open: boolean) => setMenus((n) => Math.max(0, n + (open ? 1 : -1)));
  // A missing console URL drops these links. Passing an empty href would make
  // NavItem fall through to an in-app route that does not exist.
  const adminConsole = consoleHref(adminPath());
  const orgConsole = consoleHref(orgPath());
  const operatorConsole = consoleHref("/operator");

  const tipProps = (t: Omit<Tip, "top">) => {
    const show = (e: React.SyntheticEvent<HTMLElement>) => {
      const box = asideRef.current?.getBoundingClientRect();
      const r = e.currentTarget.getBoundingClientRect();
      setTip({ ...t, top: r.top - (box?.top ?? 0) + r.height / 2 });
    };
    const hide = () => setTip(null);
    return { onMouseEnter: show, onFocus: show, onMouseLeave: hide, onBlur: hide };
  };

  const fade = reduce ? undefined : `opacity 180ms ${EASE}`;
  const slide = reduce ? undefined : `opacity 180ms ${EASE}, transform 240ms ${EASE}`;
  const tipOn = !!tip && collapsed && menus === 0 && !fly;
  const trigger = (s: SectionDef, t?: TipHandlers) => ({
    "aria-haspopup": "dialog" as const,
    "aria-expanded": fly?.key === s.key,
    "data-open": fly?.key === s.key ? "true" : undefined,
    onClick: (e: React.MouseEvent<HTMLButtonElement>) => openFly(s.key, e.currentTarget),
    ...t,
  });

  return (
    <>
    {phone && (
      // Phone: the rail keeps its 60px in the row; the open sidebar floats over the page.
      <div aria-hidden="true" className="w-[60px] flex-none" />
    )}
    {overlay && (
      <button
        type="button"
        aria-label="Close sidebar"
        data-testid="sidebar-backdrop"
        onClick={toggle}
        className="absolute inset-0 z-30 bg-black/50"
      />
    )}
    <aside
      ref={asideRef}
      aria-label="Sidebar"
      data-collapsed={collapsed ? "true" : "false"}
      data-overlay={overlay ? "true" : undefined}
      style={{
        width: collapsed ? 60 : 216,
        transition: reduce ? "none" : `width 240ms ${EASE}`,
        ...(phone ? { position: "absolute", top: 0, bottom: 0, left: 0, zIndex: overlay ? 40 : 20 } : null),
      }}
      className={cn(
        "border-r border-line",
        phone ? "bg-surface" : "relative flex-none bg-[rgba(9,11,13,0.5)]",
      )}
    >
      <div className="absolute inset-0 overflow-hidden">
        {/* Rail */}
        <div
          data-layer="rail"
          aria-hidden={!collapsed}
          inert={!collapsed}
          style={{ opacity: collapsed ? 1 : 0, transition: fade }}
          className={cn(
            "absolute inset-y-0 left-0 flex w-[60px] flex-col items-center gap-0.5 overflow-y-auto py-3",
            !collapsed && "pointer-events-none",
          )}
        >
          <ProjectEntry variant="tile" orgName={org?.name} hosted={hosted} onOpenChange={onMenu} tipProps={tipProps({ label: "Switch project" })} />
          {dashboardPath && (
            <RailLink to={dashboardPath} end tour="dashboard" label="Dashboard" icon={<LayoutGrid size={16} />} tipProps={tipProps({ label: "Dashboard" })} />
          )}
          {sections.map((s) =>
            s.key === current ? (
              <React.Fragment key={s.key}>
                <RailDivider />
                {s.pages.map((p) => (
                  <RailLink
                    key={p.view}
                    to={viewPath(p.view)}
                    tour={p.view}
                    label={p.label}
                    icon={React.cloneElement(p.icon as React.ReactElement<{ size?: number }>, { size: 16 })}
                    current={p.view === view}
                    tipProps={tipProps({
                      group: s.label.toUpperCase(),
                      label: p.label,
                      meta: meta(p),
                      live: p.live,
                    })}
                  />
                ))}
                <RailDivider />
              </React.Fragment>
            ) : (
              <button
                key={s.key}
                type="button"
                aria-label={s.label}
                {...trigger(s, tipProps({ label: s.label, meta: "›" }))}
                className={cn(RAIL_BTN, "data-[open=true]:bg-surface-3 data-[open=true]:text-fg")}
              >
                {s.icon}
              </button>
            ),
          )}
          <div className="mt-auto" />
          {hosted ? (
            orgConsole && (
              <RailLink href={orgConsole} label="Organization" icon={<Building2 size={16} />} tipProps={tipProps({ label: "Organization" })} />
            )
          ) : (
            <OrgRailIcon
              projectId={activeId}
              onOpenDialog={() => setOrgDialogOpen(true)}
              tipProps={tipProps({ label: "Organization" })}
            />
          )}
          {canAdminister && adminConsole && (
            <RailLink href={adminConsole} label="Admin" icon={<UsersRound size={16} />} tipProps={tipProps({ label: "Admin" })} />
          )}
          <RailLink to="/usage" label="Usage" icon={<ChartLine size={16} />} tipProps={tipProps({ label: "Usage" })} />
          {isPlatformAdmin && operatorConsole && (
            <RailLink href={operatorConsole} label="Operator" icon={<ShieldCheck size={16} />} tipProps={tipProps({ label: "Operator" })} />
          )}
          <RailLink to={viewPath("feedback-kit")} label="Feedback Kit" icon={<MessageSquare size={16} />} tipProps={tipProps({ label: "Feedback Kit" })} />
          <RailLink to="/settings" label="Settings" icon={<Settings size={16} />} tipProps={tipProps({ label: "Settings" })} />
          <RailDivider />
          <button
            type="button"
            onClick={toggle}
            aria-label="Expand sidebar"
            {...tipProps({ label: "Expand sidebar", meta: "[" })}
            className={RAIL_BTN}
          >
            <PanelLeftOpen size={16} />
          </button>
        </div>

        {/* Expanded */}
        <div
          data-layer="expanded"
          aria-hidden={collapsed}
          inert={collapsed}
          style={{
            opacity: collapsed ? 0 : 1,
            transform: collapsed ? "translateX(-48px)" : "none",
            transition: slide,
          }}
          className={cn(
            "absolute inset-y-0 left-0 flex w-[216px] flex-col overflow-y-auto px-3 py-4",
            collapsed && "pointer-events-none",
          )}
        >
          <ProjectEntry variant="card" orgName={org?.name} hosted={hosted} onOpenChange={onMenu} />

          <nav aria-label="Project" className="mt-4 flex flex-col gap-0.5">
            {dashboardPath && (
              <NavItem to={dashboardPath} label="Dashboard" end dashboard tour="dashboard" />
            )}
            {sections.map((s) => {
              const isOpen = open === s.key;
              return (
                <React.Fragment key={s.key}>
                  <SectionHeader
                    label={s.label}
                    expanded={isOpen}
                    controls={`nav-${s.key}`}
                    reduce={reduce}
                    onToggle={() => setOpen((o) => (o === s.key ? null : s.key))}
                  />
                  {/* Always mounted so the rows can animate; closed, it is inert. */}
                  <div
                    id={`nav-${s.key}`}
                    data-inline={isOpen ? "open" : "closed"}
                    aria-hidden={!isOpen}
                    inert={!isOpen}
                    style={{
                      display: "grid",
                      gridTemplateRows: isOpen ? "1fr" : "0fr",
                      opacity: isOpen ? 1 : 0,
                      transition: reduce ? "none" : `grid-template-rows 240ms ${EASE}, opacity 180ms ${EASE}`,
                    }}
                  >
                    <div className="flex min-h-0 flex-col gap-0.5 overflow-hidden pl-2">
                      {s.pages.map((p) => (
                        <NavItem
                          key={p.view}
                          to={viewPath(p.view)}
                          tour={p.view}
                          icon={p.icon}
                          label={p.label}
                          count={meta(p)}
                          countLabel={metaLabel(p)}
                          live={p.live}
                        />
                      ))}
                    </div>
                  </div>
                </React.Fragment>
              );
            })}
          </nav>

          <div className="mt-auto flex flex-col gap-0.5 border-t border-line pt-2.5">
            {hosted ? (
              orgConsole && <NavItem href={orgConsole} icon={<Building2 size={15} />} label="Organization" utility tour="org" />
            ) : (
              <OrgRailItem projectId={activeId} onOpenDialog={() => setOrgDialogOpen(true)} />
            )}
            {canAdminister && adminConsole && (
              <NavItem href={adminConsole} icon={<UsersRound size={15} />} label="Admin" utility />
            )}
            <NavItem to="/usage" icon={<ChartLine size={15} />} label="Usage" utility />
            {isPlatformAdmin && operatorConsole && <NavItem href={operatorConsole} icon={<ShieldCheck size={15} />} label="Operator" utility />}
            <NavItem to={viewPath("feedback-kit")} icon={<MessageSquare size={15} />} label="Feedback Kit" utility />
            <NavItem to="/settings" icon={<Settings size={15} />} label="Settings" utility />
            <div className="my-1.5 border-t border-line" />
            <button
              type="button"
              onClick={toggle}
              title="Collapse to icons"
              className="flex items-center gap-2.5 rounded-[9px] h-[29px] flex-none px-2.5 leading-[15px] text-left text-[13px] text-muted transition-colors hover:bg-surface-3 hover:text-fg-2"
            >
              <PanelLeftClose size={15} />
              <span className="flex-1">Collapse sidebar</span>
              <kbd className="rounded border border-line-2 px-1.5 font-mono text-[10px] text-faint">[</kbd>
            </button>
          </div>
        </div>
      </div>

      <div
        role="tooltip"
        aria-hidden="true"
        style={{
          top: tip?.top ?? 0,
          opacity: tipOn ? 1 : 0,
          transform: tipOn ? "translate(4px,-50%)" : "translate(-2px,-50%)",
          transition: reduce ? undefined : `opacity 120ms ${EASE}, transform 120ms ${EASE}`,
        }}
        className="pointer-events-none absolute left-full z-50 ml-2 flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-line-2 bg-surface-3 px-2.5 py-1.5 text-body text-fg shadow-lg"
      >
        <span className="absolute -left-[5px] top-1/2 h-2 w-2 -translate-y-1/2 rotate-45 border-b border-l border-line-2 bg-surface-3" />
        {tipOn && (
          <>
            {tip.group && <span className="font-mono text-meta font-medium text-faint">{tip.group}</span>}
            <span>{tip.label}</span>
            {tip.meta && (
              <span className={cn("font-mono text-[10px]", tip.live ? "text-st-done" : "text-faint")}>{tip.meta}</span>
            )}
          </>
        )}
      </div>

      {flyShown && (
        <SectionFlyout
          ref={flyRef}
          open={!!fly}
          top={(fly ?? flyShown).top}
          section={sections.find((x) => x.key === flyShown.key)!}
          tag={active?.tag ?? homeTag ?? undefined}
          viewPath={viewPath}
          meta={meta}
          metaLabel={metaLabel}
          reduce={reduce}
          onPick={() => closeFly()}
        />
      )}

      {!hosted && <CloudOrgLinkDialog open={orgDialogOpen} onOpenChange={setOrgDialogOpen} />}
    </aside>
    </>
  );
}

type TipHandlers = {
  onMouseEnter: React.MouseEventHandler<HTMLElement>;
  onMouseLeave: React.MouseEventHandler<HTMLElement>;
  onFocus: React.FocusEventHandler<HTMLElement>;
  onBlur: React.FocusEventHandler<HTMLElement>;
};

const RAIL_BTN =
  "relative flex h-9 w-10 flex-none items-center justify-center rounded-[9px] text-muted transition-colors hover:bg-surface-3 hover:text-fg-2";

function RailDivider() {
  return <div className="my-1.5 h-px w-6 flex-none bg-line" />;
}

/** The lime bar that marks the current page, in the rail and in the expanded list. */
function CurrentBar({ className }: { className?: string }) {
  return (
    <span
      data-current-bar
      aria-hidden="true"
      className={cn("absolute top-1/2 h-4 w-[3px] -translate-y-1/2 rounded-full bg-accent", className)}
    />
  );
}

function RailLink({
  to, href, end, current, tour, label, icon, tipProps,
}: {
  to?: string;
  /** The app tour's anchor (GRPH-1363): the view segment, or `dashboard`. */
  tour?: string;
  href?: string;
  end?: boolean;
  /** Overrides NavLink's own match — a page is current only inside its section. */
  current?: boolean;
  label: string;
  icon: React.ReactNode;
  tipProps: TipHandlers;
}) {
  if (href) {
    return (
      <a href={href} aria-label={label} {...tipProps} className={RAIL_BTN}>
        {icon}
      </a>
    );
  }
  return (
    <NavLink
      to={to!}
      end={end}
      data-tour={tour}
      aria-label={label}
      {...tipProps}
      className={({ isActive }) =>
        cn(RAIL_BTN, (current ?? isActive) && "bg-surface-3 text-accent hover:text-accent")
      }
    >
      {({ isActive }) => (
        <>
          {(current ?? isActive) && <CurrentBar className="-left-3" />}
          {icon}
        </>
      )}
    </NavLink>
  );
}

/**
 * A section other than the current one, listed beside the collapsed rail (GRPH-P59 §D2): its
 * pages with a line of description and a count. Opening it never navigates; choosing a page
 * does, and that section becomes the rail's because the route says so. The expanded sidebar
 * has no flyouts: its sections fold out inline (GRPH-1222).
 */
const SectionFlyout = React.forwardRef<HTMLDivElement, {
  open: boolean;
  top: number;
  section: SectionDef;
  tag?: string;
  viewPath: (v: string) => string;
  meta: (p: Page) => string | undefined;
  metaLabel: (p: Page) => string | undefined;
  reduce: boolean;
  onPick: () => void;
}>(function SectionFlyout({ open, top, section, tag, viewPath, meta, metaLabel, reduce, onPick }, ref) {
  return (
    <div
      ref={ref}
      role="dialog"
      aria-label={section.label}
      aria-hidden={!open}
      inert={!open}
      data-flyout={section.key}
      style={{
        top,
        opacity: open ? 1 : 0,
        transform: open ? "none" : "translateX(-4px) scale(.98)",
        transition: reduce ? "none" : `opacity 120ms ${EASE}, transform 180ms ${EASE}`,
      }}
      className={cn(
        "absolute left-full z-50 ml-2 flex w-[264px] origin-top-left flex-col rounded-xl border border-line-flyout bg-surface-2 shadow-2xl",
        !open && "pointer-events-none",
      )}
    >
      <div className="flex items-center justify-between px-3.5 pb-1.5 pt-3 font-mono text-[9px] tracking-[.7px] text-faint">
        <span>{section.label.toUpperCase()}</span>
        {tag && <span>{tag}</span>}
      </div>
      <div className="flex flex-col gap-px px-1.5 pb-1.5 pt-0.5">
        {section.pages.map((p) => {
          const n = meta(p);
          return (
            <Link
              key={p.view}
              to={viewPath(p.view)}
              onClick={onPick}
              className="flex items-start gap-2.5 rounded-lg p-2 text-fg transition-colors hover:bg-surface-3"
            >
              <span className="mt-px flex-none text-muted">{p.icon}</span>
              <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="text-[13px] font-medium">{p.label}</span>
                <span className="text-small leading-[1.4] text-muted [text-wrap:pretty]">{p.desc}</span>
              </span>
              {n != null && (
                <span
                  data-badge
                  title={metaLabel(p)}
                  aria-label={metaLabel(p)}
                  className={cn("mt-0.5 font-mono text-[10px]", p.live ? "text-st-done" : "text-faint")}
                >
                  {n}
                </span>
              )}
            </Link>
          );
        })}
      </div>
      <div className="border-t border-line px-3.5 py-2 font-mono text-meta text-faint">esc to close</div>
    </div>
  );
});

/** Project card (expanded) or initial tile (rail). Both open the same switcher (GRPH-1143). */
function ProjectEntry({
  variant, orgName, hosted, onOpenChange, tipProps,
}: {
  variant: "card" | "tile";
  orgName?: string;
  hosted: boolean;
  onOpenChange: (open: boolean) => void;
  tipProps?: TipHandlers;
}) {
  const { active } = useProjectCtx();
  return (
    <ProjectSwitcher
      placement={variant === "tile" ? "right" : "below"}
      orgName={orgName}
      hosted={hosted}
      onOpenChange={onOpenChange}
      trigger={({ ref, ...t }) =>
        variant === "tile" ? (
          <button ref={ref} type="button" aria-label="Switch project" {...tipProps} {...t} className={cn(RAIL_BTN, "mb-1")}>
            <ProjectTile project={active} />
          </button>
        ) : (
          <button
            ref={ref}
            type="button"
            aria-label="Switch project"
            {...t}
            className={cn(
              "flex h-[42px] w-full items-center gap-2.5 rounded-[10px] border bg-surface px-2.5 transition-colors hover:border-control-hover",
              t["aria-expanded"] ? "border-control-hover" : "border-control",
            )}
          >
            <ProjectTile project={active} />
            <span className="min-w-0 flex-1 text-left">
              <span className="block truncate text-body font-semibold leading-tight">
                {active?.name ?? "—"}
              </span>
              <span className="mt-0.5 block truncate font-mono text-[9px] uppercase tracking-[0.4px] text-[#5c656e]">
                {[orgName, active?.tag].filter(Boolean).join(" · ")}
              </span>
            </span>
            <ChevronsUpDown size={12} className="flex-none text-[#5c656e]" />
          </button>
        )
      }
    />
  );
}

function SectionHeader({
  label, expanded, controls, reduce, onToggle,
}: {
  label: string;
  expanded: boolean;
  controls: string;
  reduce: boolean;
  onToggle: () => void;
}) {
  // `aria-controls` is dropped while collapsed: the panel only exists when open, so
  // pointing at an id that is not in the document would be a lie to a screen reader.
  return (
    <button
      type="button"
      aria-expanded={expanded}
      aria-controls={expanded ? controls : undefined}
      onClick={onToggle}
      className={cn(
        "flex items-center gap-2.5 rounded-[9px] h-[31px] flex-none px-2.5 text-left text-[13px] leading-[17px] transition-colors hover:bg-surface-3",
        expanded ? "text-fg-2" : "text-muted hover:text-fg-2",
      )}
    >
      <span className="flex-1 font-medium">{label}</span>
      <ChevronDown
        size={12}
        data-chevron="section"
        style={{
          transform: expanded ? "rotate(180deg)" : "none",
          transition: reduce ? "none" : `transform 240ms ${EASE}`,
        }}
        className="text-faint"
      />
    </button>
  );
}

type OrgState = "unlinked" | "linked" | "unreachable";

/** The trailing mark per state (`Org Link - Hi-fi.dc.html` 1a–1c). Amber is Advisory's in Rules. */
const ORG_DOT: Record<Exclude<OrgState, "unlinked">, { color: string; word: string }> = {
  linked: { color: "var(--color-st-done)", word: "Linked" },
  unreachable: { color: LEVELS.advisory.color, word: "Org unreachable" },
};

/**
 * Self-host's Organization entry (GRPH-1224). Unlinked it opens the explainer; linked or
 * unreachable it opens the org overview (GRPH-1225) — never an external tab to `cloud_url`. Reachability is the
 * same live probe Rules reads (`linked_unreachable`), asked only once the box is linked.
 */
function useOrgEntry(projectId: string, onOpenDialog: (linked: boolean) => void) {
  const { data: status, isLoading } = useSyncStatus();
  const navigate = useNavigate();
  const isLinked = !!usableHttpUrl(status?.cloud_url);
  const { data: gitops } = useGitops(isLinked ? projectId : "");
  const loading = isLoading && !status;
  const isMalformed = !isLinked && !!(status && status.cloud_url.trim());
  const state: OrgState = !isLinked
    ? "unlinked"
    : gitops?.control.state === "linked_unreachable" ? "unreachable" : "linked";
  const dot = state === "unlinked" ? null : ORG_DOT[state];
  const onClick = () => {
    if (isMalformed) navigate(`${settingsPath("deployment/sync")}?reason=malformed`);
    else onOpenDialog(!!dot);
  };
  return { loading, isMalformed, state, dot, onClick };
}

/**
 * The same entry on the collapsed rail: the building icon with its state dot in the corner.
 * The rail used to have no Organization entry at all, so collapsing the sidebar hid it.
 * No `data-tour` here — the tour anchors on the expanded row, and the rail renders first.
 */
function OrgRailIcon({ projectId, onOpenDialog, tipProps }: {
  projectId: string;
  onOpenDialog: (linked: boolean) => void;
  tipProps: TipHandlers;
}) {
  const { loading, state, dot, onClick } = useOrgEntry(projectId, onOpenDialog);
  if (loading) {
    return (
      <RailLink to={settingsPath("deployment/sync")} label="Organization" icon={<Building2 size={16} />} tipProps={tipProps} />
    );
  }
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={dot ? `Organization, ${dot.word.toLowerCase()}` : "Organization"}
      data-org-state={state}
      {...tipProps}
      className={RAIL_BTN}
    >
      <Building2 size={16} />
      {dot && (
        <span
          data-org-dot
          aria-hidden
          className="absolute right-2 top-2 size-[6px] rounded-full ring-2 ring-bg"
          style={{ background: dot.color }}
        />
      )}
    </button>
  );
}

function OrgRailItem({ projectId, onOpenDialog }: { projectId: string; onOpenDialog: (linked: boolean) => void }) {
  const { loading, isMalformed, state, dot, onClick } = useOrgEntry(projectId, onOpenDialog);
  if (loading) {
    return <NavItem to={settingsPath("deployment/sync")} icon={<Building2 size={15} />} label="Organization" utility tour="org" />;
  }
  return (
    <button
      type="button"
      onClick={onClick}
      data-org-state={state}
      data-tour="org"
      className="flex items-center gap-2.5 rounded-[9px] h-[31px] flex-none px-2.5 leading-[15px] text-left text-[13px] text-muted transition-colors hover:bg-surface-3 hover:text-fg-2"
    >
      <Building2 size={15} className="flex-none" />
      <span className="flex-1">Organization</span>
      {state === "unlinked" && !isMalformed && <CloudPill />}
      {dot && (
        <>
          <span data-org-dot title={dot.word} aria-hidden className="size-[7px] flex-none rounded-full" style={{ background: dot.color }} />
          <span className="sr-only">{`, ${dot.word.toLowerCase()}`}</span>
        </>
      )}
    </button>
  );
}

const CLOUD_PILL =
  "rounded-[4px] border border-[rgba(167,139,250,.35)] px-1.5 py-px font-mono text-micro leading-[12px] tracking-normal text-[#c9b8ff]";

function CloudPill() {
  return (
    <span data-cloud-pill className={CLOUD_PILL}>
      CLOUD
    </span>
  );
}

function NavItem({
  to,
  href,
  icon,
  label,
  count,
  countLabel,
  live,
  end,
  dashboard,
  utility,
  tour,
}: {
  to?: string;
  /** The app tour's anchor (GRPH-1363): the view segment, or `dashboard`. */
  tour?: string;
  /** Console origin. Those screens are not routes in this app. */
  href?: string;
  icon?: React.ReactNode;
  label: string;
  /** Dashboard is a text-only row, styled like a section header (Sidebar Nav design). */
  dashboard?: boolean;
  /** Bottom utility row: 31px in the design, page rows stay 29px. */
  utility?: boolean;
  /** Badge text from `badgeText`; undefined renders no badge. */
  count?: string;
  /** From `badgeLabel`: what the badge counts, as its tooltip and `aria-label`. */
  countLabel?: string;
  /** Presence ("2 live") reads green. */
  live?: boolean;
  /** Match this path exactly. A prefix would light the parent on every child page. */
  end?: boolean;
}) {
  const base = cn(
    "relative flex flex-none items-center gap-2.5 rounded-[9px] px-2.5 text-[13px] leading-[15px] transition-colors",
    // Fixed heights, not padding + line-height: the 16px icon would push a page row to 30px.
    dashboard ? "h-[33px] font-medium" : utility ? "h-[31px]" : "h-[29px]",
  );
  const badge = count != null && (
    <span
      data-badge
      title={countLabel}
      aria-label={countLabel}
      className={cn("font-mono text-[10px]", live ? "text-st-done" : "text-faint")}
    >
      {count}
    </span>
  );
  if (href) {
    return (
      <a href={href} data-tour={tour} className={cn(base, "text-muted hover:bg-surface-3 hover:text-fg-2")}>
        {icon}
        <span className="flex-1">{label}</span>
        {badge}
      </a>
    );
  }
  return (
    <NavLink
      to={to!}
      end={end}
      data-tour={tour}
      className={({ isActive }) =>
        cn(
          base,
          isActive
            ? "bg-surface-3 text-fg [&>svg]:text-accent"
            : "text-muted hover:bg-surface-3 hover:text-fg-2",
        )
      }
    >
      {({ isActive }) => (
        <>
          {isActive && <CurrentBar className="-left-3" />}
          {icon}
          <span className="flex-1">{label}</span>
          {badge}
        </>
      )}
    </NavLink>
  );
}
