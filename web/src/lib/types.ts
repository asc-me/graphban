export type Status = "backlog" | "next" | "in_progress" | "review" | "done" | "blocked";
export type Fidelity = "low" | "high";
/** What kind of change an item is (GRPH-1358); `""` = not recorded, NOT "not a feature". */
export type Severity = "" | "security";

/** The project's maintenance line (GRPH-1681). */
export interface MaintenanceLine {
  id: string;
  title: string;
}

/** `GET /projects/{id}/line/unscoped_fixes` (GRPH-1686): `count` is present, and 0 when none. */
export interface UnscopedFixes {
  ids: string[];
  count: number;
}

/** POST /items body for a fix (GRPH-1683): scope is `line_id` or `prd_id` + `blocks`. */
export interface ItemCreateBody extends Partial<ItemDetail> {
  blocks?: string;
}

export type ItemKind = "feature" | "fix" | "performance" | "chore" | "";
/**
 * Where an item's work lands (GRPH-832). `repo` changes files in a worktree; `deploy` acts on
 * a running system and is refused to every spawned agent, on every path. Only a signed-in
 * person can set it — this PATCH is the one route that carries the field.
 */
export type Reach = "repo" | "deploy";
export type RequestType = "bug" | "feature" | "enhancement" | "feedback";

export interface User {
  id: string;
  name: string;
  handle: string;
  email: string;
  avatar: string;
  /** Second colour of an ombre dot; absent or null is a solid dot. */
  avatar2?: string | null;
  /** Tile pattern id; absent is `none`. */
  avatar_pattern?: ProjectPattern | null;
  initials: string;
  /** `GET /auth/me` only. */
  api_keys?: { count: number; projects: string[] };
  /** License acceptance (GRPH-2107), `GET /auth/me` only. `license_current: false` sends the
   *  app to the accept screen; absent (an older server) is not treated as a refusal. */
  license_version_accepted?: string | null;
  license_accepted_at?: string | null;
  license_version_current?: string;
  license_current?: boolean;
  /** Ascme Labs product-update emails opt-in (GRPH-2109), `GET /auth/me` only. */
  product_updates?: boolean;
}

/** `PATCH /auth/me` body: every field optional, all-or-nothing. */
export interface ProfilePatch {
  name?: string;
  handle?: string;
  initials?: string;
  avatar?: string;
  avatar2?: string | null;
  avatar_pattern?: ProjectPattern;
  /** Opt in/out of product-update emails (GRPH-2109). */
  product_updates?: boolean;
}

/** `GET /auth/me/handle-check`. */
export interface HandleCheck {
  handle: string;
  available: boolean;
  code: string | null;
  org: string | null;
}

/** Tile pattern laid over a project's fill. `none` is unpatterned. */
export type ProjectPattern =
  | "none"
  | "speckled"
  | "crosshatch"
  | "chevron"
  | "herringbone"
  | "stripes"
  | "paisley"
  | "bubbles";

export interface Project {
  id: string;
  name: string;
  /** Short key prefix: item/request/PRD keys render as <TAG>-<n> / -R<n> / -P<n> (PRD-13). */
  tag: string;
  /** The one solid colour for chips, graph nodes, borders and text. Not the tile's second colour. */
  accent: string;
  /** Ombre's second colour. Null = solid. Only shapes the tile fill. */
  accent2?: string | null;
  /** Pattern over the tile fill. Only shapes the tile fill. */
  pattern?: ProjectPattern;
  visibility: string;
  description: string;
  share_global_memory: boolean;
  auto_extract: boolean;
  mcp_enabled: boolean;
  embed_model: string;
  /** A benchmark run created this project (GRPH-3513). */
  is_benchmark?: boolean;
  /** Normalized repository (`github.com/acme/app`); null = never set (GRPH-1365). */
  repo_url?: string | null;
  /** Every repository the project owns, normalized, `repo_url` first (GRPH-2689); [] = never set. */
  repos?: string[];
  /** What a linked box publishes to the org for this project (GRPH-1674); both default on. */
  publish_to_org?: { specs: boolean; item_digests: boolean; stack_health?: boolean };
  /** GRPH-2406, GRPH-2726: this project's own override of the org default for opting PRDs in to the
   * standing watcher at approval. Null inherits the org default (on unless the org turned it off). */
  watcher_opt_in_on_approval?: boolean | null;
  /** GRPH-2726: what applies at approval, and where it comes from. */
  watcher_opt_in_resolved?: boolean;
  watcher_opt_in_on_approval_source?: "project" | "org";
  /** Set when the project is archived (GRPH-1955): out of the default lists, refusing work writes. Null is live. */
  archived_at?: string | null;
  archived_reason?: string;
  // Memory auto-triage toggles (AL-227).
  memory_auto_reject: boolean;
  memory_write_mode: string;
  memory_llm_judge: boolean;
  /** Days an uncorroborated candidate lives before it expires (GRPH-1212); default 45. */
  memory_candidate_expiry_days?: number;
  /** Flag a published lesson when the code it cited changed (GRPH-1213); default on. */
  memory_flag_on_code_change?: boolean;
  /** Shard classes kept out of auto-publish for a human (GRPH-1214); default ["principle"]. */
  memory_human_review_classes?: string[];
  agent_adjudication: boolean;
  /** Danger mode: an agent may sign off its own work, but only when no independent agent exists. */
  allow_self_review: boolean;
  /** The project's credential override, if it has one (PRD-25). `null` means it inherits. */
  credential_id: string | null;
  /** Its model override. Empty means the credential's own model. */
  model_override: string;
  /** Per-task overrides (GRPH-316). Missing key = inherit the project credential. */
  chat_roles?: Record<string, { credential_id?: string; model_override?: string }>;
  /** The project's decider credential pointer (PRD-45 S2). Null = no decider. */
  decider_credential_id?: string | null;
}

/** One project switcher row (GRPH-1131), counted server-side so the switcher never fetches collections. */
export interface ProjectSummary {
  id: string;
  name: string;
  tag: string;
  accent: string;
  item_count: number;
  agent_count: number;
  live_agents: number;
  /** Gitops base branch. Null when unset — never a guessed `main`. */
  default_branch: string | null;
  /** Null when nothing has ever happened, not an epoch. */
  last_activity_at: string | null;
  /** Only present on an `include_archived` read; null is live (GRPH-1955). */
  archived_at?: string | null;
  /** A benchmark run created this project (GRPH-3513). */
  is_benchmark?: boolean;
}

// ── Deploy config + Organizations (hosted-only, AL-74b) ────────────────────
export type SignupMode = "open" | "invite_only" | "closed";

export interface AppConfig {
  hosted_mode: boolean;
  signup_mode: SignupMode;
  /** False on a box with zero users (GRPH-1581): the login page opens on sign-up. */
  has_users?: boolean;
}

/**
 * The caller's quick-start progress (GRPH-P67 D6/D8). UI facts only — never evidence that a
 * setup step happened. `null` is a new user who has not started; existing users were
 * backfilled with `quickstart_finished_at`.
 */
export interface Onboarding {
  quickstart_finished_at?: string;
  quickstart_dismissed_at?: string;
  tour_completed_at?: string;
  tour_offered_at?: string;
  tour_skipped_stops?: string[];
  org_requested_at?: string;
}

export type OnboardingMark = "quickstart_finished" | "quickstart_dismissed" | "tour_offered";

/** Three states, never two: `unknown` is a check that could not run, and is never shown ✓. */
export type SetupStatus = "done" | "pending" | "unknown";

/** One step of GET /api/projects/{id}/setup. Steps 0–4 are server state (GRPH-1360). */
export interface SetupStep {
  step: number;
  name: string;
  status: SetupStatus;
  detail: string;
  how: string;
  /** Present when `status` is `unknown`: why the check could not run. */
  reason?: string;
  /** Step 5 (③ Connect) only, when done: what proved it. */
  proof?: "first_call" | "machine_report";
  /** Step 5 when proven by a machine report: which machine. */
  machine?: string;
  /** Step 5 proven by a key's first call: ISO time of that key's latest authenticated call. */
  last_call?: string;
  /** Step 5 pending after a report that was not all-PASS (GRPH-1442): FAIL or UNKNOWN lines. */
  reported?: { machine: string; fails: number; unknowns?: number; failing: ReportLine[]; at: string };
  /** Step 5: every one of this user's machines that reported for this project, freshest first. */
  machines?: SetupMachineReport[];
}

export interface ReportLine {
  status: string;
  name: string;
  detail: string;
}

/** A report state: only `clean` (every line PASS) is proof; `unknown` = no FAIL but not all PASS. */
export type MachineReportState = "clean" | "failed" | "unknown";

/** One machine's latest report for the project, as listed on step ③. */
export interface SetupMachineReport {
  id: string;
  machine: string;
  state: MachineReportState;
  fails: number;
  unknowns: number;
  failing: ReportLine[];
  at: string;
}

/** One project's latest report on a machine. */
export interface MachineProjectReport {
  state: MachineReportState;
  fails: number;
  unknowns?: number;
  failing: ReportLine[];
  at: string;
  /** GRPH-2692: checkouts `gban setup` / `gban adopt` wired, keyed by normalized remote. */
  repos?: Record<string, { path: string; remote: string; at: string }>;
}

/** GET /machines/repos — one machine that reported a repository (GRPH-2692). */
export interface ConnectedRepoMachine {
  id: string;
  machine: string;
  path: string;
  at: string;
}

/** One repository on the project page: listed on the project, and who has it connected. */
export interface ConnectedRepo {
  /** Normalized remote; "" for a reported checkout that has none. */
  repo: string;
  listed: boolean;
  connected: boolean;
  machines: ConnectedRepoMachine[];
  /** The command that connects it; "" once connected. */
  command: string;
}

export interface ConnectedRepos {
  project_id: string;
  command: string;
  repos: ConnectedRepo[];
}

/**
 * One harness on a machine report (GRPH-2760, GRPH-2761).
 *
 * `state` is the AI-provider lens (`not_offered`, `not_this_host`). The machines page
 * reads `installed`, `test_state` and `freshness` instead: a harness fleet can start is
 * not the same fact as one this box may use for its own chat.
 */
export interface MachineHarness {
  name: string;
  label?: string;
  display_name?: string;
  vendor?: string;
  version?: string;
  installed?: boolean;
  install?: string;
  sign_in?: string;
  state?: string;
  detail?: string;
  /** Last dated test: `available` | `not_signed_in` | `error`. Absent is not a sign-in. */
  test_state?: string;
  /** `current` is inside 24h. `not_tested_recently` keeps the old state and is not signed in. */
  freshness?: string;
  tested_at?: string | null;
  /** When the harness last tested `available`, kept beside a later failure. */
  last_available_at?: string | null;
  /** When the box took the result. The page shows `tested_at`, not this. */
  received_at?: string | null;
  /** The last result the box holds. Empty is not a pass. */
  reply?: string;
  same_host?: boolean;
}

/** POST /machines/{id}/harnesses/{name}/test — one web Test (GRPH-2763). */
export interface HarnessTestResult {
  reachable: boolean;
  name: string;
  state: string;
  reply: string;
  detail: string;
  tested_at: string | null;
  received_at: string | null;
  seconds: number;
  command: string;
}

/** GET /api/machines — a dev machine that reported from `gban setup` / `gban doctor`. */
export interface Machine {
  id: string;
  machine_id: string;
  label: string;
  os: string;
  gban_version: string;
  gbfleet_version: string;
  harnesses: string[];
  /**
   * Every roster row the report carried, installed or not. Absent means this payload
   * never included the list — not the same as a report that listed nothing.
   */
  harness_states?: MachineHarness[];
  state: MachineReportState;
  fail_count: number;
  projects: Record<string, MachineProjectReport>;
  first_reported_at: string;
  last_reported_at: string;
  /**
   * The box can call this machine's bridge (GRPH-2763). True only when the report is
   * from this host and a token is held. Absent or false is not "the bridge is up".
   */
  bridge_reachable?: boolean;
}

/** GET /api/auth/sessions — one sign-in (GRPH-P137 Sessions). `state` is `active`,
 *  `revoked` (signed out) `expired` (idle past the refresh lifetime) or `max_age` (a browser sign-in past its
 *  maximum age; `ends_at` is its end date, null for a CLI one); `last_activity_at`
 *  includes activity by any live key the session owns, `live_keys` counts them. */
export interface Session {
  id: string;
  kind: "cli" | "browser";
  machine_id: string | null;
  machine: string | null;
  label: string;
  created_at: string;
  last_active_at: string;
  last_activity_at: string;
  revoked: boolean;
  revoked_at: string | null;
  live_keys: number;
  state: "active" | "revoked" | "expired" | "max_age";
  /** When a browser sign-in ends however active it is; null for a CLI one. */
  ends_at?: string | null;
  /** The caller's own sign-in — the session this browser tab is using. */
  current: boolean;
}

/** GET /machines/harnesses — one offered harness's best state across the caller's machines on
 *  the server's own host (GRPH-P106 Detection). Selectable only when `available`. */
export interface HarnessOffer {
  name: string;
  label: string;
  installed: boolean;
  version: string;
  same_host: boolean;
  state: "available" | "not_signed_in" | "bridge_not_running" | "error";
  available: boolean;
  /** The command that fixes it — set for `bridge_not_running` (`gban harness serve`). */
  command: string;
  detail: string;
  machine: string;
  /** The server holds this machine's bridge token (GRPH-2084), so "Use" needs no paste. A
   *  boolean only: the token itself is never sent to the browser. Absent from an older server. */
  token_held?: boolean;
}

/** GET /setup/instance — booleans only; the server never sends a secret's value. */
export interface InstancePosture {
  jwt_secret_set: boolean;
  jwt_secret_strong: boolean;
  signup_open: boolean;
  secret_encryption_key_set: boolean;
  app_base_url_set: boolean;
  request_on_loopback: boolean;
}

export interface ProjectSetup {
  project_id: string;
  /** Offline is IN EFFECT for this project (GRPH-3320): chosen under the new semantics,
   *  so no model is called. A bare flag recorded before that change reads false here. */
  offline: boolean;
  /** Primary chat model selected by the server, including any project override. */
  chat?: Pick<ScopeDefaultCredential, "id" | "label" | "kind" | "model"> & {
    source: "project" | "deployment" | "fallback";
  } | null;
  steps: SetupStep[];
  onboarding: Onboarding | null;
  /** When the project first met the established thresholds (GRPH-2342); null = never. One way. */
  established_at?: string | null;
}

/** One stalled drain: a drain with an open stuck notice (GRPH-2342). */
export interface StalledDrain {
  drain: string;
  reasons: string[];
  prd_id: string | null;
  since: string | null;
}

/** GET /projects/{id}/waiting-on-you (GRPH-2342). Triage and memory come from the counts read. */
export interface WaitingOnYou {
  project_id: string;
  /** Items in review: the Tracker's Review column. */
  review_unsigned: number;
  /** Open rule proposals and guidance: the Rules page's Proposals count. Absent on an older server. */
  rule_proposals?: number;
  stalled_drains: {
    /** null while the stuck watcher is not reporting — unknown, never 0. */
    count: number | null;
    drains: StalledDrain[] | null;
    watcher: { reporting: boolean; reported_at: string | null; every: number | null };
  };
}

export type SetupConfirm =
  | { decision: "workspace" }
  | { decision: "offline" }
  | { decision: "model"; use_default?: boolean }
  | { decision: "server"; where: "this_computer" | "dedicated_server"; address?: string };

/** GET /api/platform/update-check (P32). `unknown` is not current. */
export type UpdateCheckState = "current" | "available" | "unknown";
export type ReleaseNotesState = "present" | "empty" | "unknown";

export interface ReleaseNotes {
  tag: string;
  state: ReleaseNotesState;
  body: string;
}

export interface UpdateCut {
  tag: string;
  url: string;
}

/** `unknown` is not Stable: a release that does not say which channel it is stays unnamed. */
export type ReleaseChannelName = "stable" | "beta" | "unknown";

export interface UpdateCheck {
  state: UpdateCheckState;
  /** The box's choice. Absent means the check did not say — not Stable. */
  channel?: "stable" | "beta";
  running: { version: string; git_sha: string; channel?: ReleaseChannelName };
  latest: { tag: string; url: string; asset?: string } | null;
  /** Newest cut on each channel. `none` was looked up and empty; `unknown` was not read. */
  cuts?: { stable: UpdateCut | null; beta: UpdateCut | null };
  cuts_state?: {
    stable: "present" | "none" | "unknown";
    beta: "present" | "none" | "unknown";
  };
  /** `next_stable`: Stable's newest cut is older. Stay put; do not install it. */
  hold?: "" | "next_stable";
  /** GitHub Release bodies. `empty` is not `unknown`. `latest` is null when current. */
  notes: { running: ReleaseNotes; latest: ReleaseNotes | null };
  apply: boolean;
  via: "" | "compose" | "native";
  hosted: boolean;
  note: string;
  /** This caller may start an install: a self-host box admin. Absent is not true. */
  can_install?: boolean;
  /** Why the feed gave no answer (status code, timeout). Empty when it answered. */
  feed_error?: string;
  /** Will the installed rule pack load on `latest`? Null: no pack installed or no newer release.
   *  `unknown` is never compatible. */
  pack_compat?: PackCompat | null;
}

export interface PackCompat {
  state: "compatible" | "refused" | "unknown";
  reason: string;
}

/** GET /api/rules/pack — the installed pack, or the server's words for why none is in force. */
export interface RulePackStatus {
  installed: boolean;
  loaded: boolean;
  name: string | null;
  version: string | null;
  sha256: string | null;
  installed_at: string | null;
  installed_by: string | null;
  reason: string;
  warning?: string | null;
}

/** GET /api/rules/pack/available. `unknown` carries `feed_error` and is never `current`. */
export interface RulePackAvailable {
  state: "current" | "available" | "unknown";
  installed_version: string | null;
  version: string | null;
  notes: string | null;
  feed_error: string | null;
}

export interface RulePackSide {
  added: string[];
  removed: string[];
  changed: Record<string, Record<string, { from: unknown; to: unknown }>>;
}

/** POST /api/rules/pack/offer — the diff against the pack in force, and the sha256 Accept echoes. */
export interface RulePackOffer {
  from: string | null;
  to: string;
  rules: RulePackSide;
  profiles: RulePackSide;
  newly_refused: Record<string, string>;
  sha256: string;
}

/** GET /api/platform/update-progress (GRPH-1298) — the current Install, read from its log. */
export type UpdateProgressState = "idle" | "running" | "succeeded" | "failed";
export interface UpdateProgressStep {
  key: string;
  label: string;
  status: "pending" | "active" | "done" | "failed";
  /** Epoch seconds the script printed for this step; null when not started or unstamped. */
  started_at: number | null;
}
export interface UpdateProgress {
  state: UpdateProgressState;
  /** Why the state is idle (no log, unreadable, no start marker). */
  reason: string;
  tag: string;
  steps: UpdateProgressStep[];
  current_line: string;
  error: string;
  log_path?: string;
}

/** GET/PATCH /api/platform/auto-update (GRPH-1299). Days are Mon=0..Sun=6. */
export interface AutoUpdateWindow {
  days: number[];
  start: string;
  end: string;
}
export interface AutoUpdateStatus {
  available: boolean;
  unavailable_reason: string;
  /** This caller may change auto-update: a self-host box admin. Absent is not true. */
  can_install?: boolean;
  enabled: boolean;
  timezone: string;
  /** False until a PATCH has written `timezone` (GRPH-1302); "UTC" can be a real choice. */
  timezone_set: boolean;
  /** The server's clock now, ISO UTC (GRPH-1302). */
  host_now: string;
  check: AutoUpdateWindow;
  install: AutoUpdateWindow;
  next_check_at: string | null;
  last_check_at: string | null;
  last_check_state: string;
  last_auto_install_tag: string;
  last_auto_install_at: string | null;
  last_auto_install_outcome: "" | "started" | "succeeded" | "failed" | "skipped";
  last_auto_install_error: string;
}
/** Config only — the runtime `last_*` fields are not writable. */
export interface AutoUpdatePatch {
  enabled?: boolean;
  timezone?: string;
  check_days?: number[];
  check_start?: string;
  check_end?: string;
  install_days?: number[];
  install_start?: string;
  install_end?: string;
}

/** `/health` — the cut this box is serving. Install polls it, not update-check. */
export interface BoxHealth {
  status: string;
  version: string;
  git_sha: string;
}

/** PRD-47 S14 — one aggregate for the deployment-wide Usage page. */
export interface UsageBucket {
  start: string;
  end: string;
  value: number;
}

export interface UsageKpi {
  id: string;
  label: string;
  value: number | null;
  delta: number | null;
  sparkline: UsageBucket[];
}

export interface UsageLimitRow {
  id: string;
  label: string;
  used: number | null;
  limit: number | null;
  declared: boolean;
}

export interface UsageProjectRow {
  id: string;
  tag: string;
  name: string;
  calls: number;
  agents: number;
  shards: number;
  done: number;
}

export interface UsageKeyRow {
  id: string;
  name: string;
  owner: string;
  calls: number;
  last_seen: string | null;
}

/** One harness + model pair's spend (PRD-47 S14 / GRPH-1002), from PRD-38 attempt records.
 *
 * Absence is load-bearing in both numeric columns, so neither is ever a bare zero:
 * `tokens` null means NO attempt for this pair reported, and `cost_usd` null means unpriced
 * while `0` means the compute is local and genuinely free. `tokens_reported` is the count
 * the sum rests on — kept beside it so a partial numerator cannot read as a full one.
 */
export interface UsageModelRow {
  vendor: string;
  model: string;
  spawns: number;
  tokens: number | null;
  tokens_reported: number;
  cost_usd: number | null;
}

export interface UsageModelUsage {
  rows: UsageModelRow[];
  spawns: number;
  tokens_reported: number;
  /** Present when some attempts reported tokens and others did not. */
  note: string | null;
}

export interface UsageAggregate {
  identity: {
    mode: "hosted" | "self-host";
    host: string;
    version: string;
    git_sha: string;
    plan: string;
    license: string;
  };
  range_days: number;
  retention_days: number;
  coverage: "full" | "partial";
  kpis: UsageKpi[];
  chart: {
    buckets: UsageBucket[];
    projects: { id: string; tag: string; name: string; series: UsageBucket[]; total: number }[];
    coverage: string;
    note: string | null;
  };
  by_project: UsageProjectRow[];
  limits: UsageLimitRow[];
  on_pace_note: string | null;
  model_usage: UsageModelUsage;
  busiest_keys: UsageKeyRow[];
}

// ── Log export (PRD-47 S15 / GRPH-966) ─────────────────────────────────────

/** One collector for the whole box.
 *
 *  There is no project id anywhere in these types, and that is the design rather than an
 *  omission: one endpoint, one exporter, one queue for the instance, so a per-project config
 *  would be N panels in front of a single shared thing. Records span projects, so each RECORD
 *  names its project (`gb.project`) instead. See `LogExportConfig` in the backend models. */
export interface LogExportConfig {
  enabled: boolean;
  endpoint: string;
  protocol: string;
  compression: string;
  /** Values arrive masked. Sending a mask back means "unchanged"; an absent name deletes it. */
  headers: { name: string; value: string }[];
  send_events: boolean;
  send_tool_calls: boolean;
  send_heartbeats: boolean;
  /** Empty means every action, and the panel says so — empty is not "nothing". */
  event_types: string[];
  redact_summaries: boolean;
  redact_client_ips: boolean;
  mask_api_keys: boolean;
  updated_at: string | null;
}

/** `paused` is off. `not_running` is on with nothing draining. `unknown` is an unread config.
 *  Three different facts, and only one of them is "off". */
export type LogExportState = "exporting" | "paused" | "not_running" | "unknown";

export interface LogExportBatch {
  ts: string | null;
  kind: "export" | "test";
  ok: boolean;
  sent: number;
  dropped: number;
  latency_ms: number | null;
  error: string;
  detail: string;
  endpoint: string;
}

export interface LogExportStatus {
  /** `null` when the config could not be read — which is NOT `false`. */
  enabled: boolean | null;
  state: LogExportState;
  state_note: string;
  exporter_running: boolean;
  last_batch: LogExportBatch | null;
  /** Three answers: nothing has ever run, a row was read, or the read failed. */
  last_batch_state: "never" | "measured" | "unavailable";
  /** `null` = the read failed. `0` = it ran and measured nothing. Never interchangeable. */
  sent_24h: number | null;
  dropped_24h: number | null;
  /** `null` whenever no exporter is running: a backlog nobody drains is not an empty queue. */
  queue_depth: number | null;
  queue_state: "draining" | "exporter_not_running" | "unavailable";
  coverage: "full" | "unavailable";
  note: string;
}

export interface LogExportSample {
  kind: string;
  /** `synthetic` means the ledger is empty and these values are invented — and the note says
   *  so, because an invented record shown as a real one is the panel fabricating data. */
  source: "event" | "synthetic";
  note: string;
  timestamp: string;
  severity: string;
  body: string;
  attributes: Record<string, string | number | boolean>;
  redaction: { summaries: boolean; client_ips: boolean; api_keys: boolean };
  event_id?: number;
}

export interface LogExportProtocol {
  id: string;
  label: string;
  /** false = this build cannot speak it and `note` says why. Never a silent downgrade. */
  supported: boolean;
  note: string;
}

export interface LogExportView {
  config: LogExportConfig;
  status: LogExportStatus;
  sample: LogExportSample;
  protocols: LogExportProtocol[];
  compressions: string[];
  /** Measured from the ledger, so a filter never offers an action this box does not record. */
  event_type_options: string[];
  event_types_all: boolean;
  retention_note: string;
  catch_up_note: string;
  endpoint_problem: { error: string; detail: string } | null;
  hosted: boolean;
  writable: boolean;
}

export type LogExportPatch = Partial<Omit<LogExportConfig, "headers" | "updated_at">> & {
  headers?: Record<string, string>;
};

export interface LogExportTestResult {
  ok: boolean;
  ran: boolean;
  error: string;
  detail: string;
  /** `null` on any failure: a failed probe reports no count rather than a zero. */
  records: number | null;
  attempted?: number;
  latency_ms: number | null;
  endpoint: string;
}

export interface LogExportSampleResponse {
  sample: LogExportSample;
  redaction: { summaries: boolean; client_ips: boolean; api_keys: boolean };
}

export type OrgRole = "owner" | "admin" | "member";

export interface Org {
  id: string;
  name: string;
  plan: string;
  role: OrgRole;
  /** Your org-only handle, present only where it differs from your account handle. */
  handle?: string | null;
  /** GRPH-2726: the org default for opting approved PRDs in to the standing watcher. On unless turned off. */
  watcher_opt_in_on_approval?: boolean;
}

/** A pending invitation addressed to the caller (`GET /me/invites`). */
export interface MyInvite {
  id: string;
  token: string;
  org_id: string;
  org_name: string;
  role: OrgRole;
  invited_by: string;
  created_at: string;
  expires_at?: string | null;
}

export interface OrgProjectAccess {
  project_id: string;
  tag: string;
  name: string;
  level: "write" | "read";
}

export interface OrgMember {
  user: User;
  role: OrgRole;
  /** Projects in this org they can reach. Empty is "reaches nothing", never "unknown". */
  access: OrgProjectAccess[];
  /** Newest recorded write, or null for "no write on record" — not inactivity. */
  last_write_at: string | null;
}

// ── Linked deployments (PRD-21 D6) ─────────────────────────────────────────
export interface Deployment {
  /** The sync credential's name — the cloud stores no other deployment identity. */
  label: string;
  credential_id: string;
  prefix: string;
  project_id: string;
  project_tag: string;
  project_name: string;
  /** Self-reported on the push. A hint: the same box answers differently per network. */
  base_url: string;
  last_push_at: string | null;
  node_count: number;
  /** `never` is a link nobody finished; `stale` is a box that stopped. Not the same. */
  freshness: "in_sync" | "stale" | "never";
  revoked: boolean;
  agents: { key: string; label: string; role: string; state: string }[];
}

// ── Teams (PRD-21 D5) ──────────────────────────────────────────────────────
export interface TeamGrant {
  project_id: string;
  tag: string;
  name: string;
  access: "write" | "read";
  /** Who this grant actually provides access to. */
  derived_user_ids: string[];
  /** Members who already had it directly — revoking the grant will NOT remove theirs. */
  direct_user_ids: string[];
}

export interface Team {
  id: string;
  org_id: string;
  name: string;
  description: string;
  members: User[];
  grants: TeamGrant[];
}

export interface Invite {
  id: string;
  /** "org" seats the invitee in an existing org; "platform" onboards a new tenant. */
  kind: "org" | "platform";
  /** null for a platform invite — the org is founded on accept. */
  org_id: string | null;
  email: string;
  role: string;
  /** Platform invites only: plan pre-assigned to the org they found. */
  plan: string | null;
  status: string;
  created_at: string;
  expires_at: string | null;
  accept_url: string;
}

export interface InvitePreview {
  /** "org" seats you in an existing org; "platform" onboards a brand-new tenant. */
  kind: "org" | "platform";
  org_name: string;
  email: string;
  role: string;
  invited_by: string;
}

export interface PlanLimits {
  max_projects: number;
  max_seats: number;
  max_shards: number;
  max_calls_per_month: number;
}

export interface Usage {
  projects: number;
  seats: number;
  shards: number;
  calls_this_month: number;
}

// ── Operator console (hosted + platform-admin only, AL-94) ────────────────
// Metadata only by design — no tenant content ever crosses this boundary.
export interface AdminOrgMember {
  handle: string;
  name: string;
  role: string;
  joined_at: string | null;
}

export interface AdminOrg {
  id: string;
  name: string;
  plan: string;
  created_at: string | null;
  owner_email: string | null;
  owner_name: string;
  owner_handle: string;
  usage: Usage;
  limits: PlanLimits;
  /** Everyone seated in the tenant, owner first. Listed, never actionable. */
  members: AdminOrgMember[];
}

export interface AdminUserOrg {
  id: string;
  name: string;
  role: string;
}

export interface AdminUser {
  id: string;
  name: string;
  handle: string;
  email: string;
  created_at: string | null;
  org_count: number;
  orgs: AdminUserOrg[];
  /**
   * Newest recorded write, or null for "nothing on record". Not last *activity*:
   * reads are never evented, so a browsing user and an absent one look identical
   * here — which is why null renders as its own state rather than as a dash.
   */
  last_write_at: string | null;
}

/** A platform invite with the provenance the Licensing table is built on. */
export interface AdminInvite extends Invite {
  invited_by_handle: string;
  /** Empty until the account this invite seeded has actually founded an org. */
  redeemed_org_id: string;
  redeemed_org_name: string;
  /** Past its expiry while still pending — evaluated on read, not by a sweeper. */
  expired: boolean;
}

/** One row of the operator ledger: an action taken from this plane, by an operator. */
export interface AdminActivity {
  ts: string;
  action: string;
  actor_label: string;
  target_type: string;
  target_id: string;
  meta: Record<string, unknown> | null;
}

export interface OrgRequest {
  id: string;
  user_id: string;
  reason: string;
  company: string;
  status: "pending" | "approved" | "denied";
  consumed: boolean;
  created_at: string;
  decided_at: string | null;
  decision_note: string;
}

export interface Reporter {
  name?: string;
  handle?: string;
  avatar?: string;
}

export interface PR {
  number: number;
  title: string;
  branch: string;
  state: string;
  additions: number;
  deletions: number;
  checks: string;
  ago: string;
}

export type EvidenceKind = "test" | "url" | "screenshot" | "health" | "note" | "sabotage" | "attestation";

export interface EvidenceReceipt {
  kind: EvidenceKind;
  detail: string;
  url: string;
  adapter?: string;
  commit?: string;
}

/** Why a blocked ticket (or its decision wait) is waiting on an answer (GRPH-P75 D1). Server-decided. */
export type QuestionState = "checking" | "response_needed";

/** Set only when the item was filed through a project link (GRPH-2577). */
export interface FiledFrom {
  project_id: string;
  /** Null when the call had no agent. */
  agent_id: string | null;
  key_id?: string | null;
  /** The waiting item's key, or null when none was named. */
  waiting_item_id: string | null;
  /** Present only when the linking project withdrew the filing before claim (GRPH-2578). */
  withdrawn?: boolean;
}

export interface ItemHolder {
  agent: string;
  vendor: string;
  model: string;
}

export interface Item {
  id: string;
  project_id: string;
  title: string;
  status: Status;
  tags: string[];
  touchpoints: string[];
  /** Suggested from the touchpoints, or chosen (GRPH-3486); null = none. */
  area?: string | null;
  effort: number;
  sort_order: number;
  blocker: string;
  date: string;
  reporter: Reporter;
  pr: PR | null;
  github_url: string;
  /** A valid attestation receipt exists (GRPH-1228: the list omits `evidence`). Not a sign-off:
   *  `done` can still 409 without `reviewed_by` (GRPH-2312). */
  has_attestation?: boolean;
  assignee: string;
  claimed_by: string | null;
  /** Who holds it and what they declared (GRPH-2942). Absent when nobody holds it; a vendor
   *  or model never declared reads `undeclared`. Drawn as the row's Agent Face. */
  holder?: ItemHolder;
  /** Who signed it off independently (GRPH-2312); null/absent until then. A CI attestation is not a sign-off. */
  reviewed_by?: string | null;
  prd_id: string | null;
  prd_section: string;
  fidelity: Fidelity;
  /** Always sent by the server; optional only so fixtures predating it still type-check. */
  kind?: ItemKind;
  /** The maintenance line a fix is filed on (GRPH-1681); null/absent for every other item. */
  line_id?: string | null;
  /** GRPH-1683: `""` = not recorded, `security` = a security fix. */
  severity?: Severity;
  /** GRPH-1695: a fix's provenance. Sent on fixes only; null = "not recorded". */
  found_during?: string | null;
  /** Where this item's work lands (GRPH-832). `deploy` is refused to every spawned agent. */
  reach: Reach;
  /** Absent unless the item was filed through a project link (GRPH-2577). */
  filed_from?: FiledFrom | null;
  /** Cherry-pick onto `stable` (GRPH-2622). Absent when this item is not a backport.
   *  `on_stable` is false until the state is exactly that — a missing field is not landed. */
  backport?: {
    target: string;
    state: string;
    on_stable: boolean;
    pr: string;
    main_commit: string;
    stable_commit: string;
    branch: string;
    needs_signoff: boolean;
  } | null;
  created_at: string;
  updated_at: string;
  /** When it last reached `done` (GRPH-1134); null while it is not done. */
  done_at: string | null;
  /** Absent unless an open decision wait, or a ticket blocked on one. */
  question_state?: QuestionState | null;
  /** Closed as a duplicate or superseded (GRPH-1671): done, but delivered nothing. */
  resolution?: ItemResolution | null;
}

export interface ItemResolution {
  kind: "duplicate" | "superseded" | "moved";
  /** The item (or, for superseded, the PRD) that carries the work instead. Empty for `moved`. */
  of: string;
  /** For `moved` (GRPH-1979): the box the item went to, and its id there. */
  to?: { box_label: string; item_id: string } | null;
  reason: string;
  by: string;
  at: string;
}

/** The full record: `GET /items/{id}`, or the list with `?fields=full`. The project list
 * returns `Item` only — no description, evidence or bounce reason (GRPH-1228). */
export interface ItemDetail extends Item {
  description: string;
  evidence: EvidenceReceipt[];
  /** Why a reviewer sent it back. Survives the pin — the author reads it after reclaiming. */
  bounce_reason: string;
}

/** `retired` (GRPH-1175): unpublished from Memory, restorable for 14 days. */
export const SHARD_CLASSES = ["pitfall", "convention", "principle"] as const;
export type ShardClass = (typeof SHARD_CLASSES)[number];

export type ShardStatus = "candidate" | "published" | "rejected" | "retired";

export interface Shard {
  id: string;
  text: string;
  scope: string;
  source: string;
  status: ShardStatus;
  origin: string;
  item_id: string | null;
  project_id: string | null;
  fresh: boolean;
  /** AL-227: "" = human-only; else the signal that auto-acted ("similarity" | "llm"). */
  scoring_source: string;
  auto_confidence: number | null;
  /** "" = unclassified. */
  shard_class: ShardClass | "";
  created_at: string;
}

export interface GrillMessage {
  role: "user" | "agent";
  text: string;
}

export interface ShardCluster {
  size: number;
  representative: Shard;
  members: Shard[];
}

export interface ShardHit {
  shard: Shard;
  score: number;
}

// ── Lessons catalog (Observe → Lessons). Enums travel on the list envelope;
//    the page renders data.enums rather than a parallel copy. ────────────────
export interface LessonFilters {
  trend?: string;
  caught_state?: string;
  eligibility?: string;
  lesson_class?: string;
}

export interface LessonEnums {
  reaches: string[];
  lesson_classes: string[];
  unclassified_filter: string;
  caught_states: string[];
  eligibilities: string[];
  trends: string[];
  transferability_states: string[];
}

export interface EffectivenessList {
  score: number | null;
  trend: string;
  drop_reasons: string[];
}

export interface EffectivenessHistoryPoint {
  at: string;
  score: number | null;
  caught_state: string;
  outcome_id: number | null;
}

export interface EffectivenessDetail extends EffectivenessList {
  history: EffectivenessHistoryPoint[];
}

export interface Eligibility {
  state: string;
  independence: number | null;
  distinct_projects: number | null;
  distinct_users: number | null;
  cluster_scan: string;
  reason: string;
}

/** List row. history / origin_path are detail-only — do not chart them here. */
export interface LessonListRow {
  id: string;
  text: string;
  scope: string;
  source: string;
  status: string;
  origin: string;
  item_id: string | null;
  project_id: string | null;
  fresh: boolean;
  scoring_source: string;
  auto_confidence: number | null;
  created_at: string;
  reach: string;
  lesson_class: string;
  suggested_class: string | null;
  age_state: string;
  caught_state: string;
  effectiveness: EffectivenessList;
  eligibility: Eligibility;
  transferability: string;
}

export interface LessonOutcomeRow {
  id: number;
  shard_id: string;
  kind: string;
  source: string;
  related_item_id: string | null;
  related_shard_id: string | null;
  detail: string;
  created_at: string;
}

export interface LessonEvent {
  action: string;
  actor_type: string;
  actor_label: string;
  ts: string;
  meta: Record<string, unknown> | null;
}

export interface LessonDetail extends LessonListRow {
  effectiveness: EffectivenessDetail;
  origin_path: string;
  cluster: Shard[];
  unread_cluster_tags: string[];
  outcomes: LessonOutcomeRow[];
  events: LessonEvent[];
  originating_item: { id: string; title: string; status: string } | null;
}

export interface LessonList {
  enums: LessonEnums;
  results: LessonListRow[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

// ── In-app AI assistant (AL-175) ───────────────────────────────────────────
export interface AssistantThread {
  id: string;
  project_id: string;
  entity_type: "item" | "prd" | "document";
  entity_id: string;
  provider: string;
  model: string;
  title: string;
}

export interface ProposedAction {
  id: string;
  tool: string;
  summary: string;
  status: "pending" | "applied" | "rejected" | "reverted";
  /** Diagram proposal (GRPH-2710). Empty before means the body had no diagram. */
  before?: string;
  after?: string;
  before_lang?: string;
  after_lang?: string;
  diff?: string;
  /** Text proposal (GRPH-3396): the diff of the body an update would replace. */
  text_diff?: string;
}

export interface AssistantMessage {
  id: string;
  seq: number;
  role: "user" | "assistant" | "tool";
  content: string;
  tool_calls: { id: string; name: string; input: Record<string, unknown> }[];
  tool_results: { id: string; content: string; is_error: boolean }[];
  proposed_actions: ProposedAction[];
}

export interface AssistantThreadDetail extends AssistantThread {
  messages: AssistantMessage[];
}

export interface AssistantProvider {
  id: string;
  label: string;
  kind: string;
  chat_model: string;
  models: string[];
  configured: boolean;
  active: boolean;
}

export type ReviewSuggestion = "accept" | "reject" | "review";

export interface ScoredCandidate {
  shard: Shard;
  suggestion: ReviewSuggestion;
  confidence: number;
  reasons: string[];
  duplicate_of: string | null;
  judged?: boolean;
  grounded?: boolean | null;
  ready?: boolean | null;
  conflicts?: string[];
  judge_reason?: string;
  ungraded_reason?: string;
  judge_source?: string;
}

/** GRPH-1175: the five Memory triage queues, counted in one call. */
export type MemoryQueueKey =
  | "needs_decision"
  | "conflicts"
  | "duplicate_clusters"
  | "stale_or_wrong"
  | "published_unreviewed";

/** `count` is null only when `state` is `failed` — 0 is a measured zero, never a failure. */
export interface MemoryQueueCount {
  count: number | null;
  state: "ok" | "failed";
  error: string;
}

export interface StaleRecommendation {
  action: "keep" | "revise" | "retire" | "verify";
  confidence: number;
  reason: string;
}

/** A published shard that is stale or reported wrong. `ungraded` means the judge did not
 *  answer — `recommendation` is null then, never an invented one. */
export interface StaleShardRow {
  shard: Shard;
  why: string[];
  ungraded: boolean;
  ungraded_reason: string;
  recommendation: StaleRecommendation | null;
}

export interface ApplyRecommendationResult {
  shard_id: string;
  action: string | null;
  confidence: number | null;
  applied: boolean;
  reason: string;
  undo: "restore" | null;
}

/** On-demand LLM judge (GRPH-650). `verdict` XOR `cause` — a missing quality is not 0. */
export interface JudgeVerdict {
  keep: boolean;
  quality: number;
  reason: string;
}

export interface CandidateJudge {
  shard_id: string;
  verdict: JudgeVerdict | null;
  cause: string | null;
  cause_detail: string;
}

/** Which judge grades this project's memory, and can it (GRPH-995).
 *
 *  `judge` is a positive answer, not an absence: `similarity` means nothing else will grade
 *  this project's candidates. `falling_back` separates that from the operator's own choice —
 *  a decider that probed `valid` and then failed every `decide()` is `similarity` WITH
 *  `falling_back`, and the review page has to say so, because a queue of ungraded rows
 *  otherwise looks like a queue nobody has asked about yet. */
export interface JudgeStatus {
  judge_on: boolean;
  judge: "decider" | "chat" | "similarity" | "off";
  decider_configured: boolean;
  credential_label: string;
  falling_back: boolean;
  reason: string;
}

export interface RequestItem {
  id: string;
  project_id: string;
  type: RequestType;
  title: string;
  detail: string;
  by: string;
  votes: number;
  status: string;
  linked_to: string | null;
  ago: string;
  source_url: string;
  meta: Record<string, unknown>;
  attachment_ids: string[];
  created_at: string;
  published_at: string | null;
}

/** One comment on a request's operator thread (PRD-60 D9). `internal` is a private note. */
export interface RequestComment {
  id: string;
  body: string;
  visibility: "public" | "private";
  role: "submitter" | "team" | "internal";
  /** Display name; empty when the operator account is gone. */
  author: string;
  created_at: string;
}

/** A request or item that looks like this one. Advisory — never auto-merged. */
export interface DuplicateHint {
  kind: "request" | "item";
  id: string;
  title: string;
  score: number;
}

/** One row of the unified triage feed (GRPH-1135). `kind` picks the shape of the rest. */
/** The approved Triage design's views (GRPH-3344): the page opens on Needs you. */
export type TriageView = "needs_you" | "waiting" | "no_reason" | "all";
/** A row's own class. `receipt` is an answered decision: listed under All, counted in no view. */
export type TriageRowView = "needs_you" | "waiting" | "no_reason" | "receipt";
/** Needs-you groups, in rank order: holding up a drain, other work, other questions, the rest. */
export type TriageGroup = "drain" | "blocks" | "questions" | "other";
export type TriageWork = "feature" | "maintenance" | "not_filed";

interface TriageFeedBase {
  id: string;
  title: string;
  age_seconds: number;
  paths: string[];
  /** The view this row belongs to; All lists every row (GRPH-3344). */
  view: TriageRowView;
  /** The needs-you group, on a needs-you row only. */
  group?: TriageGroup;
  /** Why the row is ranked where it is, in words ("blocks 1 ticket"). */
  rank_reason?: string;
  /** The one next step, in words; "Not recorded" when the server has none. */
  next_step?: string;
  /** What is wrong; the question's issue text or the description's first paragraph. */
  issue?: string;
  /** Type of work: on a PRD, on a maintenance line, or not filed. */
  work?: TriageWork;
  /** The PRD this row is part of; null when it is not on one. */
  prd?: { id: string; title: string | null } | null;
  /** Recorded links to another PRD's tickets; absent when there are none. */
  affects?: { id: string; title: string; prd: string | null }[];
  /** The tickets this row holds up, with their status. */
  holds_up?: { id: string; title: string; status: string }[];
  /** The host the agent ran on: "Host not recorded" / "No agent has worked on this" when unknown. */
  outpost?: string;
  /** The asking agent (a question) or the last builder. No recorded model means no bot.
   *  `harness` is the program it ran in, when the feed recorded one. Vendor is not a harness. */
  agent?: { id: string; vendor: string; model: string; harness?: string } | null;
}

export interface TriageRequestRow extends TriageFeedBase {
  kind: "bug" | "feature" | "enhancement" | "feedback";
  by: string;
  votes: number;
  source: string;
  body: string;
  duplicate: { id: string; title: string; score: number; status: string } | null;
  /** Absent when nothing fits or the embedder is down — advisory, not a verdict. */
  suggested_prd?: { id: string; score: number };
}

/** An arbiter's recommendation on a decision wait (GRPH-3111). `hidden` means it is to be
 *  answered first: nothing but its existence is sent until the person has answered. */
export interface TriageRuling {
  id: number;
  kind: "recommend" | "decline";
  question_version: string;
  answer_first: boolean;
  hidden: boolean;
  outcome: "" | "accepted" | "answered_differently" | "passed_on";
  out_of_date?: boolean;
  option?: string;
  text?: string;
  reason?: string;
  would_change?: string;
  sources?: { kind: string; ref?: string; quote?: string }[];
  nothing_recorded?: string;
  model?: string;
  /** The program the arbiter ran in, when the feed recorded one. Absent is not a guess. */
  harness?: string;
  /** The arbiter's vendor, when the feed recorded one. A completed ruling often has neither. */
  vendor?: string;
  /** GRPH-3156. The preamble version in force when made: 0 = the project had none; null =
   *  made before the arbiter read the preamble (say neither). */
  preamble_version?: number | null;
  /** The arbiter's sentence on how this goes against what the app is for; "" when none. */
  purpose_conflict?: string;
  /** The sentence to show when the project had no preamble; "" otherwise. */
  no_preamble?: string;
  /** GRPH-3200: industry standards the arbiter's web search found. Not checked by Graphban. */
  standards?: { title: string; url: string; applies: string }[];
  /** True when the arbiter searched (with or without a standard to show). */
  standards_searched?: boolean;
  /** The label shown beside the standards; "" when there are none. */
  standards_note?: string;
  /** "No clear standard found." when it searched and listed none; "" otherwise. */
  no_standard_found?: string;
}

/** One arbiter child on the current version of a question. `same_model` is false when either model is blank. */
export interface TriageArbiterTry {
  n: number;
  model: string;
  asker_model: string;
  same_model: boolean;
  ended: string;
}

/** The asking agent's recommendation (GRPH-3345): one option or its own text, with a reason. */
export interface AskerRecommendation {
  option?: string;
  text?: string;
  reason: string;
}

export interface TriageBlockerRow extends TriageFeedBase {
  kind: "blocker";
  owner: string | null;
  blocked_seconds: number;
  reason: string;
  decision?: {
    question: string;
    options: string[];
    /** GRPH-3345. What the issue is, as the asking agent wrote it; absent on older questions. */
    issue?: string;
    /** GRPH-3345. The asking agent's own pick (an option or its text) and why; absent when none was filed. */
    asker_recommendation?: AskerRecommendation;
    /** Present on a feed from a server with the arbiter (GRPH-3111): only the current version's. */
    question_version?: string;
    rulings?: TriageRuling[];
    arbiter_tries?: TriageArbiterTry[];
    arbiter_left_to_person?: { reason: string } | null;
    /** GRPH-3351. Present only while an arbiter is recorded as working on this version. */
    arbiter_working?: { phase: "looking" | "writing"; model: string; harness: string } | null;
  };
  question_state?: QuestionState;
  /** Handed to a person but no one with access could be alerted (P75 D6). */
  nobody_alerted?: boolean;
  waiting_on?: { id: string; title: string; status: string };
  /** On a question row: the ticket it blocks (GRPH-1571). `blocks_more` counts further tickets. */
  blocks?: { id: string; title: string };
  blocks_more?: number;
  /** On a ticket row also waiting on questions: the questions, each its own row. */
  also_questions?: { id: string; question: string }[];
}

export interface TriageCollisionRow extends TriageFeedBase {
  kind: "collision";
  risk: "blocked" | "serialize";
  predicted: boolean;
  members: { id: string; title: string; owner: string | null; status: string }[];
  recommendation: string;
}

/**
 * Whether a drain will pick an answered ticket up (GRPH-1529). `scheduled` is a recorded
 * service drain between cycles (GRPH-1649). `unknown` is a failed read.
 */
export interface DrainNote {
  status: "live" | "scheduled" | "not_live" | "unknown";
  prd: string | null;
  message: string;
  /** Only when no drain is running: the command that starts one for this PRD. */
  command?: string;
}

/** A decision answered in the last day (GRPH-1529): a receipt, counted in no tab. */
export interface TriageAnsweredRow extends TriageFeedBase {
  kind: "answered";
  question: string;
  answer: string;
  by: { agent: string | null; user: string | null };
  source: { kind: string; ref: string | null } | null;
  quote: string | null;
  /** "answered by <person>" or "answered from <source> by <agent>". */
  answered_by: string;
  drain: DrainNote;
  /** The recommendation made on the question, shown now it is answered (GRPH-3111). */
  rulings?: TriageRuling[];
  /** The ticket the answered question blocked, so an alert's ticket key still finds the row (GRPH-1655). */
  blocks?: { id: string; title: string };
}

/** A pending PRD-link request addressed to this project (GRPH-2668). The receiving project's
 *  Triage is its inbox, and a person who may decide accepts or declines it there. `from` is the requesting PRD
 *  (key only — a pending link shares no title); `to` is this project's own PRD. */
export interface TriagePrdLinkRow extends TriageFeedBase {
  kind: "prd_link";
  by: string;
  reason: string;
  from: { id: string };
  to: { id: string; title: string | null };
  /** The viewer has write access to this project, so may accept or decline (GRPH-2810). */
  can_decide: boolean;
}

/** A pending project-link request addressed to this project (GRPH-3496). The owner
 *  sees it where questions for them already appear. `can_decide` is whether the
 *  viewer is the signed-in owner of this project. */
export interface TriageProjectLinkRow extends TriageFeedBase {
  kind: "project_link";
  by: string;
  reason: string;
  from: { id: string; name: string | null };
  to: { id: string; name: string | null };
  can_decide: boolean;
  /** What the asker wants in each direction; the owner may turn some off (GRPH-3667). */
  forward_actions?: string[];
  back_actions?: string[];
  agree_contract?: boolean;
}

/** The clause question a contract negotiation asked, shown in the linked project too (GRPH-3671). */
export interface TriageNegotiationQuestionRow extends TriageFeedBase {
  kind: "negotiation_question";
  question: string | null;
  options: string[];
  link_id: string | null;
  negotiation_id: string;
  clause_id: number | null;
  cause: string;
  action?: string | null;
  from: { id: string; name: string | null };
  to: { id: string };
}

export type TriageFeedRow =
  | TriageRequestRow
  | TriageBlockerRow
  | TriageCollisionRow
  | TriageAnsweredRow
  | TriagePrdLinkRow
  | TriageProjectLinkRow;

export interface TriageFeed {
  rows: TriageFeedRow[];
  counts: Record<TriageView, number>;
  /** Sources that did not answer; their kinds are missing from `rows`, not clear. */
  failed_sources: string[];
  /** Rows in Response Needed only; Checking context is not waiting on a person (GRPH-P75 D1). */
  waiting_on_person?: number;
  /** GRPH-3433: why no recommendation is coming while the arbiter is on for the project; null when one is, or it is off. */
  arbiter_not_coming?: ArbiterNotComing | null;
}

/** GRPH-3433: the watcher is not set up, has not checked in, or is paused. Never names a machine. */
export interface ArbiterNotComing {
  state: "not_set_up" | "not_checking_in" | "paused";
  text: string;
  resume_at: string | null;
  /** The newest check-in of any machine; set only when `not_checking_in`. */
  last_checked_at?: string | null;
}

export type ArbiterWatcherState = "not_set_up" | "running" | "not_checking_in" | "paused";
export type ArbiterMode = "follow" | "on" | "off";

/** GET /api/settings/arbiter (GRPH-3424). */
export interface ArbiterSetting {
  on: boolean;
  model: string;
  max_running: number;
  choices: { model: string; harness: string; name: string; tier: string }[];
  last_failure: string;
  can_change: boolean;
  pause?: unknown;
}

export interface ArbiterMachine {
  machine: string;
  model: string;
  last_checked_at: string;
  check_every_seconds: number;
  state: "running" | "not_checking_in" | "paused";
  paused_reason: string | null;
  resume_at: string | null;
}

export interface ArbiterAgreement {
  recommendations: number;
  accepted: number;
  answered_differently: number;
  passed_on: number;
  agreement: number | null;
}

export interface ArbiterProjectRow {
  id: string;
  name: string;
  setting: ArbiterMode;
  on: boolean;
  has_preamble: boolean;
  waiting: number;
  own_watcher: boolean;
  agreement: ArbiterAgreement;
}

/** GET /api/settings/arbiter/status (GRPH-3433). `machines`, `server` and `last_failure` are null for a non-admin. */
export interface ArbiterStatus {
  state: ArbiterWatcherState;
  projects: ArbiterProjectRow[];
  machines: ArbiterMachine[] | null;
  server: (Pick<ArbiterSetting, "on" | "model" | "max_running"> & {
    agreement: ArbiterAgreement;
    resume_at: string | null;
    /** Questions an arbiter is on now (an expired start is not counted), and those still waiting. */
    looking_into: number;
    waiting: number;
  }) | null;
  last_failure: { what: string; do: string } | null;
}

/** GET /api/settings/arbiter/keys (GRPH-3426): never a plaintext. */
export interface ArbiterKeyRow {
  id: string;
  name: string;
  prefix: string;
  created_at: string;
  last_used: string | null;
  revoked: boolean;
  watchers: { machine: string; model: string; check_every_seconds: number; last_checked_at: string }[];
}

export interface TriageRow {
  request: RequestItem;
  /** Null means "compared, nothing matched" — the comparison always runs. */
  duplicate: DuplicateHint | null;
}

// ── The super galaxy (PRD-21 D3) ──────────────────────────────────────────
/** The file, and the fact found in it, that proves an edge between two repos. */
export interface EdgeEvidence {
  file: string;
  fact: string;
}

export interface GalaxyNode {
  id: string;
  tag: string;
  name: string;
  accent: string;
  /** Package names this project publishes — the registry siblings resolve against. */
  provides: string[];
  node_count: number;
  /** False = no deployment has pushed a graph yet. Distinct from "has no structure". */
  pushed: boolean;
}

export interface GalaxyEdge {
  id: string;
  src: string;
  dst: string;
  kind: "depends_on" | "serves" | "declared";
  resolved_name: string;
  /** Never empty — an edge that cannot name its proof is refused server-side. */
  evidence: EdgeEvidence[];
  weight: number;
  /** False = the evidence is no longer declared. Faint, never removed. */
  fresh: boolean;
  reason: string;
  updated_at: string | null;
}

export interface Galaxy {
  nodes: GalaxyNode[];
  edges: GalaxyEdge[];
  /** Names two projects both claim. These draw no edge, and saying so is the point. */
  collisions: { name: string; project_ids: string[] }[];
}

export interface ApiKey {
  id: string;
  name: string;
  prefix: string;
  scopes: string[];
  /** Optional MCP tool tiers (GRPH-571). Absent/empty = the core manifest. */
  tool_tiers?: string[] | null;
  /**
   * How many tools this key's `tools/list` advertises — the server's number, from the same
   * manifest the MCP endpoint ships the key. `null` = the key calls no MCP tools (a link
   * key); absent = an older server that does not report it, which is shown as nothing, not 0.
   */
  tool_count?: number | null;
  project_id: string | null;
  last_used: string | null;
  created_at: string;
  expires_at: string | null;
  revoked: boolean;
  /** Set when Fleet minted this for a wave. Null/absent = hand-minted, never swept. */
  fleet_wave?: string | null;
  /** Bound to one review seat and one item. The key list groups these together. */
  review_seat_id?: string | null;
  /** Which surface minted it. Null/absent = unknown (an older gban), NOT `web`. */
  origin?: ApiKeyOrigin | null;
  /** Who owns it (GRPH-2720). Null = minted before owners. */
  owner_kind?: "session" | "person" | "org" | null;
  owner_id?: string | null;
  session_id?: string | null;
  /** The single act that revoked it. Null on a live key or one revoked before acts existed. */
  revoked_act?: ApiKeyRevokedAct | null;
  revoked_at?: string | null;
  successor_id?: string | null;
  /**
   * Minted before owners (GRPH-2722): listed under "No owner" until gban/gbfleet adopts it on
   * the machine that holds it, a person revokes it, or it goes 30 days unused. Absent = an
   * older server that does not say, which is treated as owned rather than guessed at.
   */
  unowned?: boolean;
  /** Set on a live unowned key = "adoption failing", with the last error. */
  adoption_error?: string | null;
  adoption_failed_at?: string | null;
}

export type ApiKeyRevokedAct = "sign_out" | "idle" | "adoption" | "owner_ending" | "person";

export type ApiKeyOrigin = "web" | "gban_setup" | "gban_swamp_setup" | "fleet" | "quickstart";

export interface ApiKeyCreated extends ApiKey {
  plaintext: string;
}

export interface ChatResponse {
  reply: string;
  shards: ShardHit[];
}

export type LlmMode = "stub" | "local" | "cloud";

export interface PlatformConfig {
  project_id: string;
  llm_mode: LlmMode;
  local_base_url: string;
  local_model: string;
  cloud_provider: string;
  cloud_model: string;
  github_connected: boolean;
  github_account: string;
  github_repo: string;
  github_scope: string;
  gdrive_connected: boolean;
  gdrive_account: string;
  gdrive_folder: string;
  rate_limit_per_min: number;
  turnstile_sitekey: string;
  turnstile_secret_set: boolean;
  active_chat_provider: string;
  /** Provider actually serving chat right now (live). "stub" → no real AI is in effect. */
  effective_chat_provider: string;
  provider_config: Record<string, ProviderConfigView>;
  public_share_enabled: boolean;
  /** PRD-43 D4: per-surface flags replacing the single public_share_enabled switch. */
  intake_enabled: boolean;
  public_form_enabled: boolean;
  public_roadmap_enabled: boolean;
  public_issues_enabled: boolean;
  public_requests_enabled: boolean;
  capture_identity: boolean;
  share_token: string | null;
  /** PRD-43 D1: prefix of the current ingest token (gbfb_…). Empty = none minted. */
  ingest_token_prefix: string;
  /** AL-137 D8: whether this project's code graph pushes to the linked cloud. */
  sync_graph: boolean;
}

export type SyncProjectStatus = "live" | "stale" | "paused" | "unsynced" | "empty";

export interface SyncProjectState {
  /** GRPH-1517: the cloud project this one maps to. Unmapped is local only. */
  mapped?: boolean;
  cloud_project_id?: string | null;
  /** GRPH-1562: the cloud project's tag (☁ CORE). "" until a projects read fills it (☁ ?). */
  cloud_project_tag?: string | null;
  last_push_at?: string | null;
  last_push_result?: "ok" | "refused" | "unknown" | null;
  last_push_reason?: string | null;
  project_id: string;
  name: string;
  /** Whether the current user may push/purge this project (drives control enablement). */
  writable: boolean;
  sync_graph: boolean;
  total_nodes: number;
  synced_nodes: number;
  pending: number;
  last_synced_at: string | null;
  status: SyncProjectStatus;
  /** GRPH-3438: the sharing setting, readable by a project owner who cannot change it. */
  share_details?: boolean;
  /** GRPH-3448: sharing is off here but the console last stored `on`. */
  share_details_unconfirmed?: boolean;
  /** What is sent: `full` only when this server and the console both chose full sync. */
  effective_sync?: "full" | "summaries" | null;
}

export interface SyncBundle {
  bundle_version: number;
  project_id: string;
  nodes: unknown[];
  edges: unknown[];
  node_count: number;
  edge_count: number;
}

export interface SyncStatus {
  linked: boolean;
  /** "web" = DB link set from this page · "env" = baked-in SYNC_CLOUD_URL · "" = unlinked. */
  source: "web" | "env" | "";
  cloud_url: string;
  org: string;
  credential_set: boolean;
  linked_at: string | null;
  telemetry_share?: boolean;
  last_contribution_at?: string | null;
  last_contribution_rows?: number | null;
  last_floors?: { cleared?: boolean; reason?: string; orgs?: number; n_band?: string } | null;
  last_redacted_models?: number | null;
  last_snapshot_at?: string | null;
  /** GRPH-2304: the tier-routing savings rows the last contribution sent, as sent. */
  last_savings_rows?: SavingsContributionRow[] | null;
  projects: SyncProjectState[];
  /** GRPH-1517 deployment link — never the token or the key. */
  linked_email?: string;
  signed_in?: boolean;
  sign_in_pending?: boolean;
  /** A migrated key link not yet signed in (L6). */
  legacy?: boolean;
  /** GRPH-1537: is the viewer a box admin (may link, re-point or unlink)? Absent on an older API. */
  can_link?: boolean;
  /** GRPH-1537: the baked-in SYNC_CLOUD_URL, "" when unset — even before any link exists. */
  console_url_env?: string;
  /** The link's own answer: ok | refused | unknown; null when no credential is held. */
  state?: "ok" | "refused" | "unknown" | null;
  /** GRPH-1575: the sign-in in flight (box admins only) — the code a person types, never the
   *  device code. null when nothing is in flight. */
  pending_sign_in?: {
    console_url: string;
    user_code: string;
    verification_url: string;
    expires_at?: string | null;
    interval?: number | null;
  } | null;
  /** GRPH-2537: undismissed PRD renames. Absent on an older API, empty when none are open. */
  renumbers?: PrdRenumberNotice[];
}

export interface PrdRenumberNotice {
  id: number;
  project_id: string;
  prd_id: string;
  old_id: string;
  new_id: string;
  /** pending until the pull after the rename, then held or absent. */
  console_spec: "pending" | "held" | "absent" | string;
  /** ``id`` is the row that was rewritten: a PRD or item id, or a version's integer id. */
  citations: { where: string; id: string | number; owner: string }[];
  message: string;
}

export interface LinkStartResult {
  status: "started" | "refused" | "unknown";
  console_url?: string;
  user_code?: string;
  verification_url?: string;
  expires_at?: string;
  interval?: number;
  reason?: string;
}

export interface LinkPollResult {
  status: "approved" | "pending" | "refused" | "unknown";
  org?: string;
  email?: string;
  reason?: string;
}

export interface CloudProject {
  id: string;
  /** GRPH-1562: the project's tag on the console — what ☁ TAG shows. */
  tag?: string;
  name: string;
}

export interface SyncMappingRow {
  local_project_id: string;
  cloud_project_id: string | null;
  cloud_project_tag?: string | null;
  last_push_result: "ok" | "refused" | "unknown" | null;
  last_push_reason: string | null;
}

/**
 * Full-sync progress from `GET /api/sync/projects` (GRPH-1739).
 * `off` is not a progress reading: the project is local or digests and is not pushing.
 * A cleared manifest must not come back as `running`.
 */
export type SyncBackfill =
  | { state: "off" }
  | {
      total: number;
      confirmed: number;
      parked: number;
      state: "running" | "done" | "parked" | "refused";
    };

export interface LocalSyncProject {
  project_id: string;
  /** No mapping row is `local`. It is not reported as digests. */
  sync_level: "sync" | "digests" | "local";
  cloud_permission: "read_only" | "comments" | "proposals" | null;
  backfill: SyncBackfill;
  queued: number;
  parked: { count: number; reasons: string[] };
  backlog_bytes: number;
  /**
   * The outbox table is at its 100 MB cap. `false` means that table was measured
   * and is under the cap. `null` means this read did not measure it — not "fine".
   */
  backlog_full: boolean | null;
  /** Why the queue is not moving. Null means it is not held. */
  held_by: "budget" | "retry_after" | "contract" | "rate_limit" | null;
  /** Set while the console's rate limit has refused pushes 5 times in a row. */
  rate_limit?: { count: number; retry_after: number | null } | null;
  last_push_at: string | null;
  /** `unknown` is a real result. It is not a success. */
  last_push_result: "ok" | "refused" | "unknown" | null;
  /** GRPH-3448: the sharing setting (host names, recommendations, arbiter status). */
  share_details?: boolean;
  /** Sharing is off here but the console last stored `on`: it has not confirmed deleting. */
  share_details_unconfirmed?: boolean;
  /** What is sent: `full` only when this server and the console both chose full sync. */
  effective_sync?: "full" | "summaries" | null;
}

export interface SyncBudget {
  bytes_per_min: number;
  requests_per_min: number;
}

export interface ProjectSyncResult {
  /** GRPH-2660: a move to sync answers `{state: running, seeding: true}` at once — the seed runs
   *  after the response, so there are no counts yet (not 0 of 0). The status read has them. */
  project: Omit<LocalSyncProject, "backfill"> & { backfill: SyncBackfill | { state: "running"; seeding: true } };
  backfill: ({
    state: "running" | "done" | "parked" | "refused";
    total?: number;
    confirmed?: number;
    parked?: number;
    seeding?: boolean;
    seeded?: number;
    skipped?: number;
    reason?: string | null;
    owner_label?: string | null;
  }) | null;
}

export interface CloudProjectsResult {
  status: "ok" | "refused" | "unknown";
  projects?: CloudProject[];
  reason?: string;
  mapping: SyncMappingRow[];
  /** Absent means this response was not the project-sync read. An empty list means none exist. */
  local?: LocalSyncProject[];
}

export interface ProjectPushResult {
  project_id: string;
  status: "done" | "refused" | "unknown";
  nodes?: number;
  edges?: number;
  reason?: string;
  at?: string | null;
}

/** `GET /api/sync/org` — the Organization window (GRPH-1223/1225). Unlinked is `{linked: false}`
 *  and nothing else. Unreachable keeps the last known identity, but `counts` is null and every
 *  other deployment's figures are null — never the last numbers shown as current. */
export interface SyncOrgDeployment {
  name: string;
  projects: number | null;
  here: boolean;
  last_sync_at: string | null;
}

export interface SyncOrgOverview {
  linked: boolean;
  reachable?: boolean;
  unreachable_since?: string | null;
  fetched_at?: string | null;
  /** `host` is the org's `<slug>` (or a full host); null when it has not claimed one. */
  org?: { name: string; host: string | null; plan: string | null } | null;
  /** The LINKING credential's org role — not the viewer's. */
  role?: string | null;
  counts?: { members: number; teams: number; policy_rules: number; deployments: number } | null;
  deployments?: SyncOrgDeployment[] | null;
  /** Whether the viewer is a box admin, so may unlink. */
  can_unlink?: boolean;
}

// ── Gitops delivery contract (GRPH-P31) ────────────────────────────────────
// Unset is unmeasured, never "use main". `source` is how overlay bind works:
// only `project` is this row's overlay; `org` must render empty + inherit.
// `projects` is always an array (empty org ≠ ungoverned via a missing field).

export type GitopsSource = "project" | "org" | "unmeasured";
export type GitopsControlState = "local" | "linked_set" | "linked_unset" | "linked_unreachable";

export interface GitopsField<out T = string | boolean | null> {
  value: T;
  source: GitopsSource;
}

export interface GitopsProjectRef {
  id: string;
  name: string;
  tag: string;
}

export interface GitopsWas {
  base_branch: string | null;
  no_push_to_base: boolean | null;
  branch_name_pattern: string | null;
  pr_title_pattern: string | null;
  reviewer_bar: string | null;
}

export interface GitopsView {
  project_id: string | null;
  org_id: string | null;
  fields: {
    base_branch: GitopsField<string | null>;
    no_push_to_base: GitopsField<boolean | null>;
    branch_name_pattern: GitopsField<string | null>;
    pr_title_pattern: GitopsField<string | null>;
    reviewer_bar: GitopsField<string | null>;
  };
  control: {
    state: GitopsControlState;
    writable: boolean;
    message: string;
  };
  was: GitopsWas | null;
  version_from: GitopsField<string | null>;
  /** Path or URL of this repo's cut process. Unmeasured is not docs/release.md. */
  release_defined_in: GitopsField<string | null>;
  model: GitopsField<string | null>;
  /** Tracker parent filed for the current named model. Null when unmeasured or none filed. */
  plan: { id: string; title: string } | null;
  /** Org GET roster. Identity only; overlay values stay on per-project GET. */
  projects: GitopsProjectRef[];
}

/** Omit a key = no change. JSON `null` = clear to unmeasured/inherit. */
export type GitopsPatch = {
  base_branch?: string | null;
  no_push_to_base?: boolean | null;
  branch_name_pattern?: string | null;
  pr_title_pattern?: string | null;
  reviewer_bar?: string | null;
  version_from?: string | null;
  release_defined_in?: string | null;
  model?: string | null;
};

export type ProviderKind = "stub" | "anthropic" | "openai" | "ollama" | "systemone";

export interface AiProvider {
  id: string;
  label: string;
  kind: ProviderKind;
  embeds: boolean;
  /** What model type(s) this provider serves: "chat", "embed", "decide", or comma-combo. */
  serves: string;
  base_url: string;
  chat_model: string;
  /** Selectable models the catalogue offers for this provider; absent = just `chat_model`. */
  models?: string[];
  embed_model: string;
  auth: boolean;
}

export interface ProviderConfigView {
  base_url: string;
  chat_model: string;
  embed_model: string;
  key_set: boolean;
}

export interface ProviderConfigUpdate {
  api_key?: string;
  base_url?: string;
  chat_model?: string;
  embed_model?: string;
}

/** The two files the auditor export comes in (GRPH-P97 §4). */
export type AuditExportFormat = "json" | "csv";

/** Project roles that may download the auditor export (GRPH-3131). */
export const AUDIT_EXPORT_ROLES: readonly string[] = ["owner", "admin"];

export interface Member {
  user: User;
  role: string;
  access: string;
}

// Mirrors `STATUSES` in backend/app/services/prds.py. `closed` was missing here for as
// long as it existed there, and `Record<PrdStatus, …>` was exhaustive over the WRONG
// union — so the compiler had nothing to say while the PRD page crashed on real data
// (GRPH-458). `test_prd_status_union` fails if the two drift again.
export type PrdStatus = "draft" | "review" | "approved" | "closed";

/** The completion standard (PRD-15). `approved` is REACHED when every dimension is
 *  resolved or deferred — it is not a status anyone picks. */
export type GrillOutcome = "resolved" | "deferred" | "unanswered";

export interface GrillDimensionState {
  outcome: GrillOutcome;
  note: string;
  turn_seq: number | null;
  /** A provider id, `stub` (answers counted, substance NOT assessed), or `author`. */
  graded_by: string;
  question: string;
}

export interface IntentDiffLine { op: "+" | "-" | "="; text: string }

export interface IntentDiffSection {
  title: string;
  state: "unchanged" | "modified" | "renamed" | "added" | "removed";
  was?: string;
  lines?: IntentDiffLine[];
}

export interface IntentDiff {
  governed: boolean;
  baseline_version: string | null;
  pending: { reason_type: string; reason: string; requested_by: string } | null;
  sections: IntentDiffSection[];
  changed?: number;
}

/** Recent calls that could measure their own model-load time (GRPH-P15 follow-up).
 *
 *  `reporting` is load-bearing: zero reloads out of zero measurable calls is not a clean
 *  bill of health, and a panel that cannot tell those apart would report a box that
 *  reloads on every call as fine. Anthropic and OpenAI never report loading at all. */
export interface ModelLoads {
  window: number;
  reporting: number;
  reloads: number;
  reload_ms_total: number;
  worst_ms: number;
  models: string[];
}

/** GET /api/platform/stack — derived architecture map (GRPH-1034 / PRD-P51 §2). */
export type StackLiveness =
  | "reachable"
  | "unreachable"
  | "unknown"
  | "not_configured"
  | "uncalibrated";

export interface StackFact {
  key: string;
  value: string;
  provenance: string;
}

export interface StackNode {
  id: string;
  label: string;
  title: string;
  kind: "deployable" | "infra" | "external" | "agent" | string;
  ring: 1 | 2 | 3 | number;
  scope: "instance" | "project" | string;
  host: string;
  liveness: StackLiveness;
  surfaces: string[];
  extensions: string[];
  facts: StackFact[];
  outposts?: { host: string; online: number; agents: number }[];
  provider_kind?: string;
  /** `app` for the project's own boxes (code map or posted record), `graphban` for the
   * instance. Absent on an older API: treat as `graphban` unless the id is an app id. */
  plane?: "app" | "graphban" | string;
  /** Client-only: the boxes a collapsed "Built with Graphban" box stands for. */
  members?: string[];
  /** Where a posted-record box was read from (GRPH-1098). */
  provenance?: { file?: string; rule?: string; line?: number };
}

/** Freshness of the posted app topology record (GRPH-1098 / PRD-P55 §2). */
export type StackMappingState = "mapped" | "stale" | "unmapped" | "freshness_unknown";

export interface StackMapping {
  state: StackMappingState | string;
  mapped_sha: string | null;
  head_sha: string | null;
  previous_mapped_sha: string | null;
  producer_id: string | null;
  producer_version: string | null;
  mapped_at: string | null;
  posted_by: string | null;
}

export interface StackEdge {
  from: string;
  to: string;
  protocol: string;
  label: string;
  /** `set` is a live assignment. `documented` is a commented template key. */
  state?: "set" | "documented" | string;
  provenance?: { file?: string; rule?: string; line?: number };
  /** Every source of this edge. The first is also `provenance`. */
  provenances?: { file?: string; rule?: string; line?: number }[];
}

export interface StackTopology {
  project_id: string;
  generated_at: string;
  hosts: { id: string; label: string; nodes: string[] }[];
  nodes: StackNode[];
  edges: StackEdge[];
  empties: { id: string; message: string }[];
  catalog: {
    providers_total: number;
    providers_wired: number;
    unwired_count: number;
  };
  identity: {
    api_version: string;
    api_git_sha: string;
    web_bundle_sha: string | null;
    schema_revision: string | null;
    db_engine: string | null;
    mcp_tools: number;
  };
  /** Does this project write Graphban's source (#1020 markers)? Absent on an older API. */
  graphban_source?: "owned" | "not_owned" | "unknown" | string;
  /** Absent on an older API, which reads as unmapped — never as mapped. */
  mapping?: StackMapping;
}

/** GET /api/platform/stack/health — code-health overlay (GRPH-1035 / PRD-P51 §3). */
export type ScanHealthState =
  | "clean_at_sha"
  | "has_findings"
  | "never_scanned"
  | "stale";

export interface StackScanFinding {
  severity: string;
  summary: string;
  path: string;
  link_kind?: string | null;
  link_ref?: string | null;
  advisory_id?: string;
  dependency?: "direct" | "transitive";
  fixed_version?: string;
  kind?: string;
  count?: number;
  /** Tag an item filed from this finding carries; absent on open-work findings. */
  filed_key?: string | null;
  /** The item already filed for it, if any. */
  filed_item?: string | null;
}

export interface StackScanCta {
  kind: "rerun" | "add_scanner";
  path: string;
  filed_key: string;
  filed_item: string | null;
}

export interface StackScanCategory {
  label: string;
  state: ScanHealthState;
  scanner: string | null;
  scanner_version?: string | null;
  scanned_sha: string | null;
  scanned_at: string | null;
  findings: StackScanFinding[];
  note?: string | null;
  live?: boolean;
  reported_by?: string | null;
  /** Config only (GRPH-3510): what the repository chose to leave out. Absent when nothing. */
  skipped_paths?: string[];
  skipped_checks?: string[];
  /** Offered on a stale / never-scanned cell only. */
  cta?: StackScanCta | null;
}

export interface StackComponentHealth {
  id: string;
  path: string;
  head_sha: string | null;
  rollup: {
    label: string;
    state: ScanHealthState;
    worst_severity: string | null;
    severity_badges: { severity: string; count: number }[];
    meta: string;
    finding_count: number;
  };
  categories: Record<string, StackScanCategory>;
}

/** GRPH-3186: the project's kept dependency inventory (GET /platform/stack/inventory). */
export interface StackInventory {
  project_id: string;
  kept: boolean;
  head_sha: string | null;
  note?: string;
  scan_id?: string;
  scanned_sha?: string;
  scanned_at?: string | null;
  components?: number;
  no_licence?: number;
  stale?: boolean;
  stale_reasons?: string[];
  download_url?: string;
}

export interface StackHealth {
  project_id: string;
  head_sha: string | null;
  generated_at: string;
  components: StackComponentHealth[];
  scored: false;
}

export interface GrillState {
  prd_id: string;
  turns: { seq: number; role: string; text: string; via: string; actor: string }[];
  questions: number;
  answers: number;
  grilled: boolean;
  dimensions: Record<string, GrillDimensionState>;
  outstanding: string[];
  deferred: string[];
  complete: boolean;
  /** What still holds approval besides the four areas, in the server's words. */
  outstanding_questions?: string[];
  /** FALSE means the outcomes above were not judged against the newest answer — the
   *  grader could not be asked. Without it, a dead grader and a thin answer look the
   *  same to whoever is answering (GRPH-485). */
  graded: boolean;
  ungraded_reason: string;
  /** Answers that changed nothing. A grill can be perfectly healthy and still be going
   *  nowhere, and until this nothing said so — the author was left to notice it. */
  stall: { answers_since_progress: number; stalled: boolean; since_seq: number };
}

export interface PrdSummary {
  id: string;
  title: string;
  status: PrdStatus;
  version: string;
  linked: string[];
  updated_at: string;
  /** When the PRD closed (from its close record); null if not closed. */
  closed_at?: string | null;
  /** GRPH-1140 rollup of linked requests; absent on older servers. */
  request_count?: number;
  request_votes?: number;
  request_types?: Partial<Record<RequestType, number>>;
}

/** One request linked to a PRD (GET /prds/{id}/requests). */
export interface PrdLinkedRequest {
  id: string;
  title: string;
  type: RequestType;
  votes: number;
  status: string;
  by: string;
  created_at: string | null;
  /** The linked item's key (e.g. GRPH-123); null when unlinked. */
  linked_to: string | null;
}

export interface PrdRequestSuggestion {
  request_id: string;
  title: string;
  type: RequestType;
  votes: number;
  score: number;
}

/** `available: false` means the embedder failed — NOT "nothing matches". */
export interface PrdRequestSuggestions {
  available: boolean;
  suggestions: PrdRequestSuggestion[];
}

export interface Prd extends PrdSummary {
  project_id: string;
  body: string;
  created_at: string;
  updated_at: string;
  /** GRPH-P115 D2: opted in to standing watchers, and the merge choice inside that opt-in. */
  watcher_opt_in?: boolean;
  watcher_merge?: boolean;
  /** GRPH-2406: who set the opt-in last; null when never set. */
  watcher_opt_in_source?: WatcherOptInSource;
  /** GRPH-3008: what cites this PRD. Null while the citation table is not built; `[]` means
   *  the table was read and nothing cites it. Older servers leave both out. */
  cited_by?: CitedBy[] | null;
  cited_by_state?: CitedByState;
  /** GRPH-3008: on a save's reply only — other sources' citations into a heading the save
   *  removed or renamed. The save is stored either way. Null while the table is not built. */
  broken_citations?: BrokenCitation[] | null;
}

/** GRPH-3008: `built` once the citation table holds every stored body's citations. */
export type CitedByState = "built" | "not_built";

/** GRPH-3008: one stored citation that targets the thing read. `source_id` is a PRD or item
 *  key, or a document id. */
export interface CitedBy {
  source_kind: "prd" | "item" | "preamble" | "reference" | "contract";
  source_id: string;
  title: string;
  token: string;
}

export type BrokenCitation = Omit<CitedBy, "title">;

/** GRPH-2406, GRPH-2726: `person` switched on the PRD's page; `project_setting` turned on at approval by
 * the project's override; `org_setting` turned on at approval by the org default the project inherits. */
export type WatcherOptInSource = "person" | "project_setting" | "org_setting" | null;

/** GRPH-2307: `GET /prds/{id}/watcher-opt-in` — the state, and whether THIS person may switch it. */
export interface WatcherOptIn {
  prd: string;
  opt_in: boolean;
  merge: boolean;
  /** GRPH-2406: who set the opt-in last. Older servers leave it out. */
  source?: WatcherOptInSource;
  can_set: boolean;
  /** Why `can_set` is false (the PUT's refusal); null when it is true. */
  reason: string | null;
}

/** GRPH-2307: one row of `GET /fleet/watchers` — a watcher by its wave tag. */
export interface WatcherRow {
  watcher: string;
  paused: boolean;
  /** Its newest notice; null for a tag known only by its pause. */
  last_kind: "watcher_cap" | "watcher_refused" | "watcher_notice" | null;
  last_title: string | null;
  last_at: string | null;
}

export interface PrdCoverageSection {
  section: string;
  /** False for framing prose (Problem, Goals, Non-goals, …) — never counted as a gap. */
  implementable: boolean;
  item_count: number;
  /** Delivered items — excludes ones closed as duplicate/superseded (GRPH-1672). */
  done: number;
  /** Closed as duplicate or superseded: `done` on the board, delivered nothing. */
  resolved: number;
  by_status: Record<string, number>;
  gap: boolean;
  /** Heading with no substance (placeholder / blank). Not a task gap. */
  empty: boolean;
  high_fidelity: number;
  open_high_fidelity: number;
  item_ids: string[];
}

/** GRPH-235: the paste-ready handoff returned by POST /prds/{id}/grill/prototype. */
export interface PrototypeEmitOut {
  prd: string;
  item: string;
  dimension: string;
  prompt_pack: string;
  turn_seq: number;
}

/** What the verdict route came back with — the fidelity flip is a PROPOSAL here,
 *  confirmed by the author PATCHing the item, never applied by the server. */
export interface PrototypeVerdictOut {
  prd: string;
  item: string;
  dimension: string;
  turn_seq: number;
  artifact_url: string;
  fidelity: string;
  fidelity_proposal: {
    item: string;
    from: string;
    to: string;
    confirmed: boolean;
    how: string;
  } | null;
}

export interface PrdCoverage {
  prd_id: string;
  title: string;
  status: PrdStatus;
  sections: PrdCoverageSection[];
  section_count: number;
  /** Buildable sections — the denominator coverage is measured against. */
  implementable_sections: number;
  sections_with_tasks: number;
  gaps: string[];
  /** False when the body has no `##` headings — `empty_sections: []` is then not a clean pass. */
  shaped: boolean;
  empty_sections: string[];
  total_items: number;
  done_items: number;
  /** Closed as duplicate/superseded — not in `done_items` nor the `percent_done` denominator. */
  resolved_items: number;
  percent_done: number;
  open_high_fidelity: number;
}

/** Pre-approval quality (GRPH-80). `ready` is null when ungraded — never a quiet false. */
export interface PrdEvalCompleteness {
  dimension: string;
  label: string;
  state: "present" | "missing" | "thin";
  section: string | null;
}

export interface PrdEval {
  prd_id: string;
  judged: boolean;
  ready: boolean | null;
  cause: string;
  ungraded_reason: string;
  mechanical_ready: boolean;
  completeness: PrdEvalCompleteness[];
  missing: string[];
  thin: string[];
  coverage_gaps: string[];
  empty_sections: string[];
  shaped: boolean;
  implementable_sections: number;
  coverage_note: string;
  ambiguous: string[];
  untestable: string[];
  callouts: string[];
  judge_reason: string;
}

export interface PrdVersion {
  id: number;
  version: string;
  date: string;
  note: string;
  body: string;
  created_at: string;
}

export interface RoadmapPhase {
  key: string;
  name: string;
  window: string;
  color: string;
  done: number;
  total: number;
  milestones: { title: string; tag: string; done: boolean }[];
}

/** GRPH-2345/2346/2347: the roadmap built from PRD state. Every PRD sits in one lane, placed
 *  on read by the rule named in `rule`. */
export type RoadmapLaneKey = "now" | "next" | "later" | "shipped";

export interface RoadmapRef {
  id: string;
  key: string | null;
  title: string | null;
}

export interface RoadmapWait {
  kind: "item" | "person" | "decision" | "note";
  /** Set for a person, decision or note. */
  label?: string;
  /** Set for an item. */
  id?: string;
  key?: string;
  title?: string;
}

export type RoadmapFlag =
  | { kind: "blocked"; items: (RoadmapRef & { waits_on: RoadmapWait[] })[] }
  | { kind: "follow_up_of"; parent: RoadmapRef }
  | { kind: "waiting_on"; prds: (RoadmapRef & { items: string[] })[] };

export interface RoadmapPullRequest {
  task: string;
  title: string;
  /** The item kind: feature, fix or chore. */
  type: string;
  /** released, unreleased ("merged, not released"), unknown (no merge commit on record),
   * or merged when the project has recorded no release. */
  state: "released" | "unreleased" | "unknown" | "merged";
  release: string | null;
  /** Absent on a public reply unless the repository is known to be public. */
  number?: string;
  url?: string;
}

export interface RoadmapDelivery {
  tasks: number;
  done: number;
  /** null when the project has recorded no release: say nothing about releases. */
  released: number | null;
  latest_release: string | null;
  has_releases: boolean;
  pull_requests: RoadmapPullRequest[];
}

export interface RoadmapCard {
  id: string;
  title: string;
  status: string;
  lane: RoadmapLaneKey;
  /** The lane rule that placed this card, e.g. "item started". */
  rule: string;
  /** The one-line state reason, e.g. "approved, 6 tasks, none started". */
  reason: string;
  done: number;
  total: number;
  active: number;
  drain_live: boolean;
  /** "all tasks done, ready to close" when every item of an unclosed PRD is done. */
  note: string | null;
  flags: RoadmapFlag[];
  delivery?: RoadmapDelivery;
}

export interface RoadmapLane {
  key: RoadmapLaneKey;
  name: string;
  prds: RoadmapCard[];
}

export interface RoadmapLanes {
  lanes: RoadmapLane[];
}

export type LinkType = "dependency" | "code" | "semantic" | "tag";

export interface GraphLink {
  id: number;
  /** An endpoint key, or `(an item in a project you cannot see)` when the far end of a
   *  cross-project link is outside what the viewer can read (GRPH-1063). */
  a: string;
  b: string;
  type: LinkType;
  confidence: number;
  reason: string;
  /** `b`'s status when it is an item the viewer can read, else null. */
  b_status?: Status | null;
}

// ── Code structure graph ──────────────────────────────────────────────────
export type CodeKind = "module" | "file" | "symbol";
export type CodeEdgeType = "imports" | "calls" | "owns" | "tested_by" | "references";

export interface CodeNode {
  id: string;
  path: string;
  kind: string;
  name: string;
  lang: string;
  summary: string;
  fresh: boolean;
}

export interface CodeEdge {
  src: string;
  dst: string;
  type: CodeEdgeType;
}

export interface CodeHit {
  node: CodeNode;
  score: number;
}

export interface CodeAnswer {
  reply: string;
  nodes: CodeHit[];
}

/** A dependency that leaves this repo (PRD-21 D4). */
export interface ProjectStub {
  edge_id: string;
  project_id: string;
  tag: string;
  name: string;
  accent: string;
  kind: string;
  resolved_name: string;
  fresh: boolean;
  evidence: { file: string; fact: string }[];
  /** Paths in THIS project's graph that declare it — where the arrow attaches. */
  anchor_paths: string[];
  /** The declaring file is named by the manifest but not described here. */
  unanchored: boolean;
}

export interface CodeMap {
  nodes: CodeNode[];
  edges: CodeEdge[];
  node_count: number;
  edge_count: number;
  /** Empty outside an org — no siblings to depend on, which differs from having none. */
  outbound: ProjectStub[];
  /**
   * The server already sends this. Absent is not the same as false: a missing flag
   * with `node_count` above `nodes.length` is a page the client was not told about.
   */
  truncated?: boolean;
  returned_nodes?: number;
}

export interface CodeLinkedItem {
  id: string;
  title: string;
  status: string;
  relation: string;
}

export interface CodeLinkedRequest {
  id: string;
  title: string;
  type: string;
  status: string;
  relation: string;
}

export interface CodeNeighbors {
  path: string;
  node: CodeNode | null;
  outgoing: { dst: string; type: CodeEdgeType }[];
  incoming: { src: string; type: CodeEdgeType }[];
  items_touching: { id: string; title: string; status: string }[];
  linked_items: CodeLinkedItem[];
  linked_requests: CodeLinkedRequest[];
}

/**
 * One hub row. Both directions are returned, and both are shown — PRD-20 AC-18 turns on the
 * distinction between them, and a single "degree" number hides it. `backend/app/mcp_server.py`
 * is inbound 5 / outbound 18 on the live graph: it imports the most and is not a hub.
 */
export interface CodeHub {
  path: string;
  inbound: number;
  outbound: number;
  kind: string;
  described: boolean;
}

export interface CodeComponent {
  anchor: string;
  size: number;
  members: string[];
}

/** One step of a shortest path. `forward` is whether the edge points the way you walked it. */
export interface CodePathHop {
  src: string;
  dst: string;
  type: CodeEdgeType;
  forward: boolean;
}

export interface CodePath {
  a: string;
  b: string;
  found: boolean;
  /** Endpoints the graph has never heard of, so "not found" and "not described" stay apart. */
  missing: string[];
  hops: CodePathHop[];
}

export interface CodeAnalysis {
  hubs: CodeHub[];
  components: CodeComponent[];
  path: CodePath | null;
}

export type CodeRelation = "affects" | "implements" | "fixes" | "tests" | "references";

export interface CodeRef {
  id: number;
  ref_type: string;
  ref_id: string;
  path: string;
  relation: string;
}

export interface CodeForRefRow {
  path: string;
  relation: string;
  node: CodeNode | null;
}

export interface McpParamDetail {
  name: string;
  type: string;
  description: string;
  required: boolean;
  enum?: string[];
}

export interface McpToolInfo {
  name: string;
  description: string;
  params: string[];
  param_details: McpParamDetail[];
  calls: number;
  status: string;
}

export interface Event {
  id: number;
  ts: string | null;
  actor_type: "user" | "apikey" | "system";
  actor_id: string;
  actor_label: string;
  /** The human on whose behalf the action ran (AL-197). */
  principal?: string;
  /** The agent that performed it (API key name or "assistant:<provider>"), if any. */
  agent?: string;
  surface: "mcp" | "rest" | "public";
  action: string;
  target_type: string;
  target_id: string;
  project_id: string | null;
  meta: Record<string, unknown> | null;
}

export interface EventPage {
  results: Event[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
  /**
   * Every event in the readable projects, ignoring every filter including the range —
   * what separates "this project has never recorded anything" from "nothing matches this
   * selection", which would otherwise be the same empty list.
   */
  ledger_total: number;
  /** The six Activity lenses with counts for the current selection (PRD-47 S10). */
  lenses: ActivityLens[];
  histogram: ActivityHistogram;
  facets: ActivityFacets;
  filters: ActivityFiltersEcho;
}

// ── Activity aggregates (PRD-47 S10 / GRPH-961) ──────────────────────────────
//
// Everything here is computed from columns that exist on the event record. The design
// also asks for a field-level diff and a trace id; neither is stored, so there is no
// type for them and the panel says so instead of rendering a plausible blank.

export type ActivityLensId =
  | "everything"
  | "agent_writes"
  | "human_decisions"
  | "keys_access"
  | "memory"
  | "rejected";

export type ActivityRange = "1h" | "24h" | "7d" | "30d";

export interface ActivityLens {
  id: ActivityLensId;
  label: string;
  hint: string;
  count: number;
  /** Only the `rejected` lens carries this: the refusal actions it actually reads. */
  covers?: string[];
}

export interface HistogramBucket {
  index: number;
  start: string;
  end: string;
  agent: number;
  human: number;
  rejected: number;
  /** Auto-triage and webhooks record `actor_type="system"` — not a person's decision. */
  system: number;
}

export interface ActivityHistogram {
  range: ActivityRange | null;
  bucket_seconds: number | null;
  origin: string | null;
  buckets: HistogramBucket[];
  /**
   * `not_requested` (no range, so no bars) and `partial` (more events in the window than
   * one read would scan) are both different answers from 48 zero bars.
   */
  coverage: "full" | "partial" | "not_requested";
  scanned: number;
  partial: boolean;
}

export interface ActivityFacetValue {
  value: string;
  label: string;
  count: number;
  /** Person facets only: `user` | `apikey` | `system`. */
  kind?: string;
}

export interface ActivityFacet {
  values: ActivityFacetValue[];
  /** More distinct values exist than are listed — the list is a top-N, not the set. */
  truncated: boolean;
}

export interface ActivityFacets {
  person: ActivityFacet;
  surface: ActivityFacet;
  object: ActivityFacet;
}

export interface ActivityFiltersEcho {
  lens: ActivityLensId;
  actor: string | null;
  surface: string | null;
  target_type: string | null;
  target_id: string | null;
  bucket: number | null;
  range: ActivityRange | null;
  action: string | null;
}

/** What the Activity view asks for. `null`/`undefined` omits a param; `""` sends it
 *  empty, which for `targetType` selects the untyped rows rather than no filter. */
export interface EventsQuery {
  projectId?: string;
  limit?: number;
  offset?: number;
  action?: string;
  lens?: ActivityLensId;
  actor?: string | null;
  surface?: string | null;
  targetType?: string | null;
  targetId?: string | null;
  bucket?: number | null;
  range?: ActivityRange | null;
}

export interface DashboardData {
  items_total: number;
  items_by_status: Record<Status, number>;
  effort_total: number;
  done_count: number;
  in_progress_count: number;
  blocked_count: number;
  requests_total: number;
  requests_by_type: Record<string, number>;
  requests_by_status: Record<string, number>;
  shard_count: number;
  prd_count: number;
  mcp_calls: number;
  /** `updated_at` (GRPH-2145) is when the item last moved; older servers omit it. */
  recent_items: { id: string; title: string; status: Status; date: string; updated_at?: string | null; actor?: string | null }[];
}

export interface DuplicateHit {
  kind: "item" | "request";
  id: string;
  title: string;
  score: number;
  type?: string | null;
  status?: string | null;
}

export interface PublicSubmitResponse {
  request: RequestItem;
  duplicates: DuplicateHit[];
}

// ---- Delivery acceptance (PRD-12) ------------------------------------------------------
// Shapes are mirrored from the service, not re-derived: `close_report` is the one surface
// that reads the ORIGINAL baseline rather than the governing one, which is what lets a
// reviewer see intent that a rebaseline removed.
export interface CloseReportSection {
  section: string;
  current_title: string;
  introduced_at: string;
  dropped_at: string | null;
  framing: boolean;
  fate: "delivered" | "undelivered" | "dropped" | "framing";
  delivered_items: string[];
  planned_items: string[];
  history: { version: string; change: string; from?: string; to?: string }[];
  disposition: { section: string; disposition: string; target: string | null; reason: string } | null;
}

export interface CloseReport {
  governed: boolean;
  original_version: string | null;
  governing_version?: string;
  chain?: { version: string; reason_type: string; reason: string }[];
  sections: CloseReportSection[];
  dropped: string[];
  never_delivered?: string[];
  expanded_scope: string[];
  added_after_approval: { id: string; status: string; section: string; inferred: boolean }[];
  drift?: { accumulated: number; current: number; total: number };
  closed: {
    closed_at: string; closed_by: string; mode: string; baseline_version: string;
    verdict: string; disclosure: string | null;
    dispositions: { section: string; disposition: string; target: string | null; reason: string }[];
  } | null;
}

export interface EvidenceRollup {
  governed: boolean;
  baseline_version: string | null;
  sections: {
    section: string;
    delivered_items: string[];
    receipts: Record<string, number>;
    falsifiable: number;
    unfalsifiable: number;
    corroboration: "corroborated" | "partial" | "unknown";
  }[];
  unsupported: string[];
  uncorroborated: string[];
}

export interface AuditCoverage {
  governed: boolean;
  covered: string[];
  uncovered: string[];
  complete?: boolean;
}


/** PRD-17 D5. `state` is DERIVED server-side — an agent that died never reported it. */
/** What an agent was last told no for (GRPH-774). Null once it makes a successful call. */
export interface AgentRefusal {
  tool: string;
  reason: string;
  count: number;
  at: string;
}

export interface FleetAgent {
  id: string;
  key: string;
  label: string;
  active_role: string;
  state: string;
  capabilities: Record<string, unknown>;
  /** Display prefix of the credential this agent authenticated with (`gb_sk_ab12`) — never
   *  the plaintext, which is not stored. Null when the key row is gone. */
  credential: string | null;
  /** `single` when the credential was minted all-in-one and a role hint cannot narrow it. */
  credential_posture: string | null;
  /** The ceiling on THIS agent's credential (GRPH-780). A selector offering a role the key
   *  refuses is a control that always fails — the interface form of absence reading clean.
   *  Empty means there is no key to ask, not "no roles permitted". */
  credential_roles?: string[];
  /** The seat this agent redeemed at registration. Null means un-enrolled — the single-agent
   *  posture, which is safe but is NOT a fleet, and a forgotten code looks identical to a
   *  deliberate one unless the roster says so. */
  enrolment_id: string | null;
  /** Holds a seat — part of a fleet. False is the single-agent posture: legitimate, but
   *  grouped apart because it answers a different question. */
  enrolled: boolean;
  /** Hidden from the roster by a human. The row always survives — durable work references
   *  this id as a plain string. */
  dismissed: boolean;
  worktree: string;
  branch: string;
  branch_orphaned: boolean;
  last_seen_at: string | null;
  /** What this agent was last told no for, and why (GRPH-774). Null once it makes a
   *  successful call — consecutive is the property that matters, so a refusal it has already
   *  recovered from is history rather than a state. */
  last_refusal?: AgentRefusal | null;
  /** `phase` is DERIVED server-side from signals every vendor already writes — no adapter
   *  reports it (GRPH-522). `stale` and `unknown` are admissions, not activities: render
   *  them as such, never as an idle or healthy row. */
  holdings: { id: string; title: string; status: string;
              phase: string; phase_basis: string; bounced: boolean }[];
}

/** One live reservation, resolved to the agent and the human behind it (PRD-20 D4). */
export interface HeldArea {
  area: string;
  item_id: string | null;
  expires_at: string | null;
  agent_id: string | null;
  agent_label: string;
  active_role: string | null;
  state: string;
  user_id: string | null;
  user_initials: string;
  /** A hex colour — `User.avatar`, the same one the person's avatar wears everywhere else. */
  user_color: string | null;
  /** Present on `held`: which nodes the area resolved to. Plural — one area covers many. */
  node_paths?: string[];
  /** True when the area came from `predict_areas` rather than declared touchpoints. */
  predicted?: boolean;
  /** Present on `off_map`: why it could not be placed. */
  reason?: "undescribed" | "stale";
}

export interface FleetPresence {
  served_at: string;
  heartbeat_interval_seconds: number;
  held: HeldArea[];
  /** Held work the graph cannot place. Reported, never dropped — see PRD-20 G8. */
  off_map: HeldArea[];
  truncated: boolean;
  total: number;
}

/** One host's latest declaration on a drain it serves (GRPH-2411, P122 "Outposts"). */
export interface FleetDrainHost {
  host: string;
  agent_id: string;
  /** The id the host saved. Null is "this declaration carried none", not a failed lookup. */
  host_id?: string | null;
  /** More seats the host offered on its last cycle; `null` is "not measurable", never 0. */
  capacity: number | null;
  adapters: string[];
  /**
   * What the host declared (`gh`, `push`, adapter names). `[]` with
   * `capabilities_known: false` is a NULL column, not a declaration of none.
   */
  capabilities?: string[];
  /** False when the declaration omitted capabilities. Absent on an older server. */
  capabilities_known?: boolean;
  /**
   * Names the record needs that this declaration lacks. Null is "not measured".
   * Absent on an older server — not "missing nothing".
   */
  missing?: string[] | null;
  /** Seats (live children) the host runs for this drain now. */
  seats: number;
  leased_items: number;
  /** Live item keys this host holds. `leased_items` stays the count. */
  leases?: string[];
  /** True only while this host holds the record's live merger lease. */
  holds_merger?: boolean;
  /** Scope keys this host named. Empty seats the whole record — read `serves`, not this. */
  scopes?: string[];
  /**
   * `"all"` when the host named no scopes (it seats the whole record). A list is
   * the scopes it joined for. Absent on an older server — not "serves nothing".
   */
  serves?: "all" | string[];
  seen_at: string | null;
  /** False once the host has stopped declaring for longer than the drain's lease window. */
  live: boolean;
}

/**
 * A run seen inside the lease window that is draining a scope of the record
 * and has no host row on it (GRPH-2600). `version` is `unknown` when the run
 * declared none — the row is still here.
 */
export interface FleetDrainUnjoined {
  host: string;
  agent_id: string;
  version: string;
  scope: string;
  seen_at?: string | null;
}

/** Time items waited on a reservation (GRPH-2612). `measured: false` is "not looked". */
export interface FleetReservationWaits {
  measured: boolean;
  total_seconds: number | null;
  items: { item: string; seconds: number; holder: string; reserved: string; seated: boolean }[];
  paths: { path: string; waits: number; seconds: number }[];
}

/**
 * The last GitHub rate-limit event per identity across the record's hosts (GRPH-2633).
 * `measured: false` is "no host has reported a budget", not "no limit was hit".
 */
export interface FleetGithubRateLimits {
  measured: boolean;
  identities: {
    identity: string;
    kind: string;
    limit: string;
    /** ISO instant, or null when the reset could not be read — the hold stands. */
    reset_at: string | null;
    remaining: number | null;
    seen_at: string | null;
    /** True while the hold stands; false once the reset passed. */
    active: boolean;
    /** Every host that reported this identity. */
    hosts: string[];
  }[];
}

/** A drain record as `GET /fleet` carries it — only the fields the Fleet page reads. */
export interface FleetDrain {
  id: string;
  name: string;
  lease_seconds?: number;
  /** Capability names every seat of the record may use, e.g. `psql`. */
  allows?: string[];
  merge?: boolean;
  hosts?: FleetDrainHost[];
  /**
   * False: the live hosts were read and none declares `gh`. Absent on a server
   * that predates the field — that is not "no capable merger".
   */
  capable_merger?: boolean;
  /**
   * Runs draining a scope of this record without a host row. `[]` is looked and
   * none. Absent on an older server — not "no unjoined run".
   */
  unjoined?: FleetDrainUnjoined[];
  /** Absent on a server that predates the measurement — not "nothing waited". */
  reservation_waits?: FleetReservationWaits | null;
  /** Absent on a server that predates the budget — not "no limit was hit" (GRPH-2633). */
  github_rate_limits?: FleetGithubRateLimits | null;
}

export interface FleetReviewSiblings {
  /** One row per pair: `key` is being built on `files`, which `review_key`, in review, also names. */
  building: { id: string; key: string; title: string; builder: string | null;
              review_id: string; review_key: string; files: string[] }[];
  /** Items in review whose conflicted rebase no sign-off has answered. `recheck_only` false:
   *  the head before the rebase was never signed off, so the whole item is reviewed. */
  rechecks: { id: string; key: string; title: string; commit: string;
              recheck_only: boolean; hunks: string[] }[];
  /** Items building or in review that name no file, so their overlap is not known. */
  undeclared: string[];
}

export interface FleetOverview {
  agents: FleetAgent[];
  /** Offline agents holding nothing, folded into an exact count (GRPH-1229). */
  collapsed?: { count: number; by_state: Record<string, number>; by_role: Record<string, number>;
                /** Why each was folded (GRPH-1237): quiet past the window, or only an orphaned branch. */
                by_kind?: { quiet: number; orphaned: number };
                recent_seconds: number };
  online: number;
  total: number;
  /** Live agents per role, plus `all-in-one` — the unspecialised single-dev posture. */
  by_role: Record<string, number>;
  /** `single-agent` when nobody has specialised; `fleet` once any role is held. */
  posture: string;
  roles: string[];
  presence_ttl_seconds: number;
  heartbeat_interval_seconds: number;
  /** The project's drain records (GRPH-2394); each names the hosts serving it (GRPH-2411).
   *  Absent from a server that predates drains — not "no drains". */
  drains?: FleetDrain[];
  /** Live drains that cannot mint a review key (GRPH-3503). `[]` looked and found none.
   *  Absent on an older server — not "every drain is current". */
  stale_review_key_drains?: { agent_id: string; name: string; version: string }[];
  review_queue: {
    id: string; key: string; title: string; branch: string;
    built_by: string | null; built_by_label: string | null; reviewed_by: string | null;
    /** How long the live claim has run, and what its holder is doing (GRPH-771). Null when
     *  nothing holds it — "held for 0s" next to an item nobody has opened is a worse lie
     *  than saying nothing. */
    held_for_seconds: number | null; holder_state: string | null;
    /** How many times the review has been TAKEN without a verdict. A loop that re-takes an
     *  item every time its hold lapses looks, on any single read, exactly like a reviewer who
     *  started a moment ago; this is what separates them. */
    review_takes: number;
    /** Who held a claim that has LAPSED, or null while the hold is live or nobody took it
     *  (GRPH-991). A claim now expires when its holder stops heartbeating, which makes
     *  `reviewed_by` null for both "free, nobody has opened it" and "free, its reviewer died"
     *  — and those are not the same claim. Mutually exclusive with `reviewed_by`. */
    lapsed_holder: string | null;
    /** Capabilities an acceptance clause declared (`gh`, `human-only`). Empty when none did
     *  (GRPH-1055). Always present from the server; absent on an older payload. */
    clause_needs?: string[];
    /** No live reviewer declared every capability in `clause_needs`. The item is waiting
     *  on a person (or on an agent who declares the tool), not on the next child. */
    needs_human?: boolean;
  }[];
  /** Builds beside a review, and reviews waiting on a conflicted rebase (GRPH-2844). Absent
   *  from a server that predates it — not "none". */
  review_siblings?: FleetReviewSiblings;
  clusters: {
    items: string[]; areas: string[]; predicted: boolean;
    held_by: string | null; blocked_on: string | null;
  }[];
  /** Seats for this project. No part of the code ever comes back — a seat is named by role
   *  and wave, and lives thirty minutes. */
  seats: FleetSeat[];
  /** Consumed and revoked seats, counted rather than sent (GRPH-1237). */
  seats_collapsed?: { count: number; by_state: Record<string, number> };
  /** Credentials that reach this project. Display prefix only, never key material. */
  credentials: FleetCredential[];
  /** Waves that still own an un-revoked seat or key — newest first. History is not offered:
   *  ending a wave that owns nothing is noise on a destructive control. */
  waves: string[];
  /** The caller's harness profile that RESOLVES here (PRD-37 D14): the project override when
   *  one exists, else the default, else null. Null is "no taste recorded", never "prefers
   *  nothing" — the supervisor resolves on the matrix and policy alone and says so. */
  profile: FleetProfile | null;
  /** The project's hard constraints (PRD-37 D4). Null is no constraint. */
  policy: FleetPolicy | null;
  /** What finished delegations measured, per declared vendor × model × lane × requested tier
   *  (PRD-37 D7). Counts, never pooled; the supervisor decides whether `n` is enough. */
  measured: FleetMeasured[];
  /** Committed preference-matrix catalog (GRPH-866) plus this deployment's tier map
   *  (GRPH-1003). `rows` are facts a commit changes; `cells` carry the per-deployment
   *  override beside them. Always present. */
  matrix?: FleetTierMap;
  /** Recent matrix-launch histogram for mix sliders. n=0 is unmeasured, not 0%. */
  mix?: { n: number; by_harness: Record<string, number>; unreported: number };
}

export interface FleetMatrixRow {
  harness: string;
  model: string;
  vendor: string;
  lane: string;
  tier: "cheap" | "frontier" | string;
  status: "verified" | "unverified" | "failed" | "unregistered" | string;
  cost_class: "local" | "cheap" | "frontier" | string;
  local: boolean;
}

/**
 * One harness × tier square of the editable tier map (GRPH-1003 / PRD-47 G3).
 *
 * Three models are carried, not one, and collapsing them is the defect this shape exists to
 * prevent: `packaged_model` is what the committed `matrix.toml` says, `override` is what this
 * deployment chose (null = it chose nothing), and `effective_model` is what `gbfleet` will
 * actually run. A cleared override falls back to `packaged_model` — never to blank, because an
 * absent override reading as an absent model is the "absence reads as clean" class.
 */
export interface FleetTierCell {
  harness: string;
  /** The real tier name from the server. Not a `cheap | frontier` union: a third tier has to
   *  appear here without a frontend change. */
  tier: string;
  /** What the committed matrix says. `""` is legal — a harness with no packaged model. */
  packaged_model: string;
  /** The saved per-deployment override, or null when there is none. */
  override: string | null;
  /** `override ?? packaged_model` — what will run. */
  effective_model: string;
  /** `override !== null`. */
  overridden: boolean;
  /** Every model the catalog names for this harness: the picklist. */
  models: string[];
  /** Best-measured model per performance grading, or null when NOT MEASURED. A null here must
   *  never be filled in by a guess (PRD-47 G3). */
  graded_model: string | null;
  /** GRPH-2280: `unavailable` only when the harness's latest KNOWN listing omits
   *  `effective_model`. `offered`/`asked_at` are null while the listing is unknown or empty. */
  availability?: {
    status: "ok" | "unavailable";
    offered: string[] | null;
    asked_at: string | null;
    machine?: string;
  };
  /** Finished attempts for `effective_model` over the last 30 days, or null when none finished
   *  (never zeros). `below_floor` means too few runs to call it graded. */
  measured: {
    runs: number; signed_off: number; pass_rate: number; below_floor: boolean;
    /** Null when below the floor: not enough data is never an F. */
    grade: "A" | "B" | "C" | "D" | "F" | null;
  } | null;
}

/** The catalog facts and this deployment's overrides, served together. */
export interface FleetTierMap {
  rows: FleetMatrixRow[];
  /** One per harness × tier. Empty means the catalog has not been served — which is not the
   *  same as a failed read, and not the same as "no overrides". */
  cells: FleetTierCell[];
  /** True when any cell carries a SAVED override. */
  overridden: boolean;
}

export interface FleetMeasured {
  vendor: string;
  model: string;
  capability?: string;
  layer?: "project" | "org" | "platform" | "prior";
  lane?: string;
  tier?: string;
  quality: { value: number; n: number };
  latency: { value: number; n: number; median_seconds: number } | null;
  bands?: Record<string, { value: number; n: number }>;
  cost?: { comparable: boolean; reported: number; finished: number; tokens_to_signoff?: number };
}

/** A user's harness taste (PRD-37 D3). `defaults` is an ordered ALLOWLIST — empty means
 *  every matrix row is considered; `weights` are 0–1 per axis and normalised by the reader;
 *  a weight of 0 is indifference, never exclusion — that is `excludes`. */
export interface FleetProfile {
  user: string;
  project_id: string | null;
  scope: "default" | "project";
  defaults: string[];
  weights: Partial<Record<FleetAxis, number>>;
  excludes: string[];
  /** PRD-41 D20: soft per-sign-off token target. Null / absent means rank-scaling. */
  budget_tokens?: number | null;
  /** GRPH-865: harness → share of recent launches. Null is winner-take-all. */
  mix?: Record<string, number> | null;
  /** The rungs this profile keeps, in order. Null follows the project policy. */
  ladder?: string[] | null;
  updated_at: string | null;
}

export type FleetAxis = "cost" | "quality" | "latency" | "locality";
export const FLEET_AXES: FleetAxis[] = ["cost", "quality", "latency", "locality"];

/** Applied as a FILTER before any preference is scored: a rule a strong taste cannot outvote. */
export interface FleetPolicyCaps {
  per_attempt_tokens?: number | null;
  per_item_tokens?: number | null;
  per_period_tokens?: number | null;
  period?: "day" | "week" | "month" | null;
}

export type LadderRungId = "subscription" | "api_key" | "local";
export type TieBreakId = "soonest_reset" | "most_headroom" | "cheapest";

export interface RungPreference {
  order?: string[] | null;
  tie_break?: TieBreakId | null;
}

export interface FleetPolicy {
  local_only: boolean;
  reviewer_cross_vendor: boolean;
  allowed_harnesses: string[];
  /** PRD-41 D20: a FILTER. Absent / empty is no cap. */
  caps?: FleetPolicyCaps | null;
  /** Stored by `normalise_policy`; PUT replaces the whole policy, so it must be sent back. */
  cluster_ceiling?: Record<string, unknown> | null;
  ladder?: string[] | null;
  /** GRPH-P76: next available (S4) or stack-ranked subscriptions on the policy. */
  routing_mode?: "next_available" | "custom_hierarchy" | null;
  subscription_order?: string[] | null;
  /**
   * GRPH-1713: a preference WITHIN each ladder rung — an explicit order (api_key and local; the
   * subscription rung's is `subscription_order`; kept only under custom hierarchy) and the
   * rung's own tie-break. The ladder order itself is fixed.
   */
  rung_preference?: Partial<Record<LadderRungId, RungPreference>> | null;
  /** GRPH-1505: the router's LAST sort key. Absent = soonest reset (the default, not stored). */
  tie_break?: "soonest_reset" | "most_headroom" | "cheapest" | null;
  /** GRPH-1505: when the ladder's top rung has no headroom. Absent = fall through. */
  when_exhausted?: "fall_through" | "hold_until_reset" | null;
}

export interface FleetProfileRead {
  default: FleetProfile | null;
  override: FleetProfile | null;
  profile: FleetProfile | null;
}

export interface FleetCredential {
  id: string;
  name: string;
  /** Display fragment, e.g. `gb_sk_ab12`. */
  prefix: string;
  /** Set when this key was minted for a wave — a wave artifact rather than somebody's
   *  long-lived credential. End wave sweeps these and only these. */
  wave: string | null;
  revoked: boolean;
  posture: string | null;
  roles: string[];
  agents: number;
  expires_at: string | null;
}

export interface FleetSeat {
  id: string;
  role: string;
  wave: string | null;
  /** Derived on read, never swept: `unused` | `consumed` | `expired` | `revoked`. */
  state: string;
  consumed_by: string | null;
  reissued_from: string | null;
  expires_at: string | null;
}

/** PRD-21 D2 — the org's first cross-project aggregate. */
export interface OrgOverviewProject {
  id: string;
  tag: string;
  name: string;
  accent: string;
  items: Record<string, number>;
  open_items: number;
  claims: { item_id: string; title: string; agent: string | null; claimed_at: string | null }[];
  nodes: number;
  last_push_at: string | null;
  /** `never` is a link nobody finished, not a box that stopped. Different words on purpose. */
  sync: "live" | "never";
}

export interface OrgOverview {
  org_id: string;
  plan: string | null;
  projects: OrgOverviewProject[];
  totals: {
    projects: number;
    open_items: number;
    claims: number;
    nodes: number;
    never_synced: number;
  };
  usage: Record<string, number>;
  limits: Record<string, number>;
}

/** The integers the app shell renders as badges. See `api.counts` (GRPH-431).
 *  `triage_new` is the Triage queue (requests still new). `lessons_published` is
 *  the Lessons catalog total. Both come from this payload (GRPH-1064) — the tiles
 *  must not fetch the lists and call `.length`.
 */
/** Measures `/counts` computes only when named in `?include=` (GRPH-2143). */
export type CountsInclude = "triage_waiting";

export type ShellCounts = {
  items: number;
  items_in_progress: number;
  requests: number;
  review: number;
  triage_new: number;
  lessons_published: number;
  /** The sidebar badges (GRPH-1132): each restates the population of the page it sits on. */
  items_open: number;
  requests_untriaged: number;
  code_nodes: number;
  mcp_tools: number;
  fleet_agents: number;
  outposts: number;
  live_agents: number;
  /** The canonical measures (GRPH-2143), each defined once server-side. Optional so a server
   *  that predates them reads as "not reported", never as zero. */
  agents_online?: number;
  /** The Triage page's "waiting" number; null when a triage source failed (unread, not 0).
   *  Present only when the read asked for it (`include: ["triage_waiting"]`). */
  triage_waiting?: number | null;
  blocked?: number;
  in_progress?: number;
  memory_to_review?: number;
  shards?: number;
};

/** A deployment credential (PRD-25). `used_by` and `falling_back` are DERIVED server-side. */
/** GET /platform/credentials/scope-default (GRPH-2119): the caller's own scope default chat
 *  credential, for a model picker that runs before a project exists. Never carries the key. */
export type ScopeDefaultCredential = {
  id: string;
  kind: string;
  label: string;
  model: string;
  state: Credential["state"];
};

export type Credential = {
  id: string;
  kind: string;
  label: string;
  base_url: string;
  model: string;
  key_set: boolean;
  state: "valid" | "pending_validation" | "unreachable";
  last_error: string;
  /** What model type(s) this credential serves: "chat", "embed", "decide", or combo. */
  serves: string;
  /** Projects pointing at this credential. */
  used_by: string[];
  /**
   * Projects pointing here that are NOT getting it — the row is unreachable or out of scope,
   * so resolution falls back to the deployment default (PRD-25 §4). Distinct from `used_by`
   * on purpose: a project can point at a credential and not be served by it.
   */
  falling_back: string[];
  is_default: boolean;
  is_fallback: boolean;
  is_embed: boolean;
  /** Whether this credential is the scope's or project's decider (PRD-45 S2). */
  is_decider: boolean;
};

export type CredentialIn = {
  kind: string;
  label?: string;
  base_url?: string;
  api_key?: string;
  model?: string;
};

export type ScopeDefaults = {
  default_credential_id?: string | null;
  fallback_credential_id?: string | null;
  embed_credential_id?: string | null;
  decider_credential_id?: string | null;
};

/** Per-table, not one counter — see `ReindexProgress` for why (PRD-25 S4b). */
export type ReindexStatus = {
  running: boolean;
  tables: { table: string; total: number; done: number; finished: boolean }[];
};

/** GET /api/live (PRD-33 D5). `unreserved` is not idle; `unrecorded` is not "no PR". */
export type LiveFileKind = "leased" | "predicted" | "off_map" | "declared" | "reported";
export type LiveFileState = "leased" | "predicted" | "off_map" | "unreserved" | "idle" | "offline";

/** PRD-34: the feed. `never` is a word, not a null; `unreported` is not an empty string. */
export type LiveCallState = "never" | "quiet" | "active";
export type LiveStatusState = "unreported" | "reported" | "stale";
export type LiveFeedSource = "observed" | "reported";

export interface LiveLastCall {
  tool: string;
  target: string;
  at: string | null;
  ok: boolean;
}

export interface LiveStatus {
  text: string;
  files: string[];
  at: string | null;
  stale: boolean;
}

export interface LiveFeedRow {
  id: number;
  at: string | null;
  source: LiveFeedSource;
  tool: string;
  target: string;
  ok: boolean;
  /** Mutates state, by the server's own read-only set. The client holds no copy of that enum. */
  write: boolean;
  error_code?: string;
  duration_ms?: number;
  status?: string;
  files?: string[];
  /** Present on the project-wide stream, which spans agents. */
  agent_id?: string;
  agent_label?: string;
}

/** GET /api/live/{agent_id}/feed. `state: "never"` with no rows is the empty. */
export interface LiveFeed {
  served_at: string;
  retention_days: number;
  state: "never" | "ok";
  rows: LiveFeedRow[];
}

export interface LiveBoard {
  served_at: string;
  heartbeat_interval_seconds: number;
  presence_ttl_seconds: number;
  truncated: boolean;
  total_agents: number;
  /** Agents not dismissed and inside the presence TTL — the one "live" count (same rows as ShellCounts.live_agents). */
  online_agents: number;
  unattributed_count: number;
  by_role: Record<string, number>;
  /** Online agents only, by role; sums to `online_agents`. Absent on an older server. */
  online_by_role?: Record<string, number>;
  /** True only when the agent cap left an online agent out of the payload. */
  online_truncated?: boolean;
  roles: string[];
  window_seconds: number;
  retention_days: number;
  users: LiveUser[];
  user_counts: { user_id: string | null; label: string; online: number; total: number }[];
  /** GRPH-P144: every stage in order with the agents working at it now. Release is always 0.
   *  Absent on a server that predates it. */
  stages?: LiveStageCount[];
  /** GRPH-2935: each drain's latest held set, newest post first. Absent on an older server. */
  held?: LiveHeldSet[];
  /** GRPH-3121: items that reached `done` since the current day began. Absent on an older server. */
  done_today?: LiveDoneToday;
}

/** `since` is the day boundary the server used, in the timezone it names. */
export interface LiveDoneToday {
  count: number;
  since: string;
  timezone: string;
}

/** One held-back ticket: why the drain did not hand it out (GRPH-2935). */
export interface LiveHeldItem {
  item: string;
  kind: string;
  detail: string;
}

/** A drain's last held set. `reported: false` (items null) is a notice that carried no held
 *  field — "not reported", never "held nothing". */
export interface LiveHeldSet {
  drain: string | null;
  prd_id: string | null;
  reported: boolean;
  items: LiveHeldItem[] | null;
  posted_at: string | null;
}

/** The seven stages, in order, as `backend/app/services/live_stage.py:STAGES` names them.
 *  The server derives a ticket's stage; the frontend only reads it. */
export const LIVE_STAGES = ["spec", "plan", "build", "review", "merge", "release", "learn"] as const;
export type LiveStage = (typeof LIVE_STAGES)[number];

export interface LiveStageCount {
  stage: LiveStage;
  agents: number;
}

/** GET /live/stages — the Dashboard's Stage Strip for one project. Like every Live read it is
 *  the state as of `served_at`, the time the read was taken; it may trail the rooms by a poll. */
export interface LiveStages {
  served_at: string;
  project_id: string;
  /** Who is on now (GRPH-2936). Not the sum of `stages`: one agent can work at two stages,
   *  or at none. Absent from a server that predates it — unknown, never 0. */
  online_agents?: number;
  stages: LiveStageCount[];
}

/** How a room's project relates to the filter's project: itself, it links out, it is linked in, or both. */
export type LiveRoomDirection = "self" | "out" | "in" | "both";

/** One room on GET /live/rooms: a project in the filter set and its full Live board. */
export interface LiveRoom {
  project_id: string;
  name: string;
  direction: LiveRoomDirection;
  board: LiveBoard;
  /** Tickets no agent holds (GRPH-3404). Absent from a server that predates it: the room
   *  then draws only held tickets. */
  unheld?: LiveUnheld;
  /** One entry per PRD with an open ticket in the room (GRPH-3514). Absent from an older server. */
  prds?: LiveRoomPrd[];
  /** The maintenance line's counts; null when the room has no open fix on it. */
  maintenance?: LiveRoomProgress | null;
}

/** `done`/`total` are the Roadmap card's: every ticket, on the board or not. */
export interface LiveRoomProgress {
  done: number;
  total: number;
  last_activity_at: string | null;
}

export interface LiveRoomPrd extends LiveRoomProgress {
  key: string;
  title: string;
}

/** One ticket nobody holds right now: waiting for a builder, a reviewer or a person. */
export interface LiveUnheldTicket {
  id: string;
  title: string;
  status: string;
  stage: LiveStage | null;
  blocked: boolean;
  question_state: "checking" | "response_needed" | null;
  sort_order: number | null;
  number: number | null;
  kind: string | null;
  prd: string | null;
  line: string | null;
}

/** The unheld tickets of a room, capped per stage, with each stage's true total. `backlog`
 *  tickets are counted in `total` and `backlog`, and never listed. */
export interface LiveUnheld {
  cap: number;
  tickets: LiveUnheldTicket[];
  totals: Partial<Record<LiveStage, { total: number; backlog: number }>>;
}

/** GET /live/rooms (GRPH-P144): one project and every project linked to it, one link deep.
 *  A linked project the caller cannot read, or one reached only through a link of a link, has
 *  no room at all. The home project's room is always first. */
export interface LiveRooms {
  served_at: string;
  project_id: string;
  rooms: LiveRoom[];
}

export interface LiveUser {
  user_id: string | null;
  label: string;
  initials: string;
  color: string | null;
  online: number;
  total: number;
  /** PRD-34 D15: calls on this person's credentials that named no agent. Counted, never assigned. */
  unattributed_calls: number;
  unattributed_by_key: { key: string; calls: number }[];
  agents: LiveAgent[];
}

export type LiveDelegationState = "open" | "claimed" | "finished" | "expired" | "closed";

/** One delegation row on the Live board (PRD-35 D11). `declared_tier` is `"undeclared"`,
 *  a word, when the child linked without declaring one; `mismatch` is only ever true
 *  against a declared tier. */
export interface LiveDelegationRow {
  id: string;
  item: string;
  state: LiveDelegationState;
  lane: "frontend" | "backend" | "mixed";
  requested_tier: "cheap" | "frontier";
  declared_tier: string | null;
  declared_model: string | null;
  mismatch: boolean;
  delegated_by: string;
  agent_id: string | null;
  linked_by: "parent" | "seat" | null;
  outcome: "signed_off" | "bounced" | "blocked" | "released" | null;
  closed_reason: "withdrawn" | "superseded" | null;
  closed_by: string | null;
  note: string;
  created_at: string | null;
  claimed_at: string | null;
  age_seconds: number | null;
}

/** Per-delegator block: counts per state, the oldest open age, and a bounded row list
 *  (everything open plus the last ten closed). `null` on an agent with no delegations —
 *  never `[]`. PR 1 ships the field; PR 2 renders it. */
export interface LiveDelegations {
  open: number;
  claimed: number;
  finished: number;
  expired: number;
  closed: number;
  oldest_open_seconds: number | null;
  rows: LiveDelegationRow[];
}

export interface LiveAgent {
  id: string;
  key: string;
  label: string;
  role: string | null;
  /** From `Agent.capabilities`; the word `"undeclared"` when the agent declared none.
   *  Absent on a server that predates GRPH-P144. */
  vendor?: string;
  model?: string;
  state: string;
  /** Quarantine verdict, shown apart from presence: a quarantined agent is always `offline`. */
  quarantined?: boolean;
  last_seen_at: string | null;
  worktree: string | null;
  branch: string | null;
  branch_orphaned: boolean;
  parent_agent_id?: string | null;
  last_call: LiveLastCall | null;
  calls_in_window: number;
  silence_seconds: number | null;
  call_state: LiveCallState;
  status: LiveStatus | null;
  status_state: LiveStatusState;
  /** Absent on a server that predates PRD-35; the view must render the row unchanged. */
  delegations?: LiveDelegations | null;
  file_state: LiveFileState;
  files: { area: string; kind: LiveFileKind; reason: string | null; node_paths: string[] }[];
  holdings: {
    id: string;
    title: string;
    status: string;
    /** Which claim this row is: the build lease or a review claim (GRPH-1001). A ticket
     *  in review appears on its builder's row as `build` and its reviewer's as `review`.
     *  Absent on a server that predates it; read as `build`. */
    hold?: "build" | "review";
    phase: string;
    phase_basis: string;
    pr: { state: "recorded" | "unrecorded"; url?: string };
    /** GRPH-P144, server-derived. `null` is a done ticket past Merge with nothing later
     *  recorded — never Release. Absent on a server that predates it. */
    stage?: LiveStage | null;
    blocked?: boolean;
    bounces?: number;
    escalated?: boolean;
    /** GRPH-2937: tracker order (`sort_order`, then `number`) and grouping. Null when the
     *  ticket is not stored; absent on a server that predates it. */
    sort_order?: number | null;
    number?: number | null;
    kind?: string | null;
    prd?: string | null;
    line?: string | null;
    /** `waits.question_state` for the ticket: a person is needed, an agent is checking
     *  context, or null — a plain block (a dependency, a gate) that claims neither.
     *  `blocked` alone is true for any recorded blocker and cannot tell these apart. */
    question_state?: "checking" | "response_needed" | null;
    /** GRPH-3119: the agent the item records as its builder (`built_by`), with its
     *  declared vendor and model, whether or not it is on any board now. Null when the item
     *  records no builder; absent on a server that predates it. */
    builder?: { id: string; key: string; label: string; vendor: string; model: string } | null;
  }[];
}

// --- PRD-38: harness telemetry ------------------------------------------------------------

export interface HarnessCellKey {
  vendor: string;
  model: string;
  binary_version: string;
  capability: string;
  size_band: string;
}

export interface HarnessSampling {
  first_choice: number;
  fallback: number;
  explicit: number;
  unknown: number;
  probe?: number;
}

export interface HarnessPoint {
  week: string;
  finished: number;
  signed_off: number;
  protocol_passed?: number;
  rate: number | null;
  /** Below the sample floor: drawn grey and never joined to a solid neighbour. */
  below_floor: boolean;
  median_seconds: number | null;
}

/** Either a comparable proxy or a stated refusal — never a silent zero. */
export type HarnessCost =
  | { comparable: true; reported: number; finished: number; tokens_per_signed_off: number; tokens_in: number; tokens_out: number }
  | { comparable: false; reported: number; finished: number; reason: string };

export interface HarnessSampleSide {
  n: number;
  finished: number;
  signed_off: number;
  protocol_passed?: number;
  rate: number | null;
  below_floor: boolean;
}

export interface HarnessUtilization {
  tokens: HarnessCost;
  turns: {
    median: number | null;
    budget_median: number | null;
    reported: number;
    finished: number;
    reason: string | null;
  };
  budget_hits: {
    hits: number;
    reported: number;
    share: number | null;
    reason: string | null;
  };
}

/** A baseline suite result for a cell (GRPH-P98 §6). Never pooled with natural or probe. */
export interface HarnessBaseline {
  suite_id: string;
  suite_version: string;
  /** The binary the suite ran on; it always matches the cell's own key.binary_version. */
  binary_version?: string;
  n: number;
  green: number;
  rate: number | null;
  below_floor: boolean;
  /** Tasks left out of n as plumbing (never_registered, harness_error, no leaf verdict). */
  excluded?: number;
  excluded_reasons?: { task_id: string; reason: string }[];
}

/** A quick or partial baseline for a cell: labelled, never a candidate (GRPH-2250). */
export interface HarnessBaselineIncomplete {
  status: "partial" | "quick";
  /** `12 of 31 tasks` for a partial one, `quick` for a quick one. */
  label: string;
  tasks_done: number;
  tasks_planned: number | null;
  run_id: string | null;
  id: string;
}

export interface HarnessCell {
  key: HarnessCellKey;
  /**
   * The vendor group and model the grid shows this cell under (GRPH-2088): the vendor folded
   * onto its company spelling (`grok` is `xai`). `key` keeps the stored spelling. Absent on a
   * response that predates the field.
   */
  group?: { vendor: string; model: string };
  baseline?: HarnessBaseline | null;
  /** Set when `baseline` is null and only a quick or partial result exists. */
  baseline_incomplete?: HarnessBaselineIncomplete | null;
  /** `baseline` on a row only a bench baseline covers: its natural n is 0. */
  layer?: "baseline";
  kind?: "family" | "leaf" | "other";
  family?: string;
  /** `family rollup` for a family cell; the leaf id; or `other`. Criterion 3. */
  label?: string;
  finished: number;
  signed_off: number;
  protocol_passed?: number;
  bounced: number;
  rate: number | null;
  below_floor: boolean;
  sampling: HarnessSampling;
  /** Set when one sampling reason dominates: a badge, never a correction to the rate. */
  skew: { reason: keyof HarnessSampling; share: number } | null;
  median_seconds: number | null;
  cost: HarnessCost;
  versions_seen: string[];
  is_current_version: boolean;
  series: HarnessPoint[];
  /** Which of an org's projects this cell came from. Empty at project scope. */
  by_project?: { project_id: string; finished: number; signed_off: number; protocol_passed?: number }[];
  platform?: HarnessPlatformCell | null;
  leaves?: HarnessCell[];
  /** Natural and probe sides. Never summed into `rate` (PRD-41 D7). */
  samples?: { natural: HarnessSampleSide; probe: HarnessSampleSide };
  utilization?: HarnessUtilization;
  build_cost?: HarnessCost;
  review_cost?: HarnessCost;
}

export interface HarnessReviewCell {
  kind: "review";
  family: "F";
  label: string;
  key: HarnessCellKey;
  /**
   * The reviewer pair the row is labelled with (GRPH-2095): the vendor folded onto its company
   * spelling (`grok` is `xai`), an empty model a `model not reported` row. Absent on a response
   * that predates the field.
   */
  group?: { vendor: string; model: string };
  model_reported?: boolean;
  /** The raw reviewer_vendor : reviewer_model spellings this row folds. */
  members?: { vendor: string; model: string }[];
  checked: number;
  below_floor: boolean;
  f1: { rate: number | null; n: number; false_bounce: number; confirmed: number };
  f2: {
    rate: number | null;
    n: number;
    miss: number;
    miss_unconfirmed: number;
    confirmed: number;
    /** Sign-offs a later bug shares only a file with: shown apart, left out of rate and n. */
    not_known?: number;
    label: string;
  };
  f3: { unclassified: number | null; n: number; other: number };
}

export interface HarnessProbeSuggestion {
  trigger: "new_row" | "version_change";
  vendor: string;
  model: string;
  binary_version: string;
  estimated_tokens: HarnessCost | { comparable: boolean; reported: number; finished: number; reason?: string; tokens_per_attempt?: number };
  reason: string;
}

/** The platform average for one cell, or a stated reason there is none (PRD-38 D13). */
export type HarnessPlatformCell =
  | { rate: number; n: string; orgs: number }
  | { rate: null; reason: string };

/** One skill or MCP server name. `source` is a type (`user`, `project`, `seat`), never a path. */
export interface HarnessSurfaceItem {
  name: string;
  source: string;
}

export interface HarnessSurfaceHarness {
  vendor: string;
  installed: boolean;
  skills_status: "checked" | "partial" | "unknown";
  skills_reason: string;
  skills: HarnessSurfaceItem[];
  disabled?: HarnessSurfaceItem[];
  mcps_status: "checked" | "partial" | "unknown";
  mcps_reason: string;
  mcps: HarnessSurfaceItem[];
}

export interface HarnessSurfaceGap {
  name: string;
  present: string[];
  absent: string[];
  disabled_on: string[];
  partial_present: string[];
}

export interface HarnessSurfaceKind {
  compared: string[];
  partial: string[];
  rows: HarnessSurfaceGap[];
  reason: string;
}

export interface HarnessSurfaceNote {
  vendor: string;
  kind: "skills" | "mcps";
  status: string;
  reason: string;
}

/**
 * What a child on one machine loads. `reported: false` means nobody has posted a scan.
 * That is not "the harnesses match".
 */
export interface HarnessSurface {
  reported: boolean;
  reason: string;
  host?: string;
  reported_at?: string | null;
  other_hosts?: { host: string; reported_at: string | null }[];
  harnesses: HarnessSurfaceHarness[];
  skills?: HarnessSurfaceKind | null;
  mcps?: HarnessSurfaceKind | null;
  notes?: HarnessSurfaceNote[];
}

/** GRPH-P117 Savings measure — one group (routed or holdout) of one scorer head. Every cost
 *  arrives with its n; a null per-sign-off figure is unreported, never 0. */
export interface SavingsGroup {
  n: number;
  signed_off: number;
  sign_off_rate: number | null;
  signed_off_items: number;
  wall_seconds_per_sign_off: number | null;
  tokens_per_sign_off: number | null;
  wall_reported: number;
  tokens_reported: number;
  size_bands: Record<"S" | "M" | "L", number>;
  below_floor: boolean;
}

/** One scorer head's routed-against-holdout row. `below_floor` is never a saving. */
export interface SavingsScorer {
  head: string | null;
  below_floor: boolean;
  routed: SavingsGroup;
  holdout: SavingsGroup;
  frontier_routed: number;
  cheap_failures_avoided: number | null;
  cheap_sign_offs_forgone: number | null;
  saved_per_sign_off: { wall_seconds: number | null; tokens: number | null };
}

/** GET /api/harness/savings (GRPH-2313/2315). */
export interface HarnessSavings {
  project_id: string;
  window_days: number;
  floor: number;
  per_scorer: boolean;
  scorers: SavingsScorer[];
  estimate: boolean;
  /** The resolved tier scorer's own calibration (its stored `s0`), or null. */
  calibration: { head: string; s0: Record<string, unknown> | null } | null;
  /** GRPH-2466: the console's per-tier routing saving. */
  routing_saving?: RoutingSaving;
  /** GRPH-2467 / GRPH-P126 savings report. Money is priced on read at list prices. */
  prices?: { table: string; version: string; basis: "list_price" };
  tokens_saved?: SavingsHeadlineTokens;
  cost_saved?: SavingsHeadlineCost;
  weekly_tokens_saved?: SavingsWeek[];
  tokens_by_model_and_tier?: TokensByModelAndTier;
  created_to_done_by_week?: CreatedToDoneWeek[];
}

/** A routing-saving cell below the floor: left out with its reason, never summed in. */
export interface RoutingCellLeftOut {
  tier_requested: string;
  reason: string;
  routed_signed_off: number;
  holdout_signed_off: number;
}

/** One qualifying per-tier cell. A null saving is unavailable with its `*_reason`, never 0. */
export interface RoutingCell {
  tier_requested: string;
  routed_signed_off: number;
  holdout_signed_off: number;
  saving_tokens: number | null;
  saving_seconds: number | null;
  saving_usd: number | null;
  tokens_reason?: string;
  seconds_reason?: string;
  usd_reason?: string;
  unpriced_models?: string[];
  price_version: string;
}

/** `routing_saving`: available (cells + left-out cells) or unavailable (every cell left out). */
export type RoutingSaving =
  | {
      status: "available";
      tokens: number | null;
      seconds: number | null;
      usd: number | null;
      price_version: string;
      cells: RoutingCell[];
      partial: boolean;
      cells_left_out: { count: number; no_holdout: number; holdout_too_small: number; cells: RoutingCellLeftOut[] };
      tokens_partial: boolean;
      seconds_partial: boolean;
      usd_partial: boolean;
      floor: number;
    }
  | {
      status: "unavailable";
      reason: string;
      /** Every cell, each left out with its own reason. */
      cells: RoutingCellLeftOut[];
      floor: number;
      routed_signed_off?: number;
      holdout_signed_off?: number;
    };

/** Tokens saved over the qualifying cells; null with `reason` when there is no figure. */
export interface SavingsHeadlineTokens {
  tokens: number | null;
  partial?: boolean;
  reason?: string;
}

/** Cost saved at list prices, always with the price version it was priced at. */
export interface SavingsHeadlineCost {
  usd: number | null;
  partial?: boolean;
  reason?: string;
  price_version: string;
  basis: "list_price";
}

/** One ISO week of the window. `tokens: null` is a week with no figure (`reason`), never 0. */
export interface SavingsWeek extends SavingsHeadlineTokens {
  week: string;
  this_week_so_far: boolean;
  /** Set when the window's start cuts this week: the date (YYYY-MM-DD) the window starts in it. */
  partial_from?: string;
}

export interface TokensByModelAndTierRow {
  tier_requested: string;
  vendor: string;
  model: string;
  attempts_finished: number;
  tokens_attempts: number;
  tokens_in: number | null;
  tokens_out: number | null;
  tokens: number | null;
  tokens_partial: boolean;
  tokens_reason?: string;
  usd: number | null;
  usd_reason?: string;
}

export interface TokensByModelAndTier {
  price_version: string;
  basis: "list_price";
  rows: TokensByModelAndTierRow[];
}

export interface CreatedToDoneWeek {
  week: string;
  this_week_so_far: boolean;
  /** Set when the window's start cuts this week: the date (YYYY-MM-DD) the window starts in it. */
  partial_from?: string;
  items_created: number;
  items_done: number;
  created_to_done_count: number;
  created_to_done_seconds: number | null;
  mean_seconds: number | null;
  reason?: string;
}

export interface HarnessReport {
  project_id?: string;
  org_id?: string;
  scope?: "project" | "org";
  projects?: string[];
  /** Null on a self-hosted instance; `platform_reason` says why. */
  platform?: { cells_with_overlay: number; min_orgs: number; min_n: number; max_org_share: number } | null;
  platform_reason?: string;
  window_days: number;
  versions: "current" | "all";
  floor: number;
  skew_share: number;
  generated_at: string;
  cells: HarnessCell[];
  below_floor_count: number;
  /** One group per display vendor, with a row per model and one for no model (GRPH-2088). */
  vendor_groups?: HarnessVendorGroup[];
  /**
   * Models with history that the latest known listing for their harness does not offer
   * (GRPH-2282). `listed_at` is when that listing was asked. Absent on an older response.
   */
  removed_models?: { vendor: string; model: string; listed_at: string }[];
  coverage?: { attempts: number; with_leaf: number; rate: number | null };
  capability_set?: {
    leaves: string[];
    families: Record<string, string[]>;
    labels: Record<string, string>;
  };
  review_cells?: HarnessReviewCell[];
  probe_suggestions?: HarnessProbeSuggestion[];
  snapshot_at?: string | null;
  unavailable?: HarnessUnavailable[];
  /** Absent on a response that predates the field. The page must not read that as a match. */
  surface?: HarnessSurface;
}

export interface HarnessVendorGroup {
  vendor: string;
  runs: number;
  rows: {
    model: string;
    /** The model, or `model not reported` when the vendor named none. */
    label: string;
    model_reported: boolean;
    runs: number;
    /** The stored vendor:model pairs this row folds. */
    members: { vendor: string; model: string }[];
  }[];
}

export interface HarnessUnavailable {
  vendor: string;
  model: string;
  capability: string;
  reason: "not installed" | "excluded" | "policy" | string;
  label: string;
  control: string;
  drops: number;
  score?: number | null;
  layer?: string;
}

/** PRD-38 D7: a drafted recommendation. Nothing here is applied by the page. */
export interface HarnessCardCell {
  cell: HarnessCellKey;
  finished: number;
  signed_off: number;
  rate: number | null;
  below_floor?: boolean;
  sampling?: HarnessSampling;
  skew?: { reason: keyof HarnessSampling; share: number } | null;
}

export interface HarnessReplay {
  considered: number;
  changed: number;
  skipped_no_resolution: number;
  truncated: boolean;
  moves: { from: string; to: string; count: number }[];
  summary: string;
}

export interface HarnessCard {
  rule: string;
  key: string;
  evidence_hash: string;
  title: string;
  detail: string;
  cells: HarnessCardCell[];
  siblings: HarnessCardCell[];
  draft: Record<string, unknown>;
  replay: HarnessReplay;
  thresholds: Record<string, number>;
  state: "new" | "accepted" | "dismissed";
  previously: { state: string; at: string; evidence_changed: boolean } | null;
}

export interface HarnessRecommendations {
  project_id: string;
  cards: HarnessCard[];
  rules: string[];
  lessons_drafted: string[];
  window_days: number;
  floor: number;
}

/** PRD-62 S5: a count the supervisor does not report yet is null, never 0. */
export interface HarnessCapacityEntitlement {
  id: string;
  vendor: string;
  kind: string;
  plan_label: string;
  state: "available" | "unknown" | "exhausted" | "broken" | "unreachable";
  vendor_text: string;
  since: string | null;
  /** GRPH-1337: the runner or agent it is declared on (null when unknown), and a subscription's owner. */
  runner: { label: string | null; owner: string | null };
  /** GRPH-1337: trailing 7 UTC days, oldest first; a day with no spend report is null, never 0. */
  daily_tokens: (number | null)[];
  /** GRPH-1337: when `vendor_text` was recorded; null with no text. */
  seen_at: string | null;
  reset_cadence: string | null;
  token_budget: number | null;
  week: { tokens: number; reported: number; unreported: number; limit_hits: number };
  projected_exhaustion: { at: string | null; reason: string; basis?: string };
  /** D4: on a `broken` entitlement, the runner that reported the failure, and who declares it. */
  reported_by: HarnessCapacityRunner | null;
  declared_by: HarnessCapacityRunner[];
  /** The owner's stated next reset (never parsed from vendor text); null = not stated. Absent on older servers. */
  next_reset_at?: string | null;
  /** On an `unreachable` entitlement, the state its events last gave; null otherwise. */
  last_known_state?: HarnessCapacityEntitlement["state"] | null;
  /** The current budget period, placed and graded on the server. Absent on older servers. */
  burn_down?: HarnessBurnDown;
}

export type HarnessBurnVerdict = "runs_out_early" | "on_track" | "stopped" | "run_out" | "no_spend";

export type HarnessBurnDown =
  | { available: false; reason: string }
  | {
      available: true;
      period: "daily" | "weekly" | "monthly";
      /** The series' step: hours for a daily budget, days otherwise. */
      step: "hour" | "day";
      start: string;
      end: string;
      budget: number;
      /** Reported tokens this period; `unreported` spawns are counted, never spent as zero. */
      spent: number;
      left: number;
      unreported: number;
      series: { at: string; left: number }[];
      forecast: {
        verdict: HarnessBurnVerdict;
        recent_steps: number;
        recent_rate: number;
        avg_rate: number;
        runs_out_at: string | null;
        left_at_reset: number | null;
        stopped_at: string | null;
      };
    };

export interface HarnessCapacityRunner {
  agent_id: string;
  label: string;
  worktree: string;
}

export interface HarnessRoutingDecisionRow {
  item_key: string;
  entitlement_id: string | null;
  reason: string;
  at: string;
}

export interface HarnessRoutingDecisionGroup {
  verdict: string;
  label: string;
  /** null = the router never records this verdict; `note` says so. */
  count: number | null;
  recent: HarnessRoutingDecisionRow[];
  note: string | null;
}

export interface HarnessRoutingDecisions {
  window_start: string;
  window_end: string;
  groups: HarnessRoutingDecisionGroup[];
  /** Why there are no decisions, when the server says. */
  reason: string | null;
}

export interface HarnessCapacity {
  org_id: string;
  as_of: string;
  org: { name: string; entitlement_count: number };
  /** D7, per builder vendor: `vendors` can review and hold headroom; `empty_for` / `only_unknown_for`
   * name the builder vendors whose reserve (another eligible vendor) is empty or unknown-only. */
  review_reserve: {
    vendors: string[]; empty: boolean; empty_for: string[];
    only_unknown: boolean; only_unknown_for: string[]; warning: string | null;
  };
  entitlements: HarnessCapacityEntitlement[];
  routing_decisions: HarnessRoutingDecisions;
  utilization: {
    week_start: string;
    week_end: string;
    share_used: number | null;
    /** True when some spend reported no token count: `share_used` is then a floor. */
    share_is_lower_bound: boolean;
    tokens_used: number;
    budget: number | null;
    entitlements_with_budget: number;
    entitlements_without_budget: number;
    unreported_spends: number;
    /** Distinct items the router claimed in the week. Absent on older servers. */
    items_routed?: number;
    waves_ended_by_capacity: { count: number | null; note: string };
    items_deferred_to_reset: { count: number | null; note: string };
  };
}

export interface HarnessGradingRule {
  id: string;
  title: string;
  detail: string;
  thresholds: Record<string, number>;
}

export type HarnessVerdict = "PREFER" | "OK" | "AVOID" | "PROBE";

export interface HarnessRoutingRow {
  function: string;
  /** The served catalog label for `function`. Absent on a server that predates it. */
  label?: string;
  effort_band: string;
  /** Graded on the server. A server that predates the grading sends measured / below_floor. */
  verdict: HarnessVerdict | string;
  confidence?: "high" | "medium" | "low";
  attempts: number;
  signed_off?: number;
  /** Null when the verdict is PROBE: nothing above the floor, so no rate is cited. */
  rate?: number | null;
  pick: string;
  evidence: string;
  fallback: string | null;
  fallback_rate?: number | null;
  /** The pick won on cost within the margin, not on rate. */
  cheaper?: boolean;
  layer?: string;
}

export interface HarnessVerdictRule {
  id: HarnessVerdict;
  detail: string;
}

export interface HarnessGuidance {
  project_id: string;
  grading_rules: HarnessGradingRule[];
  routing: HarnessRoutingRow[];
  generation_stamp: {
    window_days: number;
    floor: number;
    attempts: number;
    supervisors_served: number;
    generated_at: string;
  };
  /** How a routing cell becomes a verdict. Absent on a server that predates it. */
  verdict_rules?: HarnessVerdictRule[];
  /** The exact `routing_guidance` text fleet_status carries. */
  served_text?: string;
  fleet_status_text: string;
}

// ── Rules map (GRPH-P61 §3–§4, GRPH-1162) ────────────────────────────────────
/** `services/rules.py:ENFORCEMENT_ORDER`, strongest first. */
export type RuleEnforcement = "enforced" | "checked" | "external" | "advisory" | "unmeasured";
/** A stage reads `not_used` only when every rule on it is unused under the gitops model. */
export type RuleStageState = RuleEnforcement | "not_used";

export interface RuleEnforcer {
  /** `services/rules.py:ENFORCER_KINDS`. */
  kind: string;
  ref: string;
  /** Empty when the server has no link for it. */
  url: string;
}

export interface RuleResult {
  outcome: "pass" | "fail";
  at: string;
  item: string;
  commit: string;
}

export interface RuleFlowRule {
  id: string;
  stage: string;
  title: string;
  summary: string;
  enforcement: RuleEnforcement;
  channel: string | null;
  enforcer: RuleEnforcer;
  truth: "db" | "code" | "repo_file" | "derived";
  scope: string;
  models: string[];
  value: string | boolean | null;
  source: string | null;
  used: boolean;
  label: string | null;
  /** Sent (as null) on every rule; a list only on the skills pack. Null on the pack: the gban
   *  package was not readable on the server. */
  skills: { name: string; url: string }[] | null;
  /** The gban version the skills ship at (cli-v<version> in each url); null with `skills`. */
  skills_version?: string | null;
  /** Only on a `checked` rule; null when nothing has been recorded. */
  last_result?: RuleResult | null;
  /** `toggle` on a library rule (PRD-P63 D3); null on every other rule. */
  control?: "toggle" | "select" | null;
  /** Set when the project's own setting means the rule does not hold here (GRPH-1497). */
  not_used_reason?: string | null;
  /** Library rules only: the resolved params and where they came from. */
  params?: RuleToggleValue<Record<string, RuleParamValue>> | null;
  /** Library rules only: the org has fixed this rule for every project. */
  locked?: boolean | null;
  /** Library rules only: the pack loader refused the template, and why (PRD-P63 D12). */
  unmeasured_reason?: string | null;
}

// ── Library rule toggles (GRPH-1262, GRPH-1268) ──────────────────────────────
/** `services/rule_toggles.py:_resolve` — project → org → platform default (PRD-P63 D4). */
export type RuleToggleSource = "project" | "org" | "platform default";

/** A param is the type of its template default: a list of strings and a table of string lists
 *  (`plan.path_classes`) come through as themselves (GRPH-1598). */
export type RuleParamValue = string | number | boolean | string[] | Record<string, string[]>;

/** `GET /projects/{id}/paths/count` (GRPH-1597). `files` is null, never 0, when the graph cannot count. */
export interface PathCount {
  path: string;
  normalised: string;
  files: number | null;
}
export interface PathCounts {
  indexed: boolean;
  paths: PathCount[];
}

/** `GET /rules/exclusive_areas/preview`: the open items the candidate prefixes would serialise. */
export interface SerialisationPreview {
  serialised: { id: string; title?: string }[];
}

export interface RuleToggleValue<T> {
  value: T;
  source: RuleToggleSource;
}

/** What a Reset (null) would land on: the org's value, or the platform default (GRPH-1631). */
export type RuleToggleInherits = "org" | "platform default";

export interface RuleToggle {
  rule_id: string;
  stage: string;
  title: string;
  on: RuleToggleValue<boolean>;
  params: RuleToggleValue<Record<string, RuleParamValue>>;
  /** Per field, what a Reset would inherit (GRPH-1631). */
  inherits?: { on: RuleToggleInherits; params: RuleToggleInherits };
  /** Per field, the VALUE a Reset would land on: the org row's, else the library default (GRPH-1727). */
  inherited?: { on: boolean; params: Record<string, RuleParamValue> };
  locked: boolean;
  /** The org id holding the lock; null when unlocked. */
  locked_by: string | null;
  /** Only on `merge.done_predicates`: each predicate `done` needs and where it came from. */
  effective_predicates?: EffectivePredicate[];
  /** GRPH-1777: `observing` (on, measured, not enforced) or `active`. */
  state?: string | null;
  /** Present while `state` is `observing`; null/absent reads UNMEASURED, never 0. */
  observation?: RuleObservationSummary | null;
}

/** What an observing rule has recorded since it began observing (GRPH-1777). */
export interface RuleObservationSummary {
  since: string | null;
  would_hold: number | null;
  would_refuse: number | null;
  would_allow?: number | null;
  would_have: number | null;
  decision_due: boolean;
  decision_due_reason: string | null;
  /** Who measures the would-have (GRPH-1809). Absent from an older server: read as "server". */
  measured_by?: "server" | "supervisor" | "brief";
  /** Server rules: checks that ran since adoption (sign-offs checked). */
  checks?: number | null;
  /** What a check is ("sign-offs"); null when the server does not count this rule's checks. */
  checks_noun?: string | null;
  /** Supervisor rules: when the fleet supervisor last reported; null = not yet. */
  last_supervisor_report?: string | null;
}

/** One would-have outcome row; the rule's own history, kept across promotion. */
export interface RuleObservation {
  id: number;
  rule_id: string;
  outcome: "would_hold" | "would_refuse";
  item_id: string | null;
  commit: string | null;
  detail: Record<string, unknown>;
  at: string;
}

/** Adopted or open guidance for a stage: ADVISORY text with its citations (GRPH-1780). */
export interface RuleGuidance {
  id: number;
  project_id: string;
  kind: string;
  stage: string;
  label: string;
  text: string;
  citations: RuleProposalCitation[];
  proposer: string;
  proposer_kind: string;
  status: string;
  created_at: string;
}

export interface EffectivePredicate {
  name: string;
  source: "deployment" | "project";
  when?: string;
}

/** A measured value from `GET /rules/effect`: never a bare 0 when `status` is not `measured`. */
export interface RuleMeasured {
  status: "measured" | "insufficient" | "unavailable";
  value: number | null;
  n: number | null;
  min_n: number;
  reason: string | null;
}

export interface RuleEffectRule {
  rule_id: string;
  /** Earliest recorded off→on in this scope; null when the rule was never adopted or its time is unknown. */
  adopted_at?: string | null;
  /** The server's caveat on the escape windows (observational, no cause claimed). */
  escape_note?: string | null;
  caught: RuleMeasured & { items?: string[] };
  cost: { overridden: RuleMeasured; held_seconds: RuleMeasured };
  escape_rate: { before: RuleMeasured; after: RuleMeasured };
}

/** `GET /rules/effect` for one project (GRPH-1265). */
export interface RuleEffect {
  scope: string;
  rules: RuleEffectRule[];
}

export interface RuleToggles {
  /** False until a rule pack is loaded: an empty list then means "no library". */
  library_loaded: boolean;
  toggles: RuleToggle[];
}

/** `null` for `on`/`params` clears this scope's value so it inherits. `reason` is the audit record. */
export interface RuleToggleWrite {
  on?: boolean | null;
  params?: Record<string, RuleParamValue> | null;
  /** Org writes only. */
  locked?: boolean;
  reason: string;
}

/** One rule in a batch write: `on` / `params` null clears the project's value; omitted = no change. */
export interface RuleToggleBatchEntry {
  rule_id: string;
  on?: boolean | null;
  params?: Record<string, RuleParamValue> | null;
}

/** `PUT /rules/toggles` (GRPH-1594): several rules under one reason, all-or-nothing. */
export interface RuleToggleBatchWrite {
  toggles: RuleToggleBatchEntry[];
  reason: string;
  /** The stage editor's gitops patch, applied in the same transaction (GRPH-1632). */
  gitops?: GitopsPatch;
}

export interface RuleToggleBatchOut {
  toggles: RuleToggle[];
}

// ── Quick configure: the pack's strictness profiles (GRPH-1600, GRPH-1609) ─────────
/** One rule a profile pins: its on/off and the params it names (unnamed params are left alone). */
export interface RuleProfilePin {
  rule_id: string;
  state: "on" | "off";
  params: Record<string, RuleParamValue>;
  /** False when the loaded library cannot enforce the rule: the apply refuses the profile. */
  enforceable: boolean;
}

export interface RuleProfile {
  id: string;
  title: string;
  summary: string;
  version: string | number | null;
  pins: RuleProfilePin[];
}

/** The project's latest `apply_rule_profile` event. */
export interface RuleProfileApplied {
  profile: string | null;
  version: string | number | null;
  pack_version: string | null;
  exceptions: string[];
  skipped: string[];
  by: string | null;
  at: string;
}

/** `GET /rules/profiles?project_id=`: the pack's profiles, least strict first, and the applied level. */
export interface RuleProfiles {
  project_id: string;
  pack_loaded: boolean;
  pack_version: string | null;
  order: string[];
  profiles: RuleProfile[];
  applied: RuleProfileApplied | null;
}

export interface RuleProfileDriftRow {
  rule_id: string;
  kind: "weakening" | "changed" | "unmeasured";
  detail: string;
}

/** `GET /rules/profiles/{id}/drift`: how the project differs from the profile now. */
export interface RuleProfileDrift {
  project_id: string;
  profile: string;
  state: "clean" | "drifted";
  differs_in: number;
  summary: string;
  weakening: number;
  drift: RuleProfileDriftRow[];
}

export interface RuleProfileDiffRow {
  rule_id: string;
  change: "added" | "removed" | "state_changed" | "params_changed";
  kind: "weakening" | "changed";
  from?: unknown;
  to?: unknown;
}

/** One applied profile the loaded pack has a newer version of. `diff` is null when the apply
 *  predates recorded pins, so there is nothing to diff against. */
export interface RuleProfileUpdate {
  profile: string;
  applied_version: string | number | null;
  offered_version: string | number | null;
  pack_version: string | null;
  diff: RuleProfileDiffRow[] | null;
  weakening: number | null;
}

export interface RuleProfileUpdates {
  project_id: string;
  updates: RuleProfileUpdate[];
}

export interface RuleProfileApplyWrite {
  reason: string;
  /** Rule ids left as they are, recorded as the level's exceptions. */
  except: string[];
  /** Apply the rest when the org has locked a rule the profile names. */
  skip_locked: boolean;
}

export interface RuleProfileApplyOut {
  project_id: string;
  profile: string;
  applied: string[];
  excepted: string[];
  skipped_locked: string[];
}

export interface RuleStage {
  id: string;
  title: string;
  summary: string;
  state: RuleStageState;
  rules: RuleFlowRule[];
}

/** `published: false` carries null numbers; the UI never shows 0 or computes one (GRPH-1192). */
export interface RefusalCoverage {
  published: boolean;
  n: number | null;
  m: number | null;
  commit: string | null;
  published_at: string | null;
}

/** Which plane holds the gitops contract; the flow carries it so the view fetches gitops once. */
export interface RuleFlowControl {
  state: string;
  writable: boolean;
  message: string;
  org_name: string;
}

export interface RulesFlow {
  version: string;
  control: RuleFlowControl;
  /** Null when the project's gitops model is unmeasured. */
  model: string | null;
  stages: RuleStage[];
  edges: [string, string][];
}

// ── Recommended rules (GRPH-1160, GRPH-1164) ──────────────────────────────────
export interface SuggestionEvidence {
  text: string;
  source: string;
  link: string;
}

export interface RuleSuggestion {
  id: string;
  stage: string;
  level: string;
  title: string;
  why: string;
  /** `value` is a gitops value the editor can prefill; `code` needs a change that has not shipped. */
  kind: "value" | "code" | string;
  rule_id: string | null;
  value: string | null;
  evidence: SuggestionEvidence[];
  fingerprint: string;
}

export interface SuggestionSource {
  source: string;
  /** `not_available` carries a `reason`; an empty suggestion list never stands in for it. */
  state: "read" | "not_available" | string;
  read_at: string | null;
  reason: string | null;
}

/** One ranked group of `refusal_unmapped` events (GRPH-1195). `daily` is oldest day first. */
export interface UnmappedGroup {
  where: string;
  status: number | null;
  /** The platform bucket: a refusal that named no project, returned to the project's owner only. */
  platform: boolean;
  count: number;
  last_at: string | null;
  daily: number[];
}

export interface UnmappedRefusals {
  days: number;
  /** Earliest refusal event recorded; null means none ever, which is not "zero since". */
  recording_since: string | null;
  groups: UnmappedGroup[];
}

export interface RecommendedRules {
  suggestions: RuleSuggestion[];
  sources: SuggestionSource[];
}

// --- Capacity tab: fallback ladder and routing reason --------------------------------------

export interface HarnessLadderRung { rung: string; label: string; description: string; removed: boolean }
export interface HarnessLadder {
  project_id: string;
  /** Every rung; the ones the policy removed are marked `removed`. */
  policy: HarnessLadderRung[];
  /** The caller's own ladder, or null when they follow the policy. */
  override: HarnessLadderRung[] | null;
  effective: HarnessLadderRung[];
  /** Profile rungs the policy removed ("Can't add back"). */
  refused: HarnessLadderRung[];
}

export interface HarnessRoutingAttempt {
  kind: string; entitlement_id: string | null; reason: string; agent_id: string | null;
  agent_vendor: string | null; agent_model: string | null; matched: boolean | null;
  reserved_until: string | null; ended_reason: string | null;
}
export interface HarnessRoutingReason {
  item_key: string; stage: string; claimant: string | null;
  attempts: HarnessRoutingAttempt[];
  latest: { verdict: string | null; entitlement_id: string | null; why: string } | null;
  /** Set when the item was never routed: the server's own words. */
  reason: string | null;
  at: string | null;
}

/** GRPH-1712: one decision a draft policy would have moved, re-ranked from its stored candidates. */
export interface RoutingReplayMove {
  item_key: string;
  at: string;
  from: { verdict: string; entitlement_id: string | null };
  to: { verdict: string; entitlement_id: string | null };
}

/** GRPH-1712: GET /harness/capacity/replay — the routing decisions of the window re-ranked under a
 *  draft policy. `moved`/`held` are null when nothing in the window is replayable (unknown, not 0). */
export interface RoutingReplay {
  project_id: string;
  days: number;
  window_start: string;
  window_end: string;
  decisions: number;
  replayable: number;
  not_replayable: number;
  moved: number | null;
  held: number | null;
  examples: RoutingReplayMove[];
  reason: string | null;
}

/** The draft a replay re-ranks under; an absent key keeps what each decision recorded. */
export interface RoutingReplayProposal {
  tie_break?: string;
  when_exhausted?: string;
  ladder?: string[];
  routing_mode?: string;
  subscription_order?: string[] | null;
  /** GRPH-1713: api_key and local orders (sent only with a routing_mode). */
  rung_order?: Partial<Record<"api_key" | "local", string[]>> | null;
  /** GRPH-1713: a rung's own tie-break. */
  rung_tie_break?: Partial<Record<LadderRungId, string>> | null;
  days?: number;
}

/** GRPH-1405: where the test suites run — the `build.test_scope` rule's `mode` param. */
export type TestScopeMode = "agent_full" | "agent_and_pr" | "agent_targeted";

/** GRPH-1703: what a builder does with a bug it finds — the `build.found_bug` rule's `mode` param. */
export type FoundBugMode = "fix_in_build" | "file_ticket";

/** One row of the bell's panel (GRPH-1527). */
export interface AlertRow {
  id: string;
  kind: "response_needed" | "drain_drained" | "drain_stalled" | "drain_waiting" | "drain_stuck" | "watcher_cap" | "watcher_refused" | "watcher_notice";
  /** The project the wait lives in — the Triage row is there. */
  project: string;
  /** The project's tag, for the meta line. */
  project_tag?: string | null;
  /** The wait item's own title: the row headline. `question` is the secondary line. */
  title?: string;
  /** Derived impact (GRPH-1607): a live drain is held on it, a ticket is blocked, or neither. */
  /** `watcher` (GRPH-2307): a standing watcher's cap, refused start or started/idle/stuck notice. */
  impact?: "drain_waiting" | "blocks" | "question" | "drain" | "watcher";
  /** `live | scheduled | not_live | unknown` — the drain-status read behind `impact`. */
  drain?: "live" | "scheduled" | "not_live" | "unknown";
  question: string;
  body: string;
  /** Empty on a drain notice (P99): it has no wait. */
  wait: string | null;
  ticket: string | null;
  /** A drain notice's run and PRD id (GRPH-2217); `run_id` is null when no run can be resolved. */
  run_id?: string | null;
  prd_id?: string | null;
  prd: string | null;
  asked_by: string | null;
  created_at: string | null;
  read: boolean;
  /** On `response_needed` rows (GRPH-3515): the ticket's stage as Live reads it; null with no ticket. */
  stage?: LiveStage | null;
  /** On `response_needed` rows: the recommendation Triage would offer first, else null. */
  recommendation?: AlertRecommendation | null;
}

export interface AlertRecommendation {
  text: string;
  reason: string;
  source: "arbiter" | "asker";
}

/** Browser push availability (GRPH-1528): `configured` is false without VAPID keys. */
export interface PushStatus {
  configured: boolean;
  public_key: string | null;
}

export interface AlertsFeed {
  unread: number;
  alerts: AlertRow[];
}

/** A blocking fix on a PRD (GRPH-1684): `blocks` are the keys of the items it holds. */
export interface BlockingFix { id: string; status: string; blocks: string[] }

/** `/prds/{id}/completeness`. `blocking_fixes` is absent when the server did not compute it. */
export interface PrdCompleteness { blocking_fixes?: BlockingFix[] }

/** A cited file span, an item, an observation, a lesson or a url (GRPH-1775). */
export type RuleProposalCitation =
  | { kind: "file"; ref: { path: string; commit: string; lines: string } }
  | { kind: "item" | "observation" | "lesson" | "url"; ref: string };

/** A rule proposal (GRPH-1775 / P91 D2). `loosens` is the server's own direction verdict. */
export interface RuleProposal {
  id: number;
  project_id: string;
  kind: string;
  rule_id: string;
  primitive: string;
  draft: Record<string, unknown>;
  params: Record<string, unknown>;
  citations: RuleProposalCitation[];
  proposer: string;
  proposer_kind: string;
  direction: string;
  loosens: boolean;
  status: string;
  folded: boolean;
  /** GRPH-2083: what a card reads, computed by the server on the project and org reads. */
  stage?: string | null;
  label?: string | null;
  current?: ProposalValue | null;
  proposed?: ProposalValue | null;
  change?: "turn_on" | "tighten" | "loosen" | "new_rule" | "unranked" | null;
  effect?: string | null;
  /** Why the proposer wants it, in the proposer's words. Shown as theirs, never as Graphban's. */
  why?: string | null;
  created_at: string;
  decided_by?: string | null;
  decided_reason?: string | null;
}

/** A rule's value as a proposal card shows it; `source` is project / org / platform default / off. */
export interface ProposalValue {
  on: boolean;
  params: Record<string, unknown>;
  source?: string;
}

/** One finding of a rules import run (GRPH-1951 / P92 D3). */
export interface ImportFinding {
  id: number;
  /** `notice`: a rescan's drift notice (`source gone` / `source moved`, in `label`), never filed. */
  bucket: "proposed" | "external" | "gap" | "notice";
  stage: string;
  quote: string;
  source: { path: string; url?: string };
  label: string | null;
  text: string | null;
  proposal_id: number | null;
  guidance_id: number | null;
  /** Why the pipeline refused to file this finding; null when it was filed. */
  refused?: string | null;
  proposal: RuleProposal | null;
}

export interface ImportRunReport {
  id: number;
  project_id: string;
  commit: string;
  created_by: string;
  created_at: string | null;
  sources_unread: { path: string; reason?: string }[];
  sources_read: { path: string }[];
  findings: ImportFinding[];
}

/** A finding's file citation, as the recommendation names it (GRPH-2415). */
export interface ImportCitation { finding_id: number; path: string | null; lines: string | null; url?: string | null }

/** One finding of the run, for the setup wizard's detected column. `gap` reads as `guidance`. */
export interface DetectedFinding extends ImportCitation {
  bucket: "proposed" | "external" | "guidance" | string;
  stage: string;
  rule_id: string | null;
  quote: string;
  label: string | null;
  refused: string | null;
}

export interface LevelScore {
  profile: string;
  title: string;
  score: number;
  held: { rule_id: string; pin: Record<string, unknown>; value: Record<string, unknown>; finding_ids: number[] }[];
  missing: { rule_id: string; pin: Record<string, unknown>; value: Record<string, unknown> | null }[];
  /** Pins the project already beats: applying the level would loosen them, so they stay. */
  keep_current?: { rule_id: string; pin: Record<string, unknown>; current: Record<string, unknown> | null }[];
}

/** GET /projects/{id}/rules/recommendation: the level, tightenings and kept-outside findings
 * an import run implies. Reads only; `level` is null (with `reason`) when nothing can be named. */
export interface ImportRecommendation {
  project_id: string;
  run_id: number | null;
  commit: string | null;
  pack_loaded: boolean;
  pack_version: string | null;
  trial: string;
  level: LevelScore | null;
  reason: string | null;
  scores: LevelScore[];
  tightenings: {
    rule_id: string;
    kind: "library" | "new_rule";
    primitive: string | null;
    title: string;
    params: Record<string, unknown>;
    level_value: Record<string, unknown> | null;
    citations: ImportCitation[];
  }[];
  kept_outside: (ImportCitation & { bucket: "external" | "guidance"; stage: string; label: string | null; text: string })[];
  conflicts: { rule_id: string; chosen: Record<string, unknown>; note: string; findings: (ImportCitation & { params: Record<string, unknown> })[] }[];
  detected: DetectedFinding[];
}

export interface ImportRunSummary { id: number; commit: string; created_by: string; created_at: string | null; unread: number }

/** Who decided a proposal, when and why, read from its audit event (GRPH-1807). */
export interface ProposalDecision {
  by: string;
  at: string | null;
  reason: string | null;
}

/** The rule-primitive contract as served by the API (GRPH-1773 / GRPH-1810). */
export interface RulePrimitiveParam {
  name: string;
  type: string;
  required: boolean;
  comparator: string | null;
}

export interface RulePrimitive {
  id: string;
  stage: string;
  level: string;
  params: RulePrimitiveParam[];
}

export interface RulePrimitiveContract {
  api_version: string;
  primitives: RulePrimitive[];
}

export interface CustomRuleWrite {
  slug: string;
  primitive: string;
  title: string;
  why: string;
  reason: string;
  params: Record<string, unknown>;
}

/** A custom rule with its author and why (GRPH-1774 / P91 D1). */
export interface CustomRule {
  rule_id: string;
  primitive: string;
  stage: string;
  title: string;
  why: string;
  claims: string;
  params: Record<string, unknown>;
  state: string;
  author: string | null;
  reason: string;
  created_at: string;
  on: boolean;
  source: string;
  unmeasured_reason?: string | null;
}

/** One open PRD-link thread or pending link request in the org oversight view (GRPH-P104 S5). */
export interface OversightSuggestion {
  message: number;
  title: string;
  outcome: "undecided" | "filed" | "declined" | "conflict";
  code: string;
  item: string | null;
  stale: boolean;
}
export interface OversightQuestion {
  message: number;
  body: string;
  stale: boolean;
}
export interface OversightThread {
  link: {
    id: string;
    status: string;
    reason: string;
    from: { id: string; title?: string; status?: string };
    to: { id: string; title?: string; status?: string };
  };
  projects: { from: string; to: string };
  status: "pending" | "accepted";
  latest_kind: string | null;
  age_seconds: number;
  suggestions: OversightSuggestion[];
  questions: OversightQuestion[];
  stale: boolean;
  can_decide: boolean;
}
export interface LinkOversight {
  stale_after_hours: number;
  threads: OversightThread[];
}

/** A stored tier scorer a `delegation.tier` pointer can name (GRPH-P107 S3). */
export type TierScorerView = {
  name: string; job: string; auc: number | null; gate_passed: boolean;
  cheap_model: string; created_at: string | null;
};
/** One decider job's pointer and what it resolves to (GRPH-P105 S1). `source: "none"` with an
 *  empty `head` is a role with no pointer. */
export type DeciderRoleView = {
  role: string;
  project: Record<string, unknown> | null;
  org: Record<string, unknown> | null;
  platform: Record<string, unknown> | null;
  source: string;
  credential_id: string | null;
  head: string;
  gate_passed: boolean;
  calibration: Record<string, unknown>;
};

/** GRPH-2248: one task of one pair of a bench request. */
export interface BenchTask {
  task_id: string;
  state: "pending" | "running" | "done" | "skipped";
  outcome: string;
  detail: string;
  claimed_by: string | null;
  lease_expires_at: string | null;
  /** The drain and harness binary version that ran it. */
  drain: string | null;
  binary_version: string;
}

/** GRPH-P108: one harness:model pair of a bench request. */
export interface BenchPair {
  tasks?: BenchTask[];
  vendor: string;
  model: string;
  state: "pending" | "running" | "done" | "failed" | "skipped";
  baseline_id: string | null;
  failure: string;
  skip_reason: string;
}

/** GRPH-P108: a person's request that the line's drain benchmark the harnesses. */
export interface BenchRequest {
  id: string;
  project_id: string;
  requested_by: string;
  /** "quick" is the fixed quick sample; "all" is the full suite. */
  suite: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  claimed_by: string | null;
  lease_expires_at: string | null;
  pairs: BenchPair[];
  current: { vendor: string; model: string } | null;
  failure: string;
  /** When the last task posted; null before the first. */
  last_task_at?: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
}

/** One row of the Runs report (GRPH-2215). A fact with no record reads "not recorded". */
export interface RunRow {
  id: string;
  name: string;
  scope: string;
  scope_kind: string;
  scope_id: string;
  machine: string;
  started_at: string;
  closed_at: string | null;
  /** running | drained | stalled | stopped | expired | "ended, no exit recorded" */
  outcome: string;
  exit_reason: string;
  items_built: number | string;
  items_reviewed: number | string;
  items_bounced: number | string;
  items_merged: number | string;
  pr_count: number | string;
  tokens: number | string;
}

export interface RunsReport {
  runs: RunRow[];
  total: number;
  machines: string[];
  scopes: string[];
  retention_days: number;
  call_detail_retention_days: number;
}

export interface RunsFilter { outcome?: string; scope?: string; machine?: string }

/** The run detail (GRPH-2216). `action` names what happened ("claimed", "claimed for review",
 *  "signed off", "bounced"); `kind` is the coarse bucket, shown only when there is no action (GRPH-2232). */
export interface RunTimelineEvent { ts: string; kind: "claim" | "review" | "bounce" | "merge"; action?: string; agent_id: string; item: string }
export interface RunChild { id: string; item_id: string; vendor: string; model: string; wall_seconds: number | string; outcome: string }
export interface LeftBehindCheck {
  name: string;
  state: "found" | "nothing" | "could_not_run";
  found: string[];
  /** "ran, found N" | "ran, found nothing" | "could not run: <why>" */
  result: string;
}
export interface RunDetail {
  run: RunRow;
  timeline: { events: RunTimelineEvent[]; call_detail: string; note: string | null };
  children: RunChild[];
  left_behind: { checks: LeftBehindCheck[]; nothing_left_behind: boolean };
  call_detail_retention_days: number;
}

/** One weekly tier-routing savings row a box contributes (GRPH-2304). Raw sums per group. */
export interface SavingsContributionRow {
  week: string;
  scorer_hash: string;
  cheap_model: string;
  cheap_binary_version: string;
  frontier_model: string;
  frontier_binary_version: string;
  routed_n: number;
  routed_signed_off: number;
  routed_wall_seconds: number;
  routed_tokens: number;
  holdout_n: number;
  holdout_signed_off: number;
  holdout_wall_seconds: number;
  holdout_tokens: number;
}

// ---- GRPH-P126: the Impact read (GET /api/harness/impact) ----------------------------------

/** A figure nobody reported: it says why. It is never rendered as 0 or as a dash alone. */
export interface ImpactUnavailable { status: "unavailable"; reason: string; needs?: string }
export interface ImpactRatio {
  status: "available"; value: number; numerator: number; denominator: number;
}
export type ImpactFigure = ImpactRatio | ImpactUnavailable;
export interface ImpactCoverage { deployments_reported: number; weeks_reported: number }
export interface ImpactCatchPart {
  status: "available";
  refusals: number | null; catches: number | null; friction: number | null;
  high_risk_catches: number | null; unclassified_catches: number; high_risk_partial: boolean;
  catches_per_100_signed_off: ImpactFigure;
}
export interface ImpactPerRule {
  rule_id: string; level: string; risk_class: string | null;
  refusals: number | null; catches: number | null; friction: number | null;
  high_risk_catches: number | null; would_refuse: number | null;
}
export type ImpactCaught = ImpactUnavailable | (ImpactCatchPart & {
  coverage: ImpactCoverage;
  rule_gates: ImpactCatchPart | ImpactUnavailable;
  review: ImpactCatchPart | ImpactUnavailable;
  per_rule: ImpactPerRule[];
});
export interface ImpactRuleSide {
  signed_off_items: number | null; fixes_after_signoff: number | null; fixes_per_100_items?: number;
}
export interface ImpactRuleRow {
  rule_id: string;
  status: "available" | "unavailable" | "not_enough_data" | "no_comparison_period";
  reason?: string; floor?: number;
  observing: ImpactRuleSide | null; enforcing: ImpactRuleSide | null;
}
export type ImpactRuleEffect = ImpactUnavailable | {
  status: "available"; floor: number; weeks: number;
  window: { from: string; to: string }; rules: ImpactRuleRow[];
};
export type ImpactFixed = ImpactUnavailable | {
  status: "available"; coverage: ImpactCoverage;
  fixes_merged: number; fixes_found_by_fleet: number | null; fixes_refixed: number | null;
  blocking_fixes_closed: number | null;
  found_by_fleet_pct: ImpactFigure; stuck_pct: ImpactFigure;
  mean_seconds_blocked: ImpactFigure; tokens_per_fix: ImpactFigure;
  share_of_signed_off_pct: ImpactFigure; person_time: ImpactUnavailable | Record<string, unknown>;
};
export type ImpactDelivery = ImpactUnavailable | {
  status: "available"; kind: "buckets" | "mean"; coverage: ImpactCoverage;
  items_done: number | null;
  median_bucket?: { status: "available"; value: string } | ImpactUnavailable;
  share_within_24h_pct?: ImpactFigure;
  mean_seconds_created_to_done?: ImpactFigure;
  partial?: boolean;
};
export type ImpactAttention = ImpactUnavailable | {
  status: "available"; coverage: ImpactCoverage;
  decisions_per_100_signed_off: ImpactFigure; mean_seconds_waited: ImpactFigure;
};
export interface ImpactReport {
  range: { from: string; to: string };
  coverage: { deployments_reporting_v2: number; partial: boolean; has_v2: boolean };
  caught_before_merge: ImpactCaught;
  rule_effect: ImpactRuleEffect;
  fixed_without_you: ImpactFixed;
  delivery: ImpactDelivery;
  human_attention: ImpactAttention;
}

/** One piece of a block (GRPH-2840). A null is "not reported", never zero. */
export interface ItemPiece {
  id: string;
  key: string;
  job: string;
  touchpoints: string[];
  state: "done" | "running" | "waiting";
  tier: string | null;
  vendor: string | null;
  model: string | null;
  /** Who made the latest attempt; null when there is none. */
  by: "subagent" | "parent" | null;
  attempts: number;
  tokens_in: number | null;
  tokens_out: number | null;
  /** How many attempts the token sums cover. */
  tokens_reported: number;
  commits: string[];
  /** Why it last came back to the block parent, while it is still there. */
  returned: string | null;
  outcome: string | null;
}

export interface ItemPieces {
  item: string;
  /** Null when the item is not a block; empty when its block record cannot be read. */
  pieces: ItemPiece[] | null;
  counts: Record<ItemPiece["state"], number> | null;
}

/** What one attempt's child was told (GRPH-3731). `recorded: false` is "not recorded". */
export interface AttemptInstruction {
  delegation_id: string;
  recorded: boolean;
  hash: string | null;
  text: string | null;
  skills: Record<string, string | null>;
}

export interface ItemInstructions {
  item: string;
  attempts: AttemptInstruction[];
}

// ---- Flow page (GRPH-2984, P146) -----------------------------------------------------------

export type FlowStageName =
  | "ready" | "starting" | "building" | "waiting_for_review" | "reviewing"
  | "waiting_for_rework" | "blocked" | "waiting_to_merge";

/** The headline. A null is "nothing merged in this period", never a zero. */
export interface FlowHeadline {
  items_merged: number;
  median_hours: number | null;
  p90_hours: number | null;
  no_bounce_share: number | null;
}

export interface FlowCoverage {
  measured: boolean;
  measured_from: string | null;
  reason: "retention" | "log" | "backfill" | null;
  start: string;
  end: string | null;
}

export interface FlowCiPanel {
  measured: boolean;
  reason: string | null;
  runs: number;
  not_measured: number;
  mean_elapsed_seconds: number | null;
  mean_job_runner_wait_seconds: number | null;
  mean_job_running_seconds: number | null;
  overlaps: "review";
  label: string;
  in_total: false;
}

export interface FlowFinding {
  rule: string;
  stage: string;
  title: string;
  hours: number;
  share: number;
  items: string[];
  try: string;
  /** The shipped gban skill to run for this finding. */
  skill: string;
}

export interface FlowItemRow {
  item: string;
  hours: number;
  stages: Partial<Record<FlowStageName, number>>;
}

export interface FlowCompared {
  current: number | null;
  baseline: number | null;
  difference: number | null;
}

export type FlowCompareMode = "previous" | "date" | "release";

export interface FlowComparison {
  mode: FlowCompareMode;
  label: string | null;
  at: string | null;
  baseline: { start: string; end: string; coverage: FlowCoverage; headline: FlowHeadline; item_count: number; total: { hours: number } };
  values: Record<"items_merged" | "median_hours" | "p90_hours" | "no_bounce_share" | "total_hours" | "item_count", FlowCompared>;
}

export interface FlowMergeWaitLeftOut {
  count: number;
  reasons: { reason: string; count: number }[];
  /** At most 20 of them; `count` is all. */
  items: string[];
  sentence: string;
}

export interface FlowPage {
  project_id: string;
  filters: { prd: string | null; line: string | null; kind: string | null };
  start: string;
  end: string;
  coverage: FlowCoverage;
  headline: FlowHeadline;
  item_count: number;
  total: { hours: number };
  stage_bar: { total_hours: number; stages: { stage: FlowStageName; hours: number; share: number | null }[] };
  ci: FlowCiPanel;
  findings: FlowFinding[] | null;
  findings_held: { reason: string; min_items: number; item_count: number } | null;
  /** GRPH-3035: items whose merge wait was left out because their PR could not be read. */
  merge_wait_left_out: FlowMergeWaitLeftOut | null;
  slowest: FlowItemRow[];
  merged: { item: string; ready_to_merged_hours: number; bounced: boolean }[];
  available_filters: { prds: string[]; lines: string[]; kinds: string[] };
  comparison: FlowComparison | null;
}

export interface FlowPageQuery {
  days: number;
  prd?: string;
  line?: string;
  kind?: string;
  compare?: FlowCompareMode;
  /** ISO date: the moment the "before" side ends (date and release). */
  at?: string;
  label?: string;
}

export interface FlowItemTimeline {
  item: string;
  stage_bar: {
    stages: { stage: FlowStageName; started_at: string | null; ended_at: string | null; hours: number | null; open: boolean; derived: boolean }[];
    ready_to_merged_hours: number | null;
    handout_to_merged_hours: number | null;
    measured: boolean;
  };
  ci: {
    overlaps: "review";
    label: string;
    in_total: false;
    measured: boolean;
    reason: string | null;
    runs: { measured: boolean; elapsed_seconds: number | null; jobs: { name: string; runner_wait_seconds: number | null; running_seconds: number | null }[] }[];
  };
}

/** One entry in a project's area list (GRPH-3486). A subject wins over a part of the code. */
export interface ProjectArea {
  name: string;
  kind: "code" | "subject";
  paths: string[];
}

/** How a project repository contributes work (GRPH-3554, P170). `own` is the default: branches
 * stay in the repository and finished work goes nowhere else. */
export type ContributionMethod = "own" | "fork" | "follow" | "shared";

/** What the watcher last reported of a repository's target (GRPH-3556, P170). `unknown` until
 * a watcher reports — never shown as readable. */
export type ContributionTargetState = "unknown" | "readable" | "unreadable";

/** One repository's contribution setting, as `/projects/{id}/contributions` returns it. */
/** GRPH-3504: the review-key level and the last days' counts of reviews by key. */
export interface ReviewKeySetting {
  level: "advise" | "enforce";
  days: number;
  same: number;
  different: number;
  not_recorded: number;
  same_key_drains: { drain: string; reviews: number }[];
}

export interface ContributionSetting {
  repo: string;
  method: ContributionMethod;
  target_repo: string | null;
  target_branch: string | null;
  /** Whether clean updates merge by themselves once tests have passed. */
  auto_merge: boolean;
  /** Paths in this repository never sent to the target. */
  never_sent_paths: string[];
  target_state: ContributionTargetState;
  /** When the watcher last read the target, or null when none has reported. */
  target_checked_at: string | null;
  /** Whether the watcher can open a PR on the target. A separate fact from
   * `target_state`: true and false are answers, and null or absent means nobody
   * has checked. Older servers omit it. Never derived from readability. */
  target_can_open_pr?: boolean | null;
  /** Target branches the watcher/setup saw, busiest first, with merged-PR counts. Optional:
   * an older server or one with no branch report omits it. */
  branches?: ContributionBranchCount[];
  /** The watcher's last look at the target branch (GRPH-3720), or null when nobody has
   * looked yet. A failed look carries its time and a fixed reason, never a number. */
  last_look?: ContributionLastLook | null;
}

/** The watcher's last look at a target branch, as the server stores it (GRPH-3720). */
export interface ContributionLastLook {
  target_repo: string;
  target_branch: string;
  looked_at: string;
  failed: boolean;
  behind: number | null;
  conflict: boolean | null;
  conflict_count: number | null;
  target_commit: string;
  reason: string;
}

/** A target branch and how many PRs merged into it in the last 30 days. */
export interface ContributionBranchCount {
  name: string;
  merged_count: number;
}

/** Whether the target repository has a ticket (GRPH-3565, P170). A second fact on the
 * ticket beside its status: merging here leaves it `done` and `not_sent`. */
export type ContributionState =
  | "not_sent"
  | "proposed"
  | "changes_requested"
  | "accepted"
  | "declined";

/** One finished ticket ready to be sent to a target (GRPH-3565, P170). */
export interface ContributionReadyItem {
  id: string;
  title: string;
  status: string;
  contribution_state: ContributionState;
  prd_id: string | null;
  line_id: string | null;
  repo: string;
}

/** Finished `not_sent` tickets grouped by PRD, line, or neither (GRPH-3565, P170). */
export interface ContributionReadyGroup {
  kind: "prd" | "line" | "none";
  id: string | null;
  title: string;
  items: ContributionReadyItem[];
}

/** The fields a person saves for one repository. */
export interface ContributionWrite {
  repo: string;
  method: ContributionMethod;
  target_repo?: string | null;
  target_branch?: string | null;
  auto_merge?: boolean;
  never_sent_paths?: string[];
}

/** A contribution request's state (GRPH-3566, P170): picked and waiting for the watcher,
 * built with a preview, failed with a plain reason, or opened as a target PR. */
export type ContributionRequestStatus = "requested" | "prepared" | "failed" | "opened";

/** One file changed in a prepared contribution preview. */
export interface ContributionPreviewFile {
  path: string;
  additions: number;
  deletions: number;
}

/** The branch and preview the watcher built for a contribution request. */
export interface ContributionPreview {
  /** Plain-language title, without ticket ids or links to this box. */
  title: string;
  /** Plain-language description, without ticket ids or links to this box. */
  description: string;
  files: ContributionPreviewFile[];
  /** Total changed lines (additions + deletions). */
  size: number;
  branch: string;
  /** The prepared branch's own commit id; Send approves this exact commit. */
  commit: string;
  target_commit: string;
  /** The target repository the watcher really built against. */
  target_repo?: string;
  /** The target branch the watcher really built from (a blank setting resolves here). */
  target_branch: string;
  /** Opaque id of this exact preview (commit, target, title, description, files); Send sends it. */
  preview_id: string;
}

/** A ticket named in a contribution request or preview. */
export interface ContributionTicketRef {
  id: string;
  title: string;
}

/** One contribution request and, once the watcher has run, its preview (GRPH-3566). */
export interface ContributionRequest {
  id: string;
  repo: string;
  status: ContributionRequestStatus;
  target_repo: string | null;
  target_branch: string | null;
  /** Present once prepared: the opaque id of the exact preview; Send sends it back. */
  preview_id?: string;
  items: (ContributionTicketRef & { description?: string })[];
  /** Picked tickets that depend on tickets not picked; named in the preview. */
  dependencies: ContributionTicketRef[];
  preview: ContributionPreview | null;
  /** Plain reason the watcher could not prepare the branch, when status is `failed`. */
  failure_reason?: string;
  /** Plain reason the watcher could not open the approved preview's target PR. */
  opening_problem?: string;
  /** Exact file versions in the preview, retained after the target PR opens. */
  file_versions: Record<string, string>;
  /** The preview snapshot a signed-in person sent (GRPH-3567), when one was sent. */
  approval?: ContributionApproval | null;
  /** True when the stored Send is for this exact preview and target. */
  approved?: boolean;
  /** Plain words when the setting's target changed after this preview was made. */
  target_problem?: string;
  pr_number?: number | null;
  pr_url?: string | null;
  opened_at?: string | null;
  created_at: string | null;
  prepared_at: string | null;
}

/** The exact preview and target a person sent (GRPH-3567). */
export interface ContributionApproval {
  by: string | null;
  at: string;
  branch: string;
  commit: string;
  target_commit: string;
  title: string;
  description: string;
  target_repo: string;
  target_branch: string;
  preview_id?: string;
}

/** Release story (GRPH-3767): one card per ticket, from `release-story.json`. */
export type StoryGroup = "New" | "Better" | "Fixed" | "Under the hood";
export type PictureTemplate =
  | "before_after_bars" | "before_after_screens" | "steps"
  | "allowed_refused" | "list_with_states" | "page_outline";
export interface StoryCard {
  ticket: string;
  group: StoryGroup;
  title: string;
  what_changed: string;
  how_it_helps: string;
  prd: string | null;
  model: string | null;
  send_backs: number;
  large: boolean;
  order: number;
  picture: { template: PictureTemplate; values: Record<string, unknown> } | null;
  try_it: string | null;
  sources: { claim: string; kind: string; ref: string }[];
}
export interface ReleaseStory {
  format_version: number;
  release: string;
  totals: { tickets: number; by_group: Record<StoryGroup, number> };
  cards: StoryCard[];
}
/** `none`: no usable story, show the grouped notes. `linked`: this server holds the tickets. */
export type ReleaseStoryResponse =
  | { state: "none"; tag: string }
  | { state: "present"; tag: string; story: ReleaseStory; linked: boolean };
