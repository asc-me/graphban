import type { ArbiterKeyRow, ArbiterSetting, ArbiterStatus, HarnessRecommendations, HarnessReport, ShardClass, LinkOversight, PrdRenumberNotice, CitedBy, CitedByState, AuditExportFormat, ProjectArea, ContributionReadyGroup, ContributionRequest, ContributionSetting, ContributionWrite, ReviewKeySetting } from "@/lib/types";
import type { Machine, Session, ConnectedRepos, HarnessOffer, HarnessTestResult, InstancePosture, Credential, CredentialIn, DeciderRoleView, TierScorerView, Onboarding, OnboardingMark, ProjectSetup, SetupConfirm, WaitingOnYou, FleetOverview, FleetPolicy, FleetPresence, FleetProfile, FleetProfileRead, FleetTierMap, LiveBoard, LiveFeed, LiveRooms, LiveStages, RunsFilter, RunsReport, RunDetail, ModelLoads, OrgOverview, ReindexStatus, ScopeDefaults, ScopeDefaultCredential, ShellCounts, CountsInclude } from "@/lib/types";
/**
 * Typed fetch client. Access token is kept in memory; the refresh token lives in
 * localStorage so a reload can silently re-auth. On a 401 the client attempts one
 * refresh, then retries the original request.
 */
import type {
  AdminActivity,
  CodeAnalysis,
  Deployment,
  Team,
  Galaxy,
  OrgProjectAccess,
  TriageRow,
  AlertsFeed,
  PushStatus,
  WatcherOptIn,
  WatcherRow,
  TriageFeed,
  DrainNote,
  AdminInvite,
  AdminOrg,
  AdminUser,
  AiProvider,
  ApiKey,
  ApiKeyCreated,
  AppConfig,
  AuditCoverage,
  ChatResponse,
  CloseReport,
  PrdCompleteness,
  EvidenceRollup,
  OrgRequest,
  PrototypeEmitOut,
  PrototypeVerdictOut,
  ProviderConfigUpdate,
  CodeAnswer,
  CodeForRefRow,
  CodeHit,
  CodeMap,
  CodeNeighbors,
  CodeRef,
  DashboardData,
  GraphLink,
  GitopsPatch,
  GitopsView,
  LogExportPatch,
  LogExportSampleResponse,
  LogExportTestResult,
  LogExportView,
  BoxHealth,
  UpdateCheck,
  ReleaseStoryResponse,
  RulePackAvailable,
  RulePackOffer,
  RulePackStatus,
  UpdateProgress,
  AutoUpdatePatch,
  AutoUpdateStatus,
  UsageAggregate,
  Invite,
  InvitePreview,
  Item,
  ItemDetail,
  ItemCreateBody,
  MaintenanceLine,
  UnscopedFixes,
  EventPage,
  EventsQuery,
  GrillMessage,
  LessonDetail,
  LessonFilters,
  LessonList,
  GrillState,
  IntentDiff,
  McpToolInfo,
  Org,
  MyInvite,
  OrgMember,
  ShardCluster,
  Member,
  PlatformConfig,
  StackHealth,
  StackInventory,
  RecommendedRules,
  RuleSuggestion,
  RefusalCoverage,
  RulesFlow,
  RuleProfiles,
  RuleProfileDrift,
  RuleProfileUpdates,
  RuleProfileApplyWrite,
  RuleProfileApplyOut,
  PathCounts,
  RuleToggle,
  SerialisationPreview,
  RuleEffect,
  RuleToggles,
  RuleToggleBatchOut,
  RuleToggleBatchWrite,
  RuleToggleWrite,
  UnmappedRefusals,
  StackTopology,
  Prd,
  PrdCoverage,
  PrdEval,
  PrdLinkedRequest,
  PrdRequestSuggestions,
  PrdStatus,
  PrdSummary,
  PrdVersion,
  Project,
  ProjectPattern,
  ProjectSummary,
  RequestComment,
  RequestItem,
  RoadmapLanes,
  RoadmapPhase,
  ApplyRecommendationResult,
  CandidateJudge,
  JudgeStatus,
  MemoryQueueCount,
  MemoryQueueKey,
  StaleShardRow,
  ScoredCandidate,
  AssistantThread,
  AssistantThreadDetail,
  AssistantProvider,
  ProposedAction,
  Shard,
  ShardHit,
  Status,
  CloudProjectsResult,
  LinkPollResult,
  LinkStartResult,
  ProjectPushResult,
  ProjectSyncResult,
  SyncBudget,
  SyncBundle,
  SyncOrgOverview,
  SyncStatus,
  User,
  ProfilePatch,
  HandleCheck,
} from "./types";

/** `services/registration.py:status` — what Settings → This box → Registration shows. */
export type RegistrationStatus = {
  pending: number;
  sent: number;
  failed_count: number;
  /** The newest error on a row still pending; "" when nothing pending has failed an attempt. */
  last_error: string;
  last_error_attempts: number;
  next_attempt_at: string | null;
  failed: { id: number; event: string; date: string; reason: string }[];
};

const REFRESH_KEY = "al_refresh";

let accessToken: string | null = null;

/**
 * There is deliberately no ambient project here (PRD-21 D1.1).
 *
 * A module-level active-project id synced from a `useEffect` was safe only while the
 * switcher was the sole thing that moved the project: a render always separated the
 * change from the user's next action. Putting the project in the URL destroys that —
 * the route changes synchronously on a deep link and on back/forward, while the effect
 * fires one render later, so a request issued in that window targets the *previous*
 * project. `github/connect` is the worst case: it wires an integration into the wrong
 * project's config, and for a user who belongs to two orgs the server has nothing to
 * reject, because they can read both.
 *
 * So every project-scoped write takes the id as its first argument and is uncallable
 * without one. The route is the only source; nothing caches it.
 */
function projectQuery(projectId: string): string {
  return `?project_id=${encodeURIComponent(projectId)}`;
}

/**
 * Merge the route's project into a write body, and refuse a disagreement.
 *
 * Overwriting a caller-supplied `project_id` silently would relocate the exact bug this
 * decision deletes — a wrong-project write, one layer down and harder to see. So a body
 * that names a different project throws in development and is corrected in production:
 * the route wins either way, but in development somebody finds out.
 */
function withProject<T extends object>(projectId: string, body: T) {
  const stated = (body as { project_id?: string }).project_id;
  if (import.meta.env.DEV && stated && stated !== projectId) {
    throw new Error(
      `project mismatch: body says ${stated}, route says ${projectId}. ` +
        "The route is the only source of the active project (PRD-21 D1.1).",
    );
  }
  return { ...body, project_id: projectId };
}

export function setRefreshToken(t: string | null) {
  if (t) localStorage.setItem(REFRESH_KEY, t);
  else localStorage.removeItem(REFRESH_KEY);
}
export function getRefreshToken(): string | null {
  return localStorage.getItem(REFRESH_KEY);
}
export function setAccessToken(t: string | null) {
  accessToken = t;
}
export function hasSession(): boolean {
  return !!accessToken || !!getRefreshToken();
}

/** GET /me/push. `subscription_origins` (the origins this user has push subscriptions at) is read when present. */
export type PushStatusWithOrigins = PushStatus & { subscription_origins?: string[] };
/** GRPH-3110: one arbiter try on a question, as the ruling-wanted watcher recorded it. */
export interface ArbiterTry {
  n: number;
  question_version: string;
  model: string;
  asker_model: string;
  same_model: boolean;
  ended: string;
  recommended: boolean;
  detail: string;
  at: string;
}
/** GRPH-3110: the project's arbiter switch (off by default) and, while on, the questions it is started for. */
export interface ArbiterState {
  project_id: string;
  on: boolean;
  /** GRPH-3424: follow the server, or this project's own on or off. Absent on an older server. */
  mode?: "follow" | "on" | "off";
  /** Only a signed-in project owner or admin may turn it on or off. */
  can_change: boolean;
  /** GRPH-3200: "Look up industry standards" — the arbiter may web-search. Off by default; absent on an older server. */
  standards?: boolean;
  max_tries: number;
  wanted: { id: string; question_version: string; tries: ArbiterTry[]; asker_model: string }[];
}
/** GRPH-3112: what was done with the arbiter's recommendations on one kind of question. Counts only.
 * `agreement` is accepted / (accepted + answered_differently); passed_on is in neither; null with no such answers. */
export interface RulingOutcomes {
  accepted: number;
  answered_differently: number;
  passed_on: number;
  agreement: number | null;
}
export interface RulingKindSummary extends RulingOutcomes {
  kind: string;
  recommendations: number;
  declined: number;
  open: number;
  out_of_date: number;
  not_recorded: number;
  /** Median seconds from the question's creation to its answer; null with none answered. */
  middle_seconds: number | null;
  /** Those the person answered before seeing the recommendation (also in the totals). */
  answer_first: RulingOutcomes;
  /** GRPH-3200: the same outcomes split by whether the arbiter searched for industry standards. Absent on an older server. */
  searched?: RulingOutcomes;
  not_searched?: RulingOutcomes;
}
export interface RulingsSummary {
  project_id: string;
  kinds: RulingKindSummary[];
  decides_nothing: string;
}
export interface HttpsName { name: string; source: string; origin: string }
export interface HttpsCustom {
  kind: "upload" | "letsencrypt"; state: "active" | "expiring-soon" | "expired" | "pending" | "failed";
  box_address: string; subject: string; not_after: string | null; warnings: string[];
  reason: string; redirect_on: boolean;
}
export interface HttpsRefusal { code: string; message: string }
export interface HttpsStatus {
  custom?: HttpsCustom | null;
  tier: string; ready: boolean; names: HttpsName[]; outside_constraints: string[];
  max_names: number; covered_names: string[]; leaf_not_after: string | null;
  ca_not_after: string | null; ca_certificate_path: string;
  https_port?: number; https_url?: string | null;
  signin?: McpSignin;
}
/** The one address MCP clients sign in at (GRPH-3068, P148). `address` is null when sign-in is
 *  off, and `reason` then says why. `chosen` is "" while the box's reported address is used. */
export interface McpSignin {
  enabled: boolean; address: string | null; chosen: string; reported: string | null;
  reason: string; mcp_url: string | null; metadata_url: string | null;
}

/** The org's GitHub App (GRPH-2631). `unknown` is "GitHub could not be asked", which is a
 *  different answer from `not_installed` — GitHub saying the App is not on that repository. */
export type GitHubAppReach =
  | "reachable" | "not_installed" | "unknown" | "no_repository" | "not_github";
export interface GitHubAppProject {
  project_id: string; name: string; tag: string; repository: string;
  state: GitHubAppReach; installation_id: string; detail: string;
}
export interface GitHubAppSummary {
  app_id: string; slug: string; name: string; owner: string; html_url: string;
  key_set: boolean; key_fingerprint: string; key_updated_at: string | null; install_url: string;
}
export interface GitHubAppView {
  state: "not_connected" | "pending" | "connected";
  permissions: Record<string, string>;
  app: GitHubAppSummary | null;
  manifest: { org: string; expires_at: string } | null;
  projects: GitHubAppProject[];
  reach_checked_at: string | null;
  reach_problem: string;
}
/** One installation on this box (GRPH-P136 "The installation"). `supported` is worked out
 *  from the box's known list when the row is shown, never stored. An unsupported row is
 *  `read_only` and carries `unsupported_label`: the box shows it, and never mints, calls or
 *  saves for it (GRPH-2848). */
/** A tracker grant (GRPH-2879) also names the Linear team whose issues reach the project. */
export interface InstallationGrant {
  project_id: string; repo_url: string; reach: string; team_id?: string; team_name?: string;
}
export interface InstallationView {
  id: string; shelf: string; connector: string; supported: boolean; read_only: boolean;
  unsupported_label: string | null; account_label: string; permissions: string[];
  key_fingerprint: string | null; holder: string; holder_deployment_id: string | null;
  local_copy: boolean; holders: string[]; grants: InstallationGrant[]; base_hash: string | null;
  token_stop: { reason: string; detail: string; at: string | null } | null;
  /** GitLab rows on the installations page only (GRPH-2859): the service account's token as
   *  the page shows it — never the token. `null` when this box holds no token for the row. */
  gitlab?: GitLabAccountView | null;
  /** `linear_link`: the existing Linear OAuth link shown on the tracker shelf (GRPH-2879).
   *  Derived on read — never saved, published or transferred from this page. */
  derived?: string;
  /** A `linear` row whose token another deployment holds (GRPH-2882): read-only here, names
   *  that deployment, and `actions` is empty — this deployment makes no Linear call for it. */
  held_elsewhere?: { reason: string; deployment_id: string; detail: string } | null;
  actions?: string[];
}
export interface GitLabAccountView {
  base_url: string; group: string; account_username: string; token_fingerprint: string;
  /** `null`: GitLab named no expiry for the token. */
  token_expires_at: string | null; token_expired: boolean;
  /** Project tokens this box handed out and has not yet seen revoked at GitLab. */
  minted_tokens_outstanding: number;
  /** Of those, the ones past their window whose revocation GitLab has not accepted: each is
   *  still live at GitLab until GitLab's own expiry, the next midnight UTC. */
  minted_revocations_failed: number;
  /** Reach per granted project, GitLab's answer (GRPH-2863). `reason` is null when
   *  `reachable`; an `unreachable` project says why, never an empty pipeline list. */
  projects?: { project_id: string; repo_url: string; reach: string; reason: string | null }[];
}
/** POST /api/settings/installations/{id}/gitlab/rotate. Rotation names the current token by
 *  its fingerprint; without `token`, GitLab rotates the stored token itself. */
export interface GitLabRotateBody { current_fingerprint: string; token?: string }
/** POST /api/settings/installations/gitlab — the box-held GitLab consent (GRPH-2861). The
 *  group, the projects and the token are all mandatory; GitLab checks the token's kind and
 *  the service account's membership of each project before anything is saved. */
export interface GitLabConsentBody {
  group: string;
  projects: { project_id: string; repo_url: string }[];
  token: string;
  base_url?: string;
  account_label?: string;
}
/** `catalog.state` is `unknown` until a pull succeeds and after one fails; the cached rows are
 *  still listed then, so an empty shelf under `unknown` is not "nothing installed". */
/** POST /api/settings/installations/origin-app. `private_key` is sent once and never read back. */
export interface OriginAppInstallBody {
  app_id: string; origin_installation_id: string; private_key: string; account_label?: string;
}
export interface InstallationsPage {
  catalog: { state: "known" | "unknown"; reason: string | null; revision: number | null;
             pulled_at: string | null; failed_at: string | null };
  shelves: Record<string, InstallationView[]>;
  other: InstallationView[];
}
export interface GitHubAppManifest {
  url: string; manifest: Record<string, unknown>; state: string;
  redirect_url: string; expires_at: string;
}

class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

/**
 * The one-line reason for a failed response. A JSON body passes through untouched (callers parse
 * it); anything else (an nginx 502 page, a proxy's HTML) is never shown as markup.
 */
export function errorDetail(status: number, body: string): string {
  const t = body.trim();
  if (t.startsWith("{") || t.startsWith("[")) return body;
  if (!t || /^\s*<|<\/?[a-z][^>]*>/i.test(t)) {
    return status >= 502 && status <= 504
      ? `the API is unreachable (${status} from the proxy)`
      : `the API returned an unreadable ${status} response`;
  }
  return t.split("\n")[0].slice(0, 200);
}

/** The registry rule a refused request names (`rule_id` in the JSON body), or null. */
export function refusalRule(e: unknown): string | null {
  try {
    const body = JSON.parse(e instanceof Error ? e.message : "") as { rule_id?: unknown };
    return typeof body.rule_id === "string" ? body.rule_id : null;
  } catch {
    return null;
  }
}

const SIGNIN_ENDED_KEY = "al_signin_ended";

/** Why the last browser sign-in ended, and the page the person was on (GRPH-P167). Set when
 *  a refresh is refused for maximum age; read once by the sign-in page. */
export function takeSignInEnded(): { reason: "max_age"; path: string } | null {
  const raw = sessionStorage.getItem(SIGNIN_ENDED_KEY);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}
export function clearSignInEnded() {
  sessionStorage.removeItem(SIGNIN_ENDED_KEY);
}

async function refresh(): Promise<boolean> {
  const rt = getRefreshToken();
  if (!rt) return false;
  const res = await fetch("/api/auth/refresh", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: rt, client: "browser" }),
  });
  if (!res.ok) {
    if (res.status === 401 && (await res.clone().text().catch(() => "")).includes("session max_age")) {
      sessionStorage.setItem(
        SIGNIN_ENDED_KEY,
        JSON.stringify({ reason: "max_age", path: window.location.pathname + window.location.search }),
      );
    }
    setRefreshToken(null);
    accessToken = null;
    return false;
  }
  const data = await res.json();
  accessToken = data.access_token;
  setRefreshToken(data.refresh_token);
  return true;
}

async function request<T>(path: string, opts: RequestInit = {}, retry = true): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(opts.headers as Record<string, string>),
  };
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;

  const res = await fetch(`/api${path}`, { ...opts, headers });

  if (res.status === 401 && retry && (await refresh())) {
    return request<T>(path, opts, false);
  }
  if (!res.ok) {
    const detail = errorDetail(res.status, await res.text().catch(() => res.statusText));
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return res.json();
}

/**
 * The Activity view's query string (PRD-47 S10).
 *
 * `undefined` and `null` omit a param; `""` sends it empty. That distinction IS the
 * contract for `target_type`: most MCP writes record no target type, so an empty value
 * selects those rows and only an absent one means "no object filter".
 */
function eventsQuery(q: EventsQuery): string {
  const p = new URLSearchParams();
  const put = (key: string, value: string | number | null | undefined) => {
    if (value === undefined || value === null) return;
    p.set(key, String(value));
  };
  put("project_id", q.projectId);
  put("limit", q.limit ?? 100);
  put("offset", q.offset);
  put("action", q.action);
  put("lens", q.lens);
  put("actor", q.actor);
  put("surface", q.surface);
  put("target_type", q.targetType);
  put("target_id", q.targetId);
  put("bucket", q.bucket);
  put("range", q.range);
  return p.toString();
}

async function requestText(path: string, retry = true): Promise<string> {
  const headers: Record<string, string> = {};
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const res = await fetch(`/api${path}`, { headers });
  if (res.status === 401 && retry && (await refresh())) {
    return requestText(path, false);
  }
  if (!res.ok) {
    const detail = errorDetail(res.status, await res.text().catch(() => res.statusText));
    throw new ApiError(res.status, detail);
  }
  return res.text();
}

/** One row of POST /documents/citations/resolve. `unresolved` is a finished check. */
export interface DiagramCitation {
  token: string;
  status: "resolved" | "unresolved";
  reason: string;
  /** Present when the cited document is a system-spec idea (GRPH-3257). */
  label?: string;
  /** Present on a resolved `@spec:` token: the locked version's document id and its project's tag (GRPH-3264). */
  spec?: { id: string; project: string };
}

/** The whole document's citations, in the order sent. Empty means the document had none. */
export interface DiagramCitationBatch {
  citations: DiagramCitation[];
}

/** GRPH-1529: what `POST /items/{id}/answer` says about who answered and whether a drain is live. */
export interface AnswerWaitResult {
  answered_by?: string;
  quote?: string | null;
  drain?: DrainNote;
}

/** Body of POST /items/{id}/owner-close. `kind` omitted (or "merged") records the merge;
 * "verified" records the revision checked, a required note and an optional url (GRPH-1909). */
export interface OwnerCloseBody {
  commit: string;
  pr_url?: string;
  kind?: "merged" | "verified";
  note?: string;
  url?: string;
}

/** A project-link row (GRPH-2575/2576). Null creator fields are unused identities, not "unknown". */
export interface ProjectLink {
  id: string;
  from_project_id: string;
  to_project_id: string;
  created_by_agent_id: string | null;
  created_by_key_id: string | null;
  created_by_user_id: string | null;
  created_at: string | null;
  removed_at: string | null;
  removed_by_agent_id: string | null;
  removed_by_key_id: string | null;
  removed_by_user_id: string | null;
  rule_spec_ids: string[];
  contract_spec_ids: string[];
  /** `open` while filing works, or the sentence that the link is gone or waiting for the owner. */
  filing: string;
  /** `live`, `requested` (waiting for the linked project's owner) or `declined` (GRPH-3496). */
  consent?: "live" | "requested" | "declined";
  agreed_by_user_id?: string | null;
  from_agreed_by_user_id?: string | null;
  /** Projects whose owner has yet to agree; a link is live once an owner of each has (GRPH-3740). */
  waiting_for_project_ids?: string[];
  /** Live with no recorded agreement: made before owners were asked (GRPH-3497). */
  made_before_owners_asked?: boolean;
  /** What the from project's agents may do in the to project, and the other way (GRPH-3667). */
  forward_actions?: string[];
  back_actions?: string[];
  agree_contract?: boolean;
}

/** What a link is asked for with (GRPH-3667): a list for each direction and the contract choice. */
export interface ProjectLinkAsk {
  forward_actions?: string[];
  back_actions?: string[];
  agree_contract?: boolean;
}

/** GET /projects/{id}/links adds which end this project is. */
export interface ProjectLinkView extends ProjectLink {
  /** `out` when this project is the source; `in` when it is the target. */
  direction: "out" | "in";
  /** True only for a signed-in owner of this project when the link waits on this project's owner. */
  can_answer?: boolean;
  /** What the signed-in person may turn on or off, per direction (GRPH-3666). */
  actions?: LinkActionState;
}

/** One side of the link's page (GRPH-3678). */
export interface LinkPageEnd { id: string; name: string; tag: string; accent: string }
export interface LinkPageTurn {
  id: number; round: number; side: "from" | "to" | "person"; verb: string; text: string; reason: string; at: string | null;
}
export interface LinkPageClause {
  id: number; position: number; text: string; state: "open" | "agreed" | "needs_person" | "dropped";
  accepted_by: string[]; turns: LinkPageTurn[];
  /** The link action this clause needs, when the agents stopped because it is off. */
  needed_action?: string | null;
}
export interface LinkPageAgent {
  side: "from" | "to"; project_id: string; model: string; machine: string; doing: string; its_turn: boolean;
}
export type LinkPageState =
  | "waiting_for_owner" | "nothing_to_agree" | "negotiating" | "needs_person" | "no_model" | "no_machine"
  | "out_of_quota" | "signed_out" | "ready_to_sign" | "in_force" | "linked_no_contract" | "removed" | "declined";
/** GET /project-links/{id}: everything the link's page shows. */
export interface LinkPage {
  link: ProjectLink;
  state: LinkPageState;
  now: string;
  from_project: LinkPageEnd;
  to_project: LinkPageEnd;
  steps: { key: string; label: string; done: boolean; current: boolean }[];
  asked: { forward_actions: string[]; back_actions: string[]; agree_contract: boolean };
  negotiation: { id: string; state: string; turn_side: "from" | "to" | null; rounds: number; send_back_note: string } | null;
  agents: LinkPageAgent[];
  clauses: LinkPageClause[];
  clauses_agreed: number;
  signatures: { project_id: string; signed_at: string; by: string }[];
  not_running: { reason: string; text: string; resume_at: string | null } | null;
  contract: { id: string; version: number | string; signed: boolean } | null;
  setup_machine: boolean;
}

/** GET /project-links/{id}/negotiation: the text to sign and what changed since a signer last saw it (GRPH-3679). */
export interface LinkNegotiationRead {
  id: string; link_id: string; state: string; send_back_note: string;
  clauses: { id: number; position: number; text: string; state: string }[];
  contract_hash: string;
  signatures: { project_id: string; user_id: string; signed_at: string; contract_hash: string }[];
  needs_signature_from: string[];
  changed_since_signed: {
    user_id: string; project_id: string; signed_at: string; cleared_reason: string | null;
    changes: { added?: string[]; removed?: string[]; reworded?: { was: string; now: string }[] } | null;
  }[];
}
export interface LinkAnswerBody {
  clause_id?: number | null; option?: string; text?: string;
  turn_on?: { direction: "forward" | "back"; action: string };
}
export interface LinkAnswerResult { settled: boolean; picks: { user_id: string; user: string; chosen_side: "from" | "to" }[] }
export interface LinkActionRow {
  action: string; words: string; on: boolean; can_turn_on: boolean; can_turn_off: boolean; held_off_by_rule: string | null;
}
export type LinkActionState = { forward: LinkActionRow[]; back: LinkActionRow[] };

/** The three things an upstream report can be about (GRPH-P87). */
export type UpstreamComponent = "grph" | "gbc" | "gbr";

export const api = {
  async login(email: string, password: string): Promise<User> {
    const data = await request<{ access_token: string; refresh_token: string }>(
      "/auth/login",
      { method: "POST", body: JSON.stringify({ email, password }) },
      false,
    );
    accessToken = data.access_token;
    setRefreshToken(data.refresh_token);
    return this.me();
  },
  async register(
    name: string,
    email: string,
    handle: string,
    password: string,
    acceptLicense: boolean,
    inviteToken?: string,
    productUpdates = false,
  ): Promise<User> {
    const data = await request<{ access_token: string; refresh_token: string }>(
      "/auth/register",
      {
        method: "POST",
        body: JSON.stringify({
          name,
          email,
          handle,
          password,
          invite_token: inviteToken ?? null,
          // The server refuses a sign-up without it (422, GRPH-2107); the box is not the gate.
          accept_license: acceptLicense,
          // Ascme Labs product-update emails (GRPH-2109): an unchecked box unless ticked.
          product_updates: productUpdates,
        }),
      },
      false,
    );
    accessToken = data.access_token;
    setRefreshToken(data.refresh_token);
    return this.me();
  },
  async logout() {
    // Best-effort server-side revocation (AL-59): bumps token_version and revokes every
    // session row (GRPH-P137), so no refresh token outlives the logout. Clear locally
    // regardless.
    try {
      await request<void>("/auth/logout", { method: "POST" }, false);
    } catch {
      /* already expired / offline — local clear below is what matters for the UI */
    }
    accessToken = null;
    setRefreshToken(null);
  },
  // ---- `gban login --pair` (GRPH-1366) ----
  /** Approve the code the CLI printed. Binds it to THIS session's user. */
  approveCliPair: (userCode: string) =>
    request<void>("/cli/pair/approve", { method: "POST", body: JSON.stringify({ user_code: userCode }) }),

  // ---- forgotten password (GRPH-359 / GRPH-570) ----
  //
  // The request endpoint answers 202 with one sentence whether or not the address is
  // registered, DELIBERATELY — it must not be usable to discover who has an account here.
  // So this returns nothing: there is no answer to branch on, and a caller that tried would
  // be reintroducing the oracle the API refuses to be.
  async requestPasswordReset(email: string): Promise<{ email_configured?: boolean }> {
    return await request<{ detail: string; email_configured?: boolean }>(
      "/auth/password-reset",
      { method: "POST", body: JSON.stringify({ email }) },
      false,   // no refresh-retry: there is no session to refresh, that is why we are here
    );
  },
  async confirmPasswordReset(token: string, newPassword: string): Promise<User> {
    // Same reasoning as changePassword: the server revokes every session and hands back a
    // fresh pair, so storing it is what makes the user land SIGNED IN rather than at a login
    // form they have just proved they can get past.
    const data = await request<{ access_token: string; refresh_token: string }>(
      "/auth/password-reset/confirm",
      { method: "POST", body: JSON.stringify({ token, new_password: newPassword }) },
      false,   // no refresh-retry; a 400 here means the link is spent or expired
    );
    accessToken = data.access_token;
    setRefreshToken(data.refresh_token);
    return request<User>("/auth/me");
  },
  async changePassword(currentPassword: string, newPassword: string): Promise<void> {
    // The server revokes EVERY session on a password change, including this one, so it
    // hands back a fresh pair. Storing it is what stops a successful change reading as an
    // instant logout — without this the next request 401s and the user is bounced to the
    // login page wondering whether the change even took.
    const data = await request<{ access_token: string; refresh_token: string }>(
      "/auth/me/password",
      {
        method: "POST",
        body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
      },
    );
    accessToken = data.access_token;
    setRefreshToken(data.refresh_token);
  },
  // Fleet (PRD-17 D5). One read for the whole view: a roster that arrives before the review
  // queue would show an idle reviewer beside work it could already be taking.
  fleet: (projectId?: string) =>
    request<FleetOverview>(`/fleet${projectId ? `?project_id=${projectId}` : ""}`),
  // GRPH-1229: one page of the offline agents the roster folded into a count.
  fleetCollapsed: (projectId: string, offset = 0, limit = 100, kind?: "quiet" | "orphaned") =>
    request<{ total: number; offset: number; limit: number; agents: FleetOverview["agents"] }>(
      `/fleet/agents/collapsed?project_id=${encodeURIComponent(projectId)}&offset=${offset}&limit=${limit}${kind ? `&kind=${kind}` : ""}`),
  // Presence on the graph (PRD-20 D4). Separate from `fleet` on purpose: the roster is a
  // page, this is polled by whichever graph view is open, and merging them would make every
  // Fleet render pay for node resolution it does not use.
  fleetPresence: (projectId?: string) =>
    request<FleetPresence>(`/fleet/presence${projectId ? `?project_id=${projectId}` : ""}`),
  // PRD-37: harness preferences (the caller's own) and the project's fleet policy. The server
  // stores and serves; the supervisor resolves — nothing here picks a harness.
  fleetProfile: (projectId?: string) =>
    request<FleetProfileRead>(`/fleet/profile${projectId ? `?project_id=${projectId}` : ""}`),
  saveFleetProfile: (body: { project_id: string | null; defaults: string[];
                             weights: Partial<Record<string, number>>; excludes: string[];
                             budget_tokens?: number | null;
                             mix?: Record<string, number> | null;
                             ladder?: string[] | null }) =>
    request<FleetProfile>("/fleet/profile", { method: "PUT", body: JSON.stringify(body) }),
  clearFleetProfile: (projectId?: string | null) =>
    request<{ cleared: boolean }>(`/fleet/profile${projectId ? `?project_id=${projectId}` : ""}`,
                                  { method: "DELETE" }),
  fleetPolicy: (projectId: string) =>
    request<{ project_id: string; policy: FleetPolicy | null; writable?: boolean }>(`/fleet/policy?project_id=${encodeURIComponent(projectId)}`),
  saveFleetPolicy: (body: { project_id: string } & FleetPolicy) =>
    request<{ project_id: string; policy: FleetPolicy | null }>(
      "/fleet/policy", { method: "PUT", body: JSON.stringify(body) }),
  // GRPH-1003: which model each harness runs at each tier, per deployment. Read separately
  // from `fleet` on purpose — `fleet` is polled every 15s and a poll landing under an
  // unsaved edit is the moment an operator loses what they typed. `model: null` (or "")
  // clears that ONE cell's override, which falls back to the packaged matrix, not to blank.
  fleetTierMap: (projectId?: string) =>
    request<FleetTierMap>(`/fleet/tier-map${projectId ? `?project_id=${projectId}` : ""}`),
  saveFleetTierMap: (body: { project_id: string;
                             cells: { harness: string; tier: string; model: string | null }[] }) =>
    request<FleetTierMap>("/fleet/tier-map", { method: "PUT", body: JSON.stringify(body) }),
  /** Clears EVERY override for the project. Returns the map it produced, so the caller does
   *  not have to re-read to learn what the packaged fallbacks are. */
  clearFleetTierMap: (projectId?: string) =>
    request<FleetTierMap>(`/fleet/tier-map${projectId ? `?project_id=${projectId}` : ""}`,
                          { method: "DELETE" }),
  liveFeed: (projectId: string, agentId: string, limit = 50) => {
    const q = new URLSearchParams({ project_id: projectId, limit: String(limit) });
    return request<LiveFeed>(`/live/${encodeURIComponent(agentId)}/feed?${q.toString()}`);
  },
  liveProjectFeed: (projectId: string, limit = 50) => {
    const q = new URLSearchParams({ project_id: projectId, limit: String(limit) });
    return request<LiveFeed>(`/live/feed?${q.toString()}`);
  },
  runs: (projectId: string, f: RunsFilter = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (f.outcome) q.set("outcome", f.outcome);
    if (f.scope) q.set("scope", f.scope);
    if (f.machine) q.set("machine", f.machine);
    return request<RunsReport>(`/runs?${q.toString()}`);
  },
  runDetail: (projectId: string, runId: string) =>
    request<RunDetail>(`/runs/${encodeURIComponent(runId)}?project_id=${encodeURIComponent(projectId)}`),
  live: (projectId: string, user?: string | null) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (user) q.set("user", user);
    return request<LiveBoard>(`/live?${q.toString()}`);
  },
  liveRooms: (projectId: string) =>
    request<LiveRooms>(`/live/rooms?${new URLSearchParams({ project_id: projectId }).toString()}`),
  liveStages: (projectId: string) =>
    request<LiveStages>(`/live/stages?${new URLSearchParams({ project_id: projectId }).toString()}`),
  mintFleetKey: (body: { project_id: string; role: string; wave: string; label?: string }) =>
    request<{ id: string; plaintext: string; role: string; wave: string; prefix: string }>(
      "/fleet/keys", { method: "POST", body: JSON.stringify(body) }),
  issueSeats: (body: { project_id: string; roles: string[]; wave?: string }) =>
    request<{ wave: string; seats: { id: string; role: string; code: string; expires_at: string }[] }>(
      "/fleet/seats", { method: "POST", body: JSON.stringify(body) }),
  revokeUnusedSeats: (projectId: string, wave?: string) =>
    request<{ revoked: number }>("/fleet/seats/revoke-unused",
      { method: "POST", body: JSON.stringify({ project_id: projectId, wave }) }),
  setAgentRole: (agentId: string, role: string, reason = "") =>
    request<{ agent_id: string; active_role: string; takes_effect: string }>(
      `/fleet/agents/${encodeURIComponent(agentId)}/role`,
      { method: "PUT", body: JSON.stringify({ role, reason }) },
    ),
  dismissAgent: (agentId: string, undo = false) =>
    request<{ id: string; dismissed: boolean }>(`/fleet/agents/${agentId}/dismiss`,
      { method: "POST", body: JSON.stringify({ undo }) }),
  revokeExpiredKeys: (projectId: string) =>
    request<{ revoked: number }>("/fleet/keys/revoke-expired",
      { method: "POST", body: JSON.stringify({ project_id: projectId }) }),
  revokeKey: (keyId: string) =>
    request<unknown>(`/api-keys/${keyId}`, { method: "DELETE" }),
  reissueSeat: (seatId: string) =>
    request<{ id: string; role: string; code: string; reissued_from: string }>(
      `/fleet/seats/${seatId}/reissue`, { method: "POST" }),
  endWavePreview: (projectId: string, wave: string) =>
    request<{ keys: number; seats: number; agents: number; leases: number; reservations: number }>(
      `/fleet/end-wave?project_id=${projectId}&wave=${wave}`),
  endWave: (projectId: string, wave: string) =>
    request<{ keys_revoked: number; leases_released: number; reservations_released: number }>(
      "/fleet/end-wave", { method: "POST", body: JSON.stringify({ project_id: projectId, wave }) }),
  me: () => request<User>("/auth/me"),
  /** Agree to the license version that ships now (GRPH-2107). Returns the updated user. */
  acceptLicense: () => request<User>("/auth/me/license", { method: "POST" }),
  /** Every pending PRD-link request and open pair thread in the org (GRPH-P104 S5). */
  linkOversight: (orgId: string) =>
    request<LinkOversight>(`/orgs/${encodeURIComponent(orgId)}/link-oversight`),
  acceptPrdLink: (id: string) =>
    request<{ status: string }>(`/prd-links/${encodeURIComponent(id)}/accept`, { method: "POST" }),
  declinePrdLink: (id: string, reason: string) =>
    request<{ status: string }>(`/prd-links/${encodeURIComponent(id)}/decline`,
      { method: "POST", body: JSON.stringify({ reason }) }),
  answerLinkQuestion: (id: string, message: number, body: string) =>
    request<unknown>(`/prd-links/${encodeURIComponent(id)}/messages/${message}/answer`,
      { method: "POST", body: JSON.stringify({ body }) }),
  fileLinkSuggestion: (id: string, message: number) =>
    request<unknown>(`/prd-links/${encodeURIComponent(id)}/messages/${message}/file`, { method: "POST" }),
  declineLinkSuggestion: (id: string, message: number, reason: string) =>
    request<unknown>(`/prd-links/${encodeURIComponent(id)}/messages/${message}/decline`,
      { method: "POST", body: JSON.stringify({ reason }) }),
  /** GRPH-2307: the project's watchers by wave tag, each with its latest notice and pause. */
  watchers: (projectId: string) =>
    request<{ project_id: string; watchers: WatcherRow[] }>(`/fleet/watchers?project_id=${encodeURIComponent(projectId)}`),
  /** A person pauses or resumes a watcher from the box UI (P115 D3). */
  setWatcherPause: (projectId: string, watcher: string, paused: boolean) =>
    request<{ project_id: string; watcher: string; paused: boolean }>("/fleet/watchers/pause", {
      method: "PUT",
      body: JSON.stringify({ project_id: projectId, watcher, paused }),
    }),
  /** The signed-in user's open alerts and unread count (GRPH-1527). */
  myAlerts: () => request<AlertsFeed>("/me/alerts"),
  pushStatus: () => request<PushStatusWithOrigins>("/me/push"),
  pushSubscribe: (sub: { endpoint: string; keys: { p256dh: string; auth: string } }) =>
    request<PushStatus>("/me/push/subscribe", { method: "POST", body: JSON.stringify(sub) }),
  pushUnsubscribe: (endpoint: string) =>
    request<PushStatus>("/me/push/unsubscribe", { method: "POST", body: JSON.stringify({ endpoint }) }),
  readAlert: (id: string) =>
    request<AlertsFeed>(`/me/alerts/${encodeURIComponent(id)}/read`, { method: "POST" }),
  // Quick-start progress (GRPH-P67 D6/D8). Readable before any project exists, so the
  // dialog can decide to open for a brand-new user.
  onboarding: () => request<{ onboarding: Onboarding | null }>("/auth/me/onboarding"),
  markOnboarding: (mark: OnboardingMark) =>
    request<{ onboarding: Onboarding }>("/auth/me/onboarding", {
      method: "PATCH",
      body: JSON.stringify({ mark }),
    }),
  /** The app tour's Finish (GRPH-1363), with the stops this nav had no anchor for. */
  completeTour: (skippedStops: string[]) =>
    request<{ onboarding: Onboarding }>("/auth/me/onboarding", {
      method: "PATCH",
      body: JSON.stringify({ mark: "tour_completed", skipped_stops: skippedStops }),
    }),
  /** Request an org (GRPH-1364): relayed to the operator, then `org_requested_at` is stored. */
  requestOrg: (body: { name: string; email: string; note?: string }) =>
    request<{ onboarding: Onboarding }>("/auth/me/org-request", { method: "POST", body: JSON.stringify(body) }),
  /** Edit the caller's profile, all or nothing (GRPH-1788). */
  updateMe: (patch: ProfilePatch) =>
    request<User>("/auth/me", { method: "PATCH", body: JSON.stringify(patch) }),
  handleCheck: (handle: string) =>
    request<HandleCheck>(`/auth/me/handle-check?handle=${encodeURIComponent(handle)}`),
  myMemberships: () =>
    request<{ project_id: string; project_name: string; accent: string; role: string; access: string }[]>(
      "/auth/me/memberships",
    ),

  // Deploy flags (hosted vs. self-host) the SPA reads before login.
  config: () => request<AppConfig>("/config"),

  projects: () => request<Project[]>("/projects"),
  // Archived projects ride along only when asked (GRPH-1955); the default list leaves them out.
  projectsIncludingArchived: () => request<Project[]>("/projects?include_archived=true"),
  // A person's act, owner or admin: an agent key is refused with a 403 naming the rule.
  archiveProject: (id: string, reason: string) =>
    request<Project>(`/projects/${id}/archive`, { method: "POST", body: JSON.stringify({ reason }) }),
  unarchiveProject: (id: string) => request<Project>(`/projects/${id}/unarchive`, { method: "POST" }),
  projectSummaries: () => request<ProjectSummary[]>("/projects/summaries"),
  createProject: (body: {
    name: string;
    /** Omit to let the server derive one from `name`. */
    tag?: string;
    accent?: string;
    /** Ombre second colour, `#rrggbb`. Equal to `accent` is stored as null. */
    accent2?: string | null;
    /** Tile pattern. Only shapes the tile fill. */
    pattern?: ProjectPattern;
    description?: string;
    org_id?: string;
  }) => request<Project>("/projects", { method: "POST", body: JSON.stringify(body) }),

  // Tag derivation lives server-side so the form and the API can't drift apart — the
  // implementation that matters is the one that actually assigns the tag (PRD-13).
  tagSuggestion: (name: string) =>
    request<{ tag: string }>(`/projects/tag-suggestion?name=${encodeURIComponent(name)}`),
  // Its own endpoint, not a PATCH field: moving a tag records tag history so keys
  // rendered under the old one keep resolving (PRD-13).
  retagProject: (id: string, tag: string) =>
    request<Project>(`/projects/${id}/retag`, { method: "POST", body: JSON.stringify({ tag }) }),
  // The quick-start checklist (GRPH-1360). Every step mark the dialog draws comes from here.
  projectSetup: (projectId: string) =>
    request<ProjectSetup>(`/projects/${encodeURIComponent(projectId)}/setup`),
  waitingOnYou: (projectId: string) =>
    request<WaitingOnYou>(`/projects/${encodeURIComponent(projectId)}/waiting-on-you`),
  // Admin-only; a 403 means "not yours to see", so callers treat an error as hidden.
  instancePosture: () => request<InstancePosture>("/setup/instance"),
  // Human decisions setup stores: workspace confirm, stay offline, turn Offline off
  // (`model` — the deployment default or a harness already in use), step ⓪'s answer.
  confirmSetup: (projectId: string, body: SetupConfirm) =>
    request<ProjectSetup>(`/projects/${encodeURIComponent(projectId)}/setup/confirm`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  machines: () => request<Machine[]>("/machines"),
  /** GRPH-2692: per repository on the project's list, the machines that connected it. */
  connectedRepos: (projectId: string) =>
    request<ConnectedRepos>(`/machines/repos?project_id=${encodeURIComponent(projectId)}`),
  /** GRPH-P106 Detection: what AI settings may offer — per harness, its best same-host state. */
  machineHarnesses: () => request<HarnessOffer[]>("/machines/harnesses"),
  /** GRPH-2084: point a project's chat at a harness through the bridge token the server holds.
   *  422 when the harness is not available or no token is held. */
  useHarness: (projectId: string, name: string) =>
    request<{ project_id: string; credential_id: string; state: string }>(
      `/machines/harnesses/${encodeURIComponent(name)}/use?project_id=${encodeURIComponent(projectId)}`,
      { method: "POST" }),
  removeMachine: (id: string) =>
    request<void>(`/machines/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** GRPH-P137 Sessions: the caller's sign-ins, newest first, with live-key counts. */
  sessions: () => request<Session[]>("/auth/sessions"),
  /** Sign out ONE session (a Settings row). 404 for a session that is not the caller's. */
  revokeSession: (id: string) =>
    request<void>(`/auth/sessions/${encodeURIComponent(id)}/revoke`, { method: "POST" }),
  /** GRPH-2763: one test through that machine's bridge. `reachable: false` comes back at
   *  once and leaves the last stored result alone. */
  testMachineHarness: (id: string, name: string) =>
    request<HarnessTestResult>(
      `/machines/${encodeURIComponent(id)}/harnesses/${encodeURIComponent(name)}/test`,
      { method: "POST" },
    ),
  tagCheck: (tag: string) =>
    request<{ tag: string; available: boolean; reason: string }>(
      `/projects/tag-check?tag=${encodeURIComponent(tag)}`,
    ),

  // ── Organizations (hosted-only, AL-74b) ───────────────────────────────
  orgs: () => request<Org[]>("/orgs"),
  createOrg: (name: string) =>
    request<Org>("/orgs", { method: "POST", body: JSON.stringify({ name }) }),
  orgMembers: (orgId: string) => request<OrgMember[]>(`/orgs/${orgId}/members`),
  invites: (orgId: string) => request<Invite[]>(`/orgs/${orgId}/invites`),
  createInvite: (orgId: string, email: string, role: string) =>
    request<Invite>(`/orgs/${orgId}/invites`, {
      method: "POST",
      body: JSON.stringify({ email, role }),
    }),
  revokeInvite: (orgId: string, inviteId: string) =>
    request<void>(`/orgs/${orgId}/invites/${inviteId}`, { method: "DELETE" }),
  previewInvite: (token: string) => request<InvitePreview>(`/invites/${token}/preview`),
  /** `handle` is the org-only handle, sent on a retry after a `handle_taken` 409. */
  acceptInvite: (token: string, handle?: string) =>
    request<Org>("/invites/accept", { method: "POST", body: JSON.stringify({ token, handle: handle ?? null }) }),
  /** Pending invitations addressed to you (accept with `acceptInvite(token)`). */
  myInvites: () => request<MyInvite[]>("/me/invites"),
  declineMyInvite: (inviteId: string) =>
    request<void>(`/me/invites/${inviteId}/decline`, { method: "POST" }),
  /** Leave an org. The only owner is refused (409) with a reason to show inline. */
  leaveOrg: (orgId: string) =>
    request<{ removed_role: string; projects_revoked: string[] }>(`/orgs/${orgId}/me`, { method: "DELETE" }),
  /** Change your own org-only handle (409 `handle_taken` carries a suggestion). */
  setOrgHandle: (orgId: string, handle: string) =>
    request<Org>(`/orgs/${orgId}/me/handle`, { method: "PATCH", body: JSON.stringify({ handle }) }),
  deployments: (orgId: string) => request<Deployment[]>(`/orgs/${orgId}/deployments`),
  orgOverview: (orgId: string) => request<OrgOverview>(`/orgs/${orgId}/overview`),
  orgGitops: (orgId: string) => request<GitopsView>(`/orgs/${orgId}/gitops`),
  /** GRPH-2726: the org default every inheriting project's watcher opt-in follows. Owner or admin. */
  setOrgWatcherOptIn: (orgId: string, on: boolean) =>
    request<{ on: boolean }>(`/orgs/${encodeURIComponent(orgId)}/watcher-opt-in-on-approval`, {
      method: "PUT",
      body: JSON.stringify({ on }),
    }),
  updateOrgGitops: (orgId: string, body: GitopsPatch) =>
    request<GitopsView>(`/orgs/${orgId}/gitops`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  // P83 tier 1: the box's own certificate authority. Public material only; no key route exists.
  httpsStatus: () => request<HttpsStatus>("/https"),
  httpsAddName: (name: string) =>
    request<HttpsStatus>("/https/names", { method: "POST", body: JSON.stringify({ name }) }),
  httpsUpload: (certificate: string, key: string, box_address: string) =>
    request<HttpsStatus>("/https/certificate", {
      method: "POST", body: JSON.stringify({ certificate, key, box_address }),
    }),
  httpsLetsEncrypt: (domain: string) =>
    request<HttpsStatus>("/https/letsencrypt", { method: "POST", body: JSON.stringify({ domain }) }),
  httpsStopUsing: () => request<HttpsStatus>("/https/certificate", { method: "DELETE" }),
  httpsRedirect: (enabled: boolean) =>
    request<HttpsStatus>("/https/redirect", { method: "PUT", body: JSON.stringify({ enabled }) }),
  httpsSignin: (address: string) =>
    request<HttpsStatus>("/https/signin", { method: "PUT", body: JSON.stringify({ address }) }),
  // GRPH-3070, P148 Approval: the page a signed-in person approves an MCP client on.
  oauthDescribe: (req: OAuthAuthorizeRequest) =>
    request<OAuthConsent>("/oauth/authorize/request", { method: "POST", body: JSON.stringify(req) }),
  oauthApprove: (req: OAuthAuthorizeRequest, projectId: string, access: OAuthAccess) =>
    request<{ redirect_to: string }>("/oauth/authorize", {
      method: "POST", body: JSON.stringify({ ...req, project_id: projectId, access }),
    }),
  oauthDeny: (req: OAuthAuthorizeRequest) =>
    request<{ redirect_to: string }>("/oauth/authorize/deny", { method: "POST", body: JSON.stringify(req) }),
  /** GRPH-3076: connected MCP clients the signed-in person may manage, and ending one. */
  oauthConnections: () => request<{ connections: OAuthConnection[] }>("/oauth/connections"),
  endOAuthConnection: (id: string) =>
    request<{ ended: string }>(`/oauth/connections/${encodeURIComponent(id)}`, { method: "DELETE" }),
  httpsRemoveName: (name: string) =>
    request<HttpsStatus>(`/https/names/${encodeURIComponent(name)}`, { method: "DELETE" }),
  // `refresh` bypasses the server's one-minute cache (the Check button).
  updateCheck: (refresh = false) =>
    request<UpdateCheck>(`/platform/update-check${refresh ? "?refresh=true" : ""}`),
  releaseStory: (tag: string) =>
    request<ReleaseStoryResponse>(`/platform/release-story/${encodeURIComponent(tag)}`),
  /** Stable or Beta. Check, Install and the nightly pass follow it. */
  setUpdateChannel: (channel: "stable" | "beta") =>
    request<{ channel: string }>("/platform/update-channel", {
      method: "PATCH",
      body: JSON.stringify({ channel }),
    }),
  // The current Install's steps, from its log. Bounded per call: the API is recreated near
  // the end of an install, and a request held by that must not hold the poll.
  updateProgress: async (timeoutMs: number): Promise<UpdateProgress> => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try {
      return await request<UpdateProgress>("/platform/update-progress", { signal: ctl.signal });
    } finally {
      clearTimeout(timer);
    }
  },
  rulePackStatus: () => request<RulePackStatus>("/rules/pack"),
  rulePackAvailable: (refresh = false) =>
    request<RulePackAvailable>(`/rules/pack/available${refresh ? "?refresh=true" : ""}`),
  offerRulePack: (version: string) =>
    request<RulePackOffer>("/rules/pack/offer", { method: "POST", body: JSON.stringify({ version }) }),
  /** `sha256` is the preview's; the server answers 409 when the pack on the feed is not that one. */
  acceptRulePack: (version: string, sha256: string) =>
    request<RulePackStatus>("/rules/pack/accept", { method: "POST", body: JSON.stringify({ version, sha256 }) }),
  autoUpdate: () => request<AutoUpdateStatus>("/platform/auto-update"),
  updateAutoUpdate: (body: AutoUpdatePatch) =>
    request<AutoUpdateStatus>("/platform/auto-update", {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  // What this box is serving right now. `/health`, not update-check: it asks no GitHub
  // feed, so polling it through an install cannot spend the unauthenticated rate limit.
  // Not under /api and needs no session. `timeoutMs` bounds one call — a request held by
  // a restarting proxy must not hold the install poll with it.
  health: async (timeoutMs: number): Promise<BoxHealth> => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try {
      const res = await fetch("/health", { cache: "no-store", signal: ctl.signal });
      if (!res.ok) throw new ApiError(res.status, res.statusText);
      return res.json();
    } finally {
      clearTimeout(timer);
    }
  },
  /** Registration delivery for Settings → This box (GRPH-2110). Self-host only; hosted
   *  operators read the same summary at `/admin/registration`. */
  registrationStatus: () => request<RegistrationStatus>("/settings/registration"),
  // Log export is the deployment's, so none of these takes a project id (PRD-47 S15). One
  // collector, one exporter, one queue for the box — see `LogExportConfig` in types.ts.
  logExport: () => request<LogExportView>("/settings/log-export"),
  updateLogExport: (body: LogExportPatch) =>
    request<LogExportView & { notes?: Record<string, string> }>("/settings/log-export", {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  logExportTestBatch: (body: {
    endpoint?: string; protocol?: string; compression?: string;
    headers?: Record<string, string>;
  } = {}) =>
    request<LogExportTestResult>("/settings/log-export/test-batch", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** The sample under redaction choices that are NOT saved yet. A round trip rather than a
   *  client-side replay of the rules, so the panel and the exporter cannot disagree. */
  logExportSample: (flags: {
    redact_summaries?: boolean; redact_client_ips?: boolean; mask_api_keys?: boolean;
  } = {}) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(flags)) {
      if (v !== undefined) q.set(k, String(v));
    }
    const qs = q.toString();
    return request<LogExportSampleResponse>(`/settings/log-export/sample${qs ? `?${qs}` : ""}`);
  },
  // The org's own GitHub App (GRPH-2631). One App for the whole box, so none of these takes a
  // project id. The private key is write-only: no method here reads one back.
  githubApp: () => request<GitHubAppView>("/settings/github-app"),
  installations: () => request<InstallationsPage>("/settings/installations"),
  installationsPull: () =>
    request<InstallationsPage>("/settings/installations/pull", { method: "POST" }),
  /** Install the Origin App on this box (GRPH-2866/2867). One test token is minted with the
   *  uploaded key before anything is saved; a failed mint saves nothing. The key is
   *  write-only: nothing returns it. */
  installOriginApp: (body: OriginAppInstallBody) =>
    request<InstallationsPage>("/settings/installations/origin-app", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** The box-held GitLab consent (GRPH-2861): a new GitLab installation held by this box.
   *  A missing field, a token that is not a service account's, or a project the account is
   *  not a member of is refused with 422 naming it, and nothing is saved. */
  gitlabConsent: (body: GitLabConsentBody) =>
    request<InstallationsPage>("/settings/installations/gitlab", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** Rotate a box-held GitLab service-account token (GRPH-2859). Refused with 409 unless
   *  `current_fingerprint` is the stored token's. */
  rotateGitLabToken: (installationId: string, body: GitLabRotateBody) =>
    request<InstallationsPage>(
      `/settings/installations/${encodeURIComponent(installationId)}/gitlab/rotate`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  githubAppManifest: (body: { org: string; name: string }) =>
    request<GitHubAppManifest>("/settings/github-app/manifest", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  githubAppRotateKey: (privateKey: string) =>
    request<GitHubAppView>("/settings/github-app/key", {
      method: "POST",
      body: JSON.stringify({ private_key: privateKey }),
    }),
  githubAppCheckReach: () =>
    request<GitHubAppView>("/settings/github-app/reach", { method: "POST" }),
  githubAppDisconnect: () =>
    request<GitHubAppView>("/settings/github-app", { method: "DELETE" }),
  usage: (rangeDays = 30) =>
    request<UsageAggregate>(`/usage?range_days=${rangeDays}`),
  usageCsv: (rangeDays = 30) =>
    requestText(`/usage?range_days=${rangeDays}&format=csv`),
  /** The auditor export (GRPH-P97 §4) for `[start, end)` by merge time, as the file's text.
   *  Owner or admin only (GRPH-3131); anyone else gets a 403. */
  auditExport: (projectId: string, start: string, end: string, format: AuditExportFormat) =>
    requestText(
      `/projects/${encodeURIComponent(projectId)}/audit-export?start=${encodeURIComponent(start)}` +
        `&end=${encodeURIComponent(end)}&format=${format}`,
    ),
  // Is this box paying to reload models between calls? The reading behind
  // OLLAMA_KEEP_ALIVE — see the panel for why the setting is not a field.
  modelLoads: (projectId: string) =>
    request<ModelLoads>(`/platform/model-loads${projectQuery(projectId)}`),
  updateApply: (tag: string) =>
    request<{ ok: boolean; started: boolean; tag: string }>("/platform/update-apply", {
      method: "POST",
      body: JSON.stringify({ tag }),
    }),
  projectAreas: (projectId: string) =>
    request<{ areas: ProjectArea[] }>(`/projects/${projectId}/areas`),
  putProjectAreas: (projectId: string, areas: ProjectArea[]) =>
    request<{ areas: ProjectArea[] }>(`/projects/${projectId}/areas`, {
      method: "PUT",
      body: JSON.stringify({ areas }),
    }),
  /** GRPH-3555, P170: the project's repository contribution settings. With `repo` the reply
   * holds that one repository's setting (no stored row reads as `own`); without it, every
   * stored setting. */
  contributions: (projectId: string, repo?: string) =>
    request<{ contributions: ContributionSetting[] }>(
      `/projects/${encodeURIComponent(projectId)}/contributions${
        repo ? `?repo=${encodeURIComponent(repo)}` : ""
      }`,
    ),
  /** GRPH-3555, P170: store one repository's contribution method. A signed-in owner or admin
   * only; an API key is refused with `project.contribution_owner_or_admin`. */
  setContribution: (projectId: string, body: ContributionWrite) =>
    request<ContributionSetting>(`/projects/${encodeURIComponent(projectId)}/contributions`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** GRPH-3565, P170: finished `not_sent` tickets grouped by PRD or line. */
  contributionReady: (projectId: string) =>
    request<{ groups: ContributionReadyGroup[] }>(
      `/projects/${encodeURIComponent(projectId)}/contributions/ready`,
    ),
  /** GRPH-3566, P170: contribution requests and their prepared previews. */
  contributionRequests: (projectId: string) =>
    request<{ requests: ContributionRequest[] }>(
      `/projects/${encodeURIComponent(projectId)}/contributions/requests`,
    ),
  /** GRPH-3566, P170: pick finished tickets to prepare for the target. A signed-in person. */
  createContributionRequest: (projectId: string, body: { repo: string; items: string[] }) =>
    request<ContributionRequest>(
      `/projects/${encodeURIComponent(projectId)}/contributions/requests`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  /** GRPH-3567, P170: a signed-in person presses Send on one exact prepared preview. */
  sendContributionRequest: (
    projectId: string,
    contributionId: string,
    repo: string,
    commit: string,
    previewId: string,
  ) =>
    request<ContributionRequest>(
      `/projects/${encodeURIComponent(projectId)}/contributions/requests/${encodeURIComponent(contributionId)}/send`,
      { method: "POST", body: JSON.stringify({ repo, commit, preview_id: previewId }) },
    ),
  /** GRPH-3504: the review-key level and the last 14 days' counts. */
  reviewKey: (projectId: string) =>
    request<ReviewKeySetting>(`/projects/${encodeURIComponent(projectId)}/review-key`),
  /** GRPH-3504: switch the level. A signed-in owner or admin only. */
  setReviewKey: (projectId: string, level: "advise" | "enforce") =>
    request<ReviewKeySetting>(`/projects/${encodeURIComponent(projectId)}/review-key`, {
      method: "PUT",
      body: JSON.stringify({ level }),
    }),
  gitops: (projectId: string) => request<GitopsView>(`/projects/${projectId}/gitops`),
  updateGitops: (projectId: string, body: GitopsPatch) =>
    request<GitopsView>(`/projects/${projectId}/gitops`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  teams: (orgId: string) => request<Team[]>(`/orgs/${orgId}/teams`),
  createTeam: (orgId: string, name: string, description = "") =>
    request<Team>(`/orgs/${orgId}/teams`, {
      method: "POST",
      body: JSON.stringify({ name, description }),
    }),
  deleteTeam: (teamId: string) =>
    request<{ users: number; projects: number; memberships_kept: number }>(
      `/teams/${teamId}`,
      { method: "DELETE" },
    ),
  addTeamMember: (teamId: string, userId: string) =>
    request<Team>(`/teams/${teamId}/members/${userId}`, { method: "POST" }),
  removeTeamMember: (teamId: string, userId: string) =>
    request<Team>(`/teams/${teamId}/members/${userId}`, { method: "DELETE" }),
  setTeamGrant: (teamId: string, projectId: string, access: string) =>
    request<Team>(`/teams/${teamId}/grants/${projectId}`, {
      method: "PUT",
      body: JSON.stringify({ access }),
    }),
  /** Reports what survived — access held directly or via another team is recomputed. */
  revokeTeamGrant: (teamId: string, projectId: string) =>
    request<{ affected: number; kept_access: string[] }>(
      `/teams/${teamId}/grants/${projectId}`,
      { method: "DELETE" },
    ),
  orgGalaxy: (orgId: string) => request<Galaxy>(`/orgs/${orgId}/galaxy`),
  setMemberRole: (orgId: string, userId: string, role: string) =>
    request<OrgMember>(`/orgs/${orgId}/members/${userId}`, {
      method: "PATCH",
      body: JSON.stringify({ role }),
    }),
  /** Returns what was revoked, so the UI can say it rather than report bare success. */
  removeMember: (orgId: string, userId: string) =>
    request<{ removed_role: string; projects_revoked: string[] }>(
      `/orgs/${orgId}/members/${userId}`,
      { method: "DELETE" },
    ),
  setProjectAccess: (projectId: string, userId: string, access: string) =>
    request<OrgProjectAccess>(`/projects/${projectId}/members/${userId}`, {
      method: "PUT",
      body: JSON.stringify({ access }),
    }),
  requestAdditionalOrg: (body: { reason: string; company?: string }) =>
    request<OrgRequest>("/orgs/requests", { method: "POST", body: JSON.stringify(body) }),

  // ── Operator console (AL-94). Every call 404s unless the caller is a
  // platform admin on a hosted deployment, so the surface is invisible to tenants.
  adminWhoami: () =>
    request<{
      is_platform_admin: boolean;
      email: string;
      signup_mode: string;
      invite_expiry_days: number;
    }>("/admin/me"),
  adminOrgs: () => request<AdminOrg[]>("/admin/orgs"),
  adminUsers: () => request<AdminUser[]>("/admin/users"),
  /** `history` widens the read from outstanding invites to every one ever issued. */
  adminInvites: (history = false) =>
    request<AdminInvite[]>(`/admin/invites${history ? "?history=true" : ""}`),
  /** The operator ledger — actions taken from this plane, not tenant activity. */
  adminActivity: (limit = 12) => request<AdminActivity[]>(`/admin/activity?limit=${limit}`),
  adminCreateInvite: (body: { email: string; plan?: string | null }) =>
    request<AdminInvite>("/admin/invites", { method: "POST", body: JSON.stringify(body) }),
  adminRevokeInvite: (id: string) => request<void>(`/admin/invites/${id}`, { method: "DELETE" }),
  adminOrgRequests: () => request<OrgRequest[]>("/admin/org-requests"),
  adminDecideOrgRequest: (id: string, approve: boolean, note = "") =>
    request<OrgRequest>(`/admin/org-requests/${id}`, {
      method: "POST",
      body: JSON.stringify({ approve, note }),
    }),

  items: (projectId?: string) =>
    request<Item[]>(`/items${projectId ? `?project_id=${projectId}` : ""}`),
  item: (id: string) => request<ItemDetail>(`/items/${encodeURIComponent(id)}`),
  // The shell's badge numbers. It used to fetch four whole collections to call `.length` on
  // them — 2.1 MB on every route to draw three badges and a stat (GRPH-431).
  // `include` names measures the server computes only on request (GRPH-2143:
  // `triage_waiting`), so only a view that shows one asks — Home and the sidebar's Triage
  // badge, which the server answers from a held count between changes (GRPH-2352).
  counts: (projectId: string, include: readonly CountsInclude[] = []) =>
    request<ShellCounts>(
      `/projects/${projectId}/counts${include.length ? `?include=${include.join(",")}` : ""}`,
    ),
  line: (projectId: string) => request<MaintenanceLine | null>(`/projects/${encodeURIComponent(projectId)}/line`),
  unscopedFixes: (projectId: string) =>
    request<UnscopedFixes>(`/projects/${encodeURIComponent(projectId)}/line/unscoped_fixes`),
  itemsFull: (projectId?: string) =>
    request<ItemDetail[]>(`/items?fields=full${projectId ? `&project_id=${projectId}` : ""}`),
  createLine: (projectId: string) =>
    request<MaintenanceLine>(`/projects/${encodeURIComponent(projectId)}/line`, { method: "POST", body: "{}" }),
  createItem: (projectId: string, body: ItemCreateBody) =>
    request<Item>("/items", {
      method: "POST",
      body: JSON.stringify(withProject(projectId, body)),
    }),
  updateItem: (id: string, body: Partial<ItemDetail>) =>
    request<Item>(`/items/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  ownerClose: (id: string, body: OwnerCloseBody) =>
    request<Item>(`/items/${id}/owner-close`, { method: "POST", body: JSON.stringify(body) }),
  resolveItem: (id: string, body: { kind: "duplicate" | "superseded"; of: string; reason?: string }) =>
    request<Item>(`/items/${id}/resolve`, { method: "POST", body: JSON.stringify(body) }),
  reorderItems: (orderedIds: string[]) =>
    request<Item[]>("/items/reorder", {
      method: "PATCH",
      body: JSON.stringify({ ordered_ids: orderedIds }),
    }),

  shards: (projectId?: string, limit?: number) =>
    request<Shard[]>(
      `/memory/shards${projectId ? `?project_id=${projectId}` : ""}${
        projectId && limit ? `&limit=${limit}` : ""
      }`,
    ),
  addShard: (projectId: string, body: { text: string; scope?: string; item_id?: string | null }) =>
    request<Shard>("/memory/shards", {
      method: "POST",
      body: JSON.stringify(withProject(projectId, body)),
    }),
  searchMemory: (projectId: string, query: string, top_k = 5) =>
    request<ShardHit[]>("/memory/search", {
      method: "POST",
      body: JSON.stringify({ query, top_k, project_id: projectId }),
    }),
  candidateShards: (projectId?: string) =>
    request<Shard[]>(`/memory/candidates${projectId ? `?project_id=${projectId}` : ""}`),
  candidateClusters: (projectId?: string) =>
    request<ShardCluster[]>(`/memory/candidate-clusters${projectId ? `?project_id=${projectId}` : ""}`),
  scoredCandidates: (projectId?: string) =>
    request<ScoredCandidate[]>(`/memory/candidates/scored${projectId ? `?project_id=${projectId}` : ""}`),
  publishShard: (id: string) =>
    request<Shard>(`/memory/shards/${id}/publish`, { method: "POST" }),
  rejectShard: (id: string) =>
    request<Shard>(`/memory/shards/${id}/reject`, { method: "POST" }),
  promoteCluster: (publish_id: string, reject_ids: string[]) =>
    request<{ published: string; rejected: string[] }>("/memory/promote-cluster", {
      method: "POST",
      body: JSON.stringify({ publish_id, reject_ids }),
    }),
  // AL-227: the "recent auto-actions" lane + undo.
  autoActions: (projectId?: string) =>
    request<Shard[]>(`/memory/auto-actions${projectId ? `?project_id=${projectId}` : ""}`),
  undoAutoShard: (id: string) =>
    request<Shard>(`/memory/shards/${id}/undo-auto`, { method: "POST" }),
  judgeShard: (id: string) =>
    request<CandidateJudge>(`/memory/shards/${id}/judge`, { method: "POST" }),
  // GRPH-995: whether the judge this project asked for can actually answer.
  judgeStatus: (projectId?: string) =>
    request<JudgeStatus>(`/memory/judge-status${projectId ? `?project_id=${projectId}` : ""}`),
  // GRPH-1175: the triage console's queue counts, the stale-or-wrong list, retire/restore.
  memoryQueues: (projectId: string) =>
    request<Record<MemoryQueueKey, MemoryQueueCount>>(
      `/memory/queues?project_id=${encodeURIComponent(projectId)}`,
    ),
  staleShards: (projectId: string) =>
    request<StaleShardRow[]>(`/memory/stale?project_id=${encodeURIComponent(projectId)}`),
  retireShard: (id: string, into_shard_id?: string) =>
    request<Shard>(`/memory/shards/${encodeURIComponent(id)}/retire`, {
      method: "POST",
      body: JSON.stringify(into_shard_id ? { into_shard_id } : {}),
    }),
  setShardClass: (id: string, shard_class: ShardClass | "") =>
    request<Shard>(`/memory/shards/${id}`, { method: "PATCH", body: JSON.stringify({ shard_class }) }),
  keepShard: (id: string) =>
    request<Shard>(`/memory/shards/${id}/keep`, { method: "POST" }),
  restoreShard: (id: string) =>
    request<Shard>(`/memory/shards/${id}/restore`, { method: "POST" }),
  applyRecommendations: (shard_ids: string[]) =>
    request<ApplyRecommendationResult[]>("/memory/apply-recommendations", {
      method: "POST",
      body: JSON.stringify({ shard_ids }),
    }),

  harness: (projectId: string, opts: { windowDays?: number; versions?: "current" | "all" } = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (opts.windowDays) q.set("window_days", String(opts.windowDays));
    if (opts.versions) q.set("versions", opts.versions);
    return request<HarnessReport>(`/harness?${q.toString()}`);
  },
  /** GRPH-P117: what tier routing saved over the window, per scorer head, against the holdout. */
  harnessSavings: (projectId: string, opts: { windowDays?: number } = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (opts.windowDays) q.set("window_days", String(opts.windowDays));
    return request<import("@/lib/types").HarnessSavings>(`/harness/savings?${q.toString()}`);
  },
  /** GRPH-P126: the five impact groups for one project over the last `days` days. */
  harnessImpact: (projectId: string, opts: { days: number }) => {
    const day = (d: Date) => d.toISOString().slice(0, 10);
    const to = new Date();
    const from = new Date(to.getTime() - opts.days * 86_400_000);
    const q = new URLSearchParams({ project_id: projectId, from: day(from), to: day(to) });
    return request<import("@/lib/types").ImpactReport>(`/harness/impact?${q.toString()}`);
  },
  /** GRPH-2984: the Flow page for the last `days` days, with its filters and comparison. */
  flowPage: (projectId: string, query: import("@/lib/types").FlowPageQuery) => {
    const end = new Date();
    const start = new Date(end.getTime() - query.days * 86_400_000);
    const q = new URLSearchParams({ project_id: projectId, start: start.toISOString(), end: end.toISOString() });
    for (const k of ["prd", "line", "kind", "compare", "at", "label"] as const) {
      const v = query[k];
      if (v) q.set(k, v);
    }
    return request<import("@/lib/types").FlowPage>(`/flow?${q.toString()}`);
  },
  /** GRPH-2984: one item's timeline, as the slowest-items table opens it. */
  flowItem: (projectId: string, itemKey: string) =>
    request<import("@/lib/types").FlowItemTimeline>(
      `/flow/items/${encodeURIComponent(itemKey)}?${new URLSearchParams({ project_id: projectId }).toString()}`),
  /** GRPH-P108: the open bench request, else the latest, else null. */
  benchRequest: (projectId: string) =>
    request<{ request: import("@/lib/types").BenchRequest | null }>(
      `/bench/requests?project_id=${encodeURIComponent(projectId)}`),
  /** GRPH-P108: ask for a benchmark; returns the open request if one exists. */
  createBenchRequest: (projectId: string, mode: "quick" | "full" = "quick") =>
    request<import("@/lib/types").BenchRequest>(
      `/bench/requests?project_id=${encodeURIComponent(projectId)}&mode=${mode}`, { method: "POST" }),
  harnessGuidance: (projectId: string, opts: { windowDays?: number } = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (opts.windowDays) q.set("window_days", String(opts.windowDays));
    return request<import("@/lib/types").HarnessGuidance>(`/harness/guidance?${q.toString()}`);
  },
  harnessCapacity: (projectId: string) =>
    request<import("@/lib/types").HarnessCapacity>(
      `/harness/capacity?project_id=${encodeURIComponent(projectId)}`),
  harnessReplay: (projectId: string, proposal: import("@/lib/types").RoutingReplayProposal = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (proposal.tie_break) q.set("tie_break", proposal.tie_break);
    if (proposal.when_exhausted) q.set("when_exhausted", proposal.when_exhausted);
    if (proposal.ladder?.length) q.set("ladder", proposal.ladder.join(","));
    if (proposal.routing_mode) q.set("routing_mode", proposal.routing_mode);
    if (proposal.subscription_order?.length) q.set("subscription_order", proposal.subscription_order.join(","));
    for (const [rung, ids] of Object.entries(proposal.rung_order ?? {})) {
      if (ids?.length) q.set(`${rung}_order`, ids.join(","));
    }
    for (const [rung, tie] of Object.entries(proposal.rung_tie_break ?? {})) {
      if (tie) q.set(`${rung}_tie_break`, tie);
    }
    if (proposal.days) q.set("days", String(proposal.days));
    return request<import("@/lib/types").RoutingReplay>(`/harness/capacity/replay?${q.toString()}`);
  },
  harnessLadder: (projectId: string) =>
    request<import("@/lib/types").HarnessLadder>(
      `/harness/ladder?project_id=${encodeURIComponent(projectId)}`),
  itemPieces: (itemId: string) =>
    request<import("@/lib/types").ItemPieces>(`/items/${encodeURIComponent(itemId)}/pieces`),
  itemInstructions: (itemId: string) =>
    request<import("@/lib/types").ItemInstructions>(`/items/${encodeURIComponent(itemId)}/instructions`),
  harnessRouting: (itemId: string) =>
    request<import("@/lib/types").HarnessRoutingReason>(`/harness/routing/${encodeURIComponent(itemId)}`),
  harnessRecommendations: (projectId: string, opts: { windowDays?: number; orgId?: string } = {}) => {
    const q = new URLSearchParams();
    if (opts.orgId) q.set("org_id", opts.orgId);
    else q.set("project_id", projectId);
    if (opts.windowDays) q.set("window_days", String(opts.windowDays));
    return request<HarnessRecommendations>(`/harness/recommendations?${q.toString()}`);
  },
  setTelemetryShare: (telemetry_share: boolean, orgId?: string) =>
    request<{ telemetry_share: boolean }>(`/harness/platform/share`, {
      method: "PUT",
      body: JSON.stringify({ telemetry_share, org_id: orgId ?? null }),
    }),
  markHarnessRecommendation: (body: {
    project_id: string; card_key: string; evidence_hash: string; action: "accept" | "dismiss";
  }) =>
    request<{ card_key: string; state: string; evidence_hash: string; lesson_drafted: string | null }>(
      "/harness/recommendations/mark",
      { method: "POST", body: JSON.stringify(body) },
    ),
  lessons: (projectId: string, filters: LessonFilters = {}) => {
    const q = new URLSearchParams({ project_id: projectId });
    if (filters.trend) q.set("trend", filters.trend);
    if (filters.caught_state) q.set("caught_state", filters.caught_state);
    if (filters.eligibility) q.set("eligibility", filters.eligibility);
    if (filters.lesson_class) q.set("lesson_class", filters.lesson_class);
    return request<LessonList>(`/memory/lessons?${q.toString()}`);
  },
  lesson: (projectId: string, id: string) =>
    request<LessonDetail>(
      `/memory/lessons/${encodeURIComponent(id)}?project_id=${encodeURIComponent(projectId)}`,
    ),
  // JWT only, same as publishShard — no project_id on the wire.
  recordLessonOutcome: (id: string, body: { kind: string; detail: string }) =>
    request<LessonDetail>(`/memory/lessons/${encodeURIComponent(id)}/outcomes`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  promoteOrgLesson: (id: string, override_reason?: string) =>
    request<LessonDetail>(`/memory/lessons/${encodeURIComponent(id)}/promote-org`, {
      method: "POST",
      body: JSON.stringify(override_reason ? { override_reason } : {}),
    }),

  requests: (projectId?: string) =>
    request<RequestItem[]>(`/requests${projectId ? `?project_id=${projectId}` : ""}`),
  /** What is waiting to be triaged, each row carrying its closest duplicate. */
  triageQueue: (projectId: string) =>
    request<TriageRow[]>(`/requests/triage?project_id=${encodeURIComponent(projectId)}`),
  /** The unified triage feed: requests, blockers and collisions in one queue (GRPH-1135). */
  projectTriage: (projectId: string) =>
    request<TriageFeed>(`/projects/${encodeURIComponent(projectId)}/triage`),
  /** Accept a request into `backlog` or `next`; `action_id` is what `undoRequestAction` takes. */
  acceptRequestTo: (id: string, status: "backlog" | "next", prdId?: string) =>
    request<{ request: RequestItem; item: Item; action_id: string | null }>(
      `/requests/${encodeURIComponent(id)}/accept`,
      { method: "POST", body: JSON.stringify({ status, prd_id: prdId ?? null }) },
    ),
  mergeRequest: (id: string, targetId: string) =>
    request<RequestItem & { action_id: string | null }>(
      `/requests/${encodeURIComponent(id)}/merge`,
      { method: "POST", body: JSON.stringify({ target_id: targetId }) },
    ),
  declineRequest: (id: string) =>
    request<RequestItem & { action_id: string | null; notified?: boolean | null }>(
      `/requests/${encodeURIComponent(id)}/decline`,
      { method: "POST", body: JSON.stringify({}) },
    ),
  snoozeRequest: (id: string, until: string) =>
    request<RequestItem & { action_id: string | null }>(
      `/requests/${encodeURIComponent(id)}/snooze`,
      { method: "POST", body: JSON.stringify({ until }) },
    ),
  undoRequestAction: (id: string, actionId: string) =>
    request<RequestItem>(`/requests/${encodeURIComponent(id)}/undo`, {
      method: "POST",
      body: JSON.stringify({ action_id: actionId }),
    }),
  /** Blocker actions (GRPH-1137). `undoBlocker` reverses the newest one on the item. */
  /** `questionVersion` is the version this page showed; the server refuses an answer to an edited question. */
  /** `saysSame` answers "do you say the same as the recommendation?" on a question to be answered first. */
  answerBlocker: (itemId: string, option: string, questionVersion?: string, saysSame?: boolean) =>
    request<AnswerWaitResult>(`/items/${encodeURIComponent(itemId)}/answer`, {
      method: "POST",
      body: JSON.stringify({
        option, question_version: questionVersion,
        ...(saysSame === undefined ? {} : { says_same: saysSame }),
      }),
    }),
  answerBlockerText: (itemId: string, text: string, questionVersion?: string, saysSame?: boolean) =>
    request<AnswerWaitResult>(`/items/${encodeURIComponent(itemId)}/answer`, {
      method: "POST",
      body: JSON.stringify({
        text, question_version: questionVersion,
        ...(saysSame === undefined ? {} : { says_same: saysSame }),
      }),
    }),
  /** Accept an arbiter's recommendation as the person's own answer (GRPH-3111). */
  acceptRuling: (itemId: string, rulingId: number, questionVersion: string | undefined) =>
    request<AnswerWaitResult>(`/items/${encodeURIComponent(itemId)}/answer`, {
      method: "POST",
      body: JSON.stringify({ accept_ruling: rulingId, question_version: questionVersion }),
    }),
  blockerAction: (itemId: string, action: "unblock" | "escalate" | "release-claim") =>
    request<unknown>(`/items/${encodeURIComponent(itemId)}/${action}`, { method: "POST" }),
  snoozeBlocker: (itemId: string, until: string) =>
    request<unknown>(`/items/${encodeURIComponent(itemId)}/snooze`, {
      method: "POST",
      body: JSON.stringify({ until }),
    }),
  undoBlocker: (itemId: string) =>
    request<unknown>(`/items/${encodeURIComponent(itemId)}/undo`, { method: "POST" }),
  /** Collision decisions (GRPH-1138). Override is the project owner's alone. */
  decideCollision: (
    projectId: string,
    members: string[],
    decision: "serialize" | "parallel" | "hold" | "override" | "snooze",
    snoozeUntil?: string,
  ) =>
    request<{ id: number }>(`/items/collision-decisions`, {
      method: "POST",
      body: JSON.stringify({
        project_id: projectId, members, decision, snooze_until: snoozeUntil ?? null,
      }),
    }),
  undoCollisionDecision: (decisionId: number) =>
    request<unknown>(`/items/collision-decisions/${decisionId}`, { method: "DELETE" }),
  /** Turn a request into tracked work. One transaction — item and link land together. */
  acceptRequest: (id: string) =>
    request<{ request: RequestItem; item: Item }>(`/requests/${id}/accept`, { method: "POST" }),
  voteRequest: (id: string, delta = 1) =>
    request<RequestItem>(`/requests/${id}/vote`, {
      method: "POST",
      body: JSON.stringify({ delta }),
    }),
  linkRequest: (id: string, itemId: string | null) =>
    request<RequestItem>(`/requests/${id}/link`, {
      method: "POST",
      body: JSON.stringify({ item_id: itemId }),
    }),
  publishRequest: (id: string) =>
    request<{ published: boolean; published_at: string | null }>(`/requests/${id}/publish`, { method: "POST" }),
  unpublishRequest: (id: string) =>
    request<{ published: boolean }>(`/requests/${id}/unpublish`, { method: "POST" }),
  /** PRD-60 D9: the operator thread — public replies, internal notes and submitter replies. */
  requestComments: (id: string) => request<RequestComment[]>(`/requests/${id}/comments`),
  /** The write lives on the public router (PRD-43 D7); a public reply emails the submitter. */
  createRequestComment: (id: string, body: string, visibility: "public" | "private" = "private") =>
    request<{ id: string; body: string; visibility: string; created_at: string }>(`/public/requests/${id}/comments`, {
      method: "POST",
      body: JSON.stringify({ body, visibility }),
    }),

  apiKeys: () => request<ApiKey[]>("/api-keys"),
  createApiKey: (
    name: string,
    projectId: string | null,
    expiresInDays?: number | null,
    scopes?: string[],
    toolTiers?: string[],
    origin?: string,
  ) =>
    request<ApiKeyCreated>("/api-keys", {
      method: "POST",
      body: JSON.stringify({
        name,
        project_id: projectId,
        expires_in_days: expiresInDays ?? null,
        // Omitted → the backend default (["read","write"]). A sync credential passes
        // ["sync"] and must pin to a project; the backend rejects a global one.
        ...(scopes ? { scopes } : {}),
        // Optional MCP tool tiers (GRPH-571). Omitted/empty → the core manifest. Never
        // widens what the key may CALL — only what its `tools/list` advertises.
        ...(toolTiers?.length ? { tool_tiers: toolTiers } : {}),
        ...(origin ? { origin } : {}),
      }),
    }),
  /** One server transaction: mint the identical replacement, revoke the old (GRPH-1310). */
  rotateApiKey: (id: string, expiresInDays: number | null) =>
    request<ApiKeyCreated>(`/api-keys/${id}/rotate`, {
      method: "POST",
      body: JSON.stringify({ expires_in_days: expiresInDays }),
    }),
  revokeApiKey: (id: string) => request<void>(`/api-keys/${id}`, { method: "DELETE" }),

  /** One check for every diagram citation in a document (GRPH-2705). A non-2xx is
   *  "could not check", which the caller must not read as resolved or unresolved. */
  resolveDiagramCitations: (projectId: string, citations: string[]) =>
    request<DiagramCitationBatch>("/documents/citations/resolve", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, citations }),
    }),

  prds: (projectId?: string) =>
    request<PrdSummary[]>(`/prds${projectId ? `?project_id=${projectId}` : ""}`),
  prd: (id: string) => request<Prd>(`/prds/${id}`),
  prdRenumbers: (id: string) =>
    request<PrdRenumberNotice[]>(`/prds/${encodeURIComponent(id)}/renumbers`),
  dismissPrdRenumber: (id: string, noticeId: number) =>
    request<{ dismissed: boolean }>(
      `/prds/${encodeURIComponent(id)}/renumbers/${noticeId}/dismiss`,
      { method: "POST" },
    ),
  /** GRPH-2307: the PRD's watcher opt-in, and whether this person may switch it. */
  prdWatcherOptIn: (id: string) =>
    request<WatcherOptIn>(`/prds/${encodeURIComponent(id)}/watcher-opt-in`),
  /** A person's opt-in (P115 D2). Opting out clears merge on the server; `merge` left out is unchanged. */
  setPrdWatcherOptIn: (id: string, body: { opt_in: boolean; merge?: boolean }) =>
    request<Prd>(`/prds/${encodeURIComponent(id)}/watcher-opt-in`, { method: "PUT", body: JSON.stringify(body) }),
  prdCoverage: (id: string) => request<PrdCoverage>(`/prds/${id}/coverage`),
  // GRPH-80: mechanical completeness + coverage gaps. Does not call the chat model.
  prdEvaluate: (id: string) => request<PrdEval>(`/prds/${id}/evaluate`),
  // LLM ambiguity/testability on top of the mechanical pass. Advisory; never mutates.
  prdEvaluateAsk: (id: string) =>
    request<PrdEval>(`/prds/${id}/evaluate`, { method: "POST" }),
  // GRPH-235: the prototype handoff. Emit returns the paste-ready prompt-pack and
  // records the ask; verdict carries the human's reading back into the grill with the
  // screenshot's URL, and only PROPOSES the high→low flip.
  prdPrototypeEmit: (id: string, body: { item_id: string; dimension?: string; note?: string }) =>
    request<PrototypeEmitOut>(`/prds/${id}/grill/prototype`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  prdPrototypeVerdict: (
    id: string,
    body: { item_id: string; attachment_id: string; verdict: string; dimension?: string },
  ) =>
    request<PrototypeVerdictOut>(`/prds/${id}/grill/prototype/verdict`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  decomposePrd: (id: string, create: boolean) =>
    request<{ prd_id: string; proposals: { section: string; title: string }[]; created: string[] }>(
      `/prds/${id}/decompose?create=${create}`,
      { method: "POST" },
    ),
  createPrd: (projectId: string, title: string, template = "standard", body?: string) =>
    request<Prd>("/prds", {
      method: "POST",
      body: JSON.stringify({ title, template, project_id: projectId, body }),
    }),
  updatePrd: (id: string, body: { title?: string; status?: PrdStatus; body?: string }) =>
    request<Prd>(`/prds/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  requestRebaseline: (id: string, body: { reason_type: string; reason: string }) =>
    request<Prd>(`/prds/${encodeURIComponent(id)}/rebaseline`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  prdVersions: (id: string) => request<PrdVersion[]>(`/prds/${id}/versions`),
  // The Specs library (GRPH-1318). One list. The text filter is not this call.
  specLibrary: (projectId: string) =>
    request<SpecLibrary>(`/specs/library?project_id=${encodeURIComponent(projectId)}`),
  /** Full-text search over the library (GRPH-3000): the REST form of `search_docs`. No
   *  `kinds` means the server default, PRD baselines and draft PRDs. */
  specSearch: (projectId: string, q: string, kinds: SpecSearchKind[] = []) =>
    request<SpecSearch>(
      `/specs/search?project_id=${encodeURIComponent(projectId)}&q=${encodeURIComponent(q)}` +
        (kinds.length ? `&kinds=${encodeURIComponent(kinds.join(","))}` : "")),
  /** The spec's Security review section (GRPH-3470, GRPH-3472). */
  specSecurityReview: (projectId: string, slug: string) =>
    request<SpecSecurityReview>(
      `/specs/${encodeURIComponent(slug)}/security-review?project_id=${encodeURIComponent(projectId)}`),
  /** GRPH-3476/GRPH-3477: the security review level and how often findings were marked right. */
  specReviewLevel: (projectId: string) =>
    request<SpecReviewLevel>(`/specs/reviews/level?project_id=${encodeURIComponent(projectId)}`),
  /** What enforce would hold now, for every live spec (GRPH-3795). */
  specEnforceHolds: (projectId: string) =>
    request<{ holds: string[] }>(`/specs/reviews/enforce-holds?project_id=${encodeURIComponent(projectId)}`),
  setSpecReviewLevel: (projectId: string, level: SpecReviewLevel["level"]) =>
    request<SpecReviewLevel>("/specs/reviews/level", {
      method: "PUT", body: JSON.stringify({ project_id: projectId, level }) }),
  rateSpecFinding: (projectId: string, slug: string, findingId: string, rating: string) =>
    request<SpecSecurityFinding>(
      `/specs/${encodeURIComponent(slug)}/security-review/findings/${encodeURIComponent(findingId)}/rating`,
      { method: "POST", body: JSON.stringify({ project_id: projectId, rating }) }),
  acceptSpecVerdictRisk: (projectId: string, slug: string, rule: string, reason: string, until: string) =>
    request<{ rule: string; until: string }>(
      `/specs/${encodeURIComponent(slug)}/security-review/verdicts/accept`,
      { method: "POST", body: JSON.stringify({ project_id: projectId, rule, reason, until }) }),
  /** The Stack ids a box can be linked to with `%% stack <box>: <id>` (GRPH-3460). */
  specStackIds: (projectId: string) =>
    request<{ ids: SpecStackId[] }>(`/specs/stack-ids?project_id=${encodeURIComponent(projectId)}`),
  /** A live spec's Evidence tab (GRPH-3464). Reads only. */
  specDesignEvidence: (projectId: string, slug: string) =>
    request<SpecDesignEvidence>(`/specs/${encodeURIComponent(slug)}/evidence?project_id=${encodeURIComponent(projectId)}`),
  /** The trails and the causes nobody has decided (GRPH-3736). Reads only. */
  specCauses: (projectId: string) =>
    request<SpecCauses>(`/specs/causes?project_id=${encodeURIComponent(projectId)}`),
  /** Confirm a cause, or say "That's not the cause" — a signed-in person only (GRPH-3736). */
  specCauseDecide: (projectId: string, gap: { kind: string; key: string }, decision: "confirmed" | "rejected") =>
    request<unknown>(`/specs/causes/decide`, { method: "POST", body: JSON.stringify({ project_id: projectId, ...gap, decision }) }),
  /** File a confirmed prompt issue; with a report offered it returns `{filed:false, report_offer}` unless `local`. */
  specCauseFile: (projectId: string, gap: { kind: string; key: string }, local = false) =>
    request<{ filed: boolean; item_id?: string; report_offer?: SpecCauseReportOffer }>(`/specs/causes/file`, { method: "POST", body: JSON.stringify({ project_id: projectId, ...gap, local }) }),
  /** File a confirmed PRD gap: a ticket on the section, or a fix on the line when the PRD is closed. */
  specCauseFilePrd: (projectId: string, gap: { kind: string; key: string }) =>
    request<{ filed: boolean; item_id?: string }>(`/specs/causes/file-prd`, { method: "POST", body: JSON.stringify({ project_id: projectId, ...gap }) }),
  /** Send the report the person read to Graphban, with exactly the text given. */
  specCauseReport: (projectId: string, gap: { kind: string; key: string }, title: string, detail: string) =>
    request<{ sent: boolean; request_id?: string }>(`/specs/causes/report`, { method: "POST", body: JSON.stringify({ project_id: projectId, ...gap, title, detail }) }),
  /** The counts the console is sent, and each live spec's things to do (GRPH-3464). */
  specDesignSummary: (projectId: string) =>
    request<SpecDesignSummary>(`/specs/design-summary?project_id=${encodeURIComponent(projectId)}`),
  /** Record "still correct at this commit" on the live version as the signed-in person; no new version. */
  specReview: (projectId: string, slug: string, commit: string) =>
    request<SpecCurrency>("/specs/review", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, slug, commit }),
    }),
  /** Does the live design match the recorded Stack map (GRPH-3460). Counts only when `measured`. */
  specMatch: (projectId: string) =>
    request<SpecMatch>(`/specs/match?project_id=${encodeURIComponent(projectId)}`),
  // The Spec reader (GRPH-1319). Writes go to the services that own each record.
  specPrd: (projectId: string, id: string) =>
    request<SpecPrdFacts>(`/specs/prds/${id}?project_id=${encodeURIComponent(projectId)}`),
  specPreamble: (projectId: string) =>
    request<SpecPreamble>(`/specs/preamble?project_id=${encodeURIComponent(projectId)}`),
  putPreamble: (projectId: string, body: string, citesPrdId: string) =>
    request<SpecPreamble>("/specs/preamble", {
      method: "PUT",
      body: JSON.stringify({ project_id: projectId, body, cites_prd_id: citesPrdId }),
    }),
  /** One reference document for the reader (GRPH-2998). Read-only; 404 outside this project. */
  specDocument: (projectId: string, docId: string) =>
    request<SpecReferenceDocument>(
      `/specs/documents/${encodeURIComponent(docId)}?project_id=${encodeURIComponent(projectId)}`),
  /** Accept a system-spec idea as built, as the signed-in person (GRPH-3269).
   *  The reply is the new locked row; the reader opens that id (GRPH-3391). */
  acceptSpec: (projectId: string, slug: string, commit: string) =>
    request<SpecIdeaWrite>("/specs/accept", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, slug, commit }),
    }),
  /** Start a user flow, logic flow or architecture diagram from a mind map branch or a board
   *  section (GRPH-3255). The reply is the new idea, which cites the source document; the
   *  source is read, never written. Same write permission as saving an idea. */
  startFlow: (projectId: string, body: { doc_id: string; branch: string; kind: string }) =>
    request<SpecIdeaWrite>("/specs/ideas/start-flow", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, ...body }),
    }),
  /** Save a system-spec idea as the signed-in person (GRPH-3256). `base` is the
   *  `spec_version` the edit was made from; a stale one is refused naming the newer
   *  version. A changed save is a new row, so the reply's `id` opens what was stored. */
  putIdea: (projectId: string, body: { slug: string; title: string; body: string; base: string; create?: boolean }) =>
    request<SpecIdeaWrite>("/specs/ideas", {
      method: "PUT",
      body: JSON.stringify({ project_id: projectId, ...body }),
    }),
  /** Save a system-spec draft of one PRD as the signed-in person (GRPH-3273). */
  putDraft: (projectId: string, body: { slug: string; title: string; body: string; prd_id: string; base: string }) =>
    request<SpecIdeaWrite>("/specs/drafts", {
      method: "PUT",
      body: JSON.stringify({ project_id: projectId, ...body }),
    }),
  /** Link an idea to a PRD as the signed-in person (GRPH-3273): it becomes a draft. */
  linkSpec: (projectId: string, slug: string, prdId: string) =>
    request<SpecIdeaWrite>("/specs/link", {
      method: "POST",
      body: JSON.stringify({ project_id: projectId, slug, prd_id: prdId }),
    }),
  /** The contract on one project link, as `get_contract` returns it. Either end may read it. */
  linkContract: (linkId: string) =>
    request<SpecContract>(`/project-links/${encodeURIComponent(linkId)}/contract`),
  /** Write the contract on a link (GRPH-3014). The owning end stores a version; the linking
   *  end files the text as a fix on the owner, and `filed` names that item. */
  putLinkContract: (linkId: string, body: string) =>
    request<ContractWriteResult>(`/project-links/${encodeURIComponent(linkId)}/contract`, {
      method: "PUT",
      body: JSON.stringify({ body }),
    }),
  specDesignSet: (setId: string) => request<SpecDesignSet>(`/specs/design-sets/${setId}`),
  compileScreen: (setId: string, screen?: string) =>
    request<SpecDesignSet>(`/specs/design-sets/${setId}/compile`, {
      method: "POST",
      body: JSON.stringify(screen ? { screen } : {}),
    }),
  snapshotPrd: (id: string, note: string) =>
    request<Prd>(`/prds/${id}/versions`, { method: "POST", body: JSON.stringify({ note }) }),
  linkPrd: (id: string, itemId: string, add: boolean) =>
    request<Prd>(`/prds/${id}/link`, { method: "POST", body: JSON.stringify({ item_id: itemId, add }) }),
  prdRequests: (id: string) => request<PrdLinkedRequest[]>(`/prds/${id}/requests`),
  prdRequestSuggestions: (id: string) =>
    request<PrdRequestSuggestions>(`/prds/${id}/request-suggestions`),
  linkPrdRequest: (id: string, requestId: string) =>
    request<unknown>(`/prds/${id}/requests`, { method: "POST", body: JSON.stringify({ request_id: requestId }) }),
  unlinkPrdRequest: (id: string, requestId: string) =>
    request<unknown>(`/prds/${id}/requests/${requestId}`, { method: "DELETE" }),
  prdAi: (id: string, command: string) =>
    request<{ text: string }>(`/prds/${id}/ai`, {
      method: "POST",
      body: JSON.stringify({ command }),
    }),
  grillState: (id: string) => request<GrillState>(`/prds/${id}/grill`),

  intentDiff: (id: string) => request<IntentDiff>(`/prds/${id}/intent-diff`),
  // Delivery acceptance (PRD-12). `close-report` reads the ORIGINAL baseline, which is
  // why it is the spine of the reviewer view: a section a rebaseline removed does not
  // exist in the governing one, so no other surface can show it was cut.
  closeReport: (id: string) => request<CloseReport>(`/prds/${id}/close-report`),
  /** The stored final check of a PRD against the reviewed specs it changes (GRPH-3475). */
  prdFinalCheck: (id: string) =>
    request<PrdFinalCheck>(`/prds/${encodeURIComponent(id)}/final-check`),
  /** Whether a PRD can close and what the person closing must decide (GRPH-3475). */
  closeReadiness: (id: string) =>
    request<CloseReadiness>(`/prds/${encodeURIComponent(id)}/close-readiness`),
  /** A person closes a PRD: a disposition per section with nothing delivered, and a decision
   *  per final-check rule that differs or was not verified. Only a person's session may. */
  closePrd: (id: string, body: ClosePrdBody) =>
    request<unknown>(`/prds/${encodeURIComponent(id)}/close`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** GRPH-3388: a person says a version a closed PRD produced is live. The server stores only a
   *  true answer, so the page offers "Mark live" and never asks a question it cannot record. */
  answerSpecLive: (id: string, answers: Record<string, boolean>) =>
    request<unknown>(`/prds/${encodeURIComponent(id)}/spec-live`, {
      method: "POST",
      body: JSON.stringify({ answers }),
    }),
  prdCompleteness: (id: string) => request<PrdCompleteness>(`/prds/${id}/completeness`),
  prdEvidence: (id: string) => request<EvidenceRollup>(`/prds/${id}/evidence`),
  auditCoverage: (id: string) => request<AuditCoverage>(`/prds/${id}/audit-coverage`),

  grillDefer: (id: string, dimension: string, reason: string) =>
    request<GrillState>(`/prds/${id}/grill/defer`, {
      method: "POST",
      body: JSON.stringify({ dimension, reason }),
    }),

  grillApply: (id: string, history: GrillMessage[]) =>
    request<{ body: string; decisions_captured: number }>(`/prds/${id}/grill/apply`, {
      method: "POST",
      body: JSON.stringify({ history }),
    }),
  async grillStream(
    id: string,
    message: string,
    history: GrillMessage[],
    onDelta: (text: string) => void,
    retry = true,
  ): Promise<void> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const res = await fetch(`/api/prds/${id}/grill/stream`, {
      method: "POST",
      headers,
      body: JSON.stringify({ message, history }),
    });
    if (res.status === 401 && retry && (await refresh())) {
      return this.grillStream(id, message, history, onDelta, false);
    }
    if (!res.ok || !res.body) throw new Error(`grill stream failed: ${res.status}`);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const event = frame.match(/^event: (.*)$/m)?.[1];
        const data = frame.match(/^data: ([\s\S]*)$/m)?.[1];
        if (event === "delta" && data !== undefined) onDelta(JSON.parse(data).text);
      }
    }
  },

  // ── In-app AI assistant (AL-175) ──────────────────────────────────────────
  assistantThreads: (projectId: string, entityType: string, entityId: string) =>
    request<AssistantThread[]>(
      `/assistant/threads?project_id=${projectId}&entity_type=${entityType}&entity_id=${encodeURIComponent(entityId)}`,
    ),
  createAssistantThread: (body: { project_id: string; entity_type: string; entity_id: string; provider?: string }) =>
    request<AssistantThread>("/assistant/threads", { method: "POST", body: JSON.stringify(body) }),
  getAssistantThread: (id: string) => request<AssistantThreadDetail>(`/assistant/threads/${id}`),
  assistantProviders: (projectId: string) =>
    request<{ providers: AssistantProvider[] }>(`/assistant/providers?project_id=${projectId}`),
  setThreadModel: (id: string, provider: string, model: string) =>
    request<AssistantThread>(`/assistant/threads/${id}/model`, {
      method: "POST",
      body: JSON.stringify({ provider, model }),
    }),
  applyAction: (id: string) =>
    request<{ status: string; result: string }>(`/assistant/actions/${id}/apply`, { method: "POST" }),
  rejectAction: (id: string) =>
    request<{ status: string }>(`/assistant/actions/${id}/reject`, { method: "POST" }),
  revertAction: (id: string) =>
    request<{ status: string; result: string }>(`/assistant/actions/${id}/revert`, { method: "POST" }),

  /** Stream one assistant turn over SSE, dispatching each event to a handler. */
  async assistantStream(
    threadId: string,
    message: string,
    handlers: {
      onDelta?: (text: string) => void;
      onToolCall?: (c: { id: string; name: string; input: Record<string, unknown> }) => void;
      onToolResult?: (r: { id: string; content: string; is_error: boolean }) => void;
      onProposed?: (a: ProposedAction) => void;
      onError?: (message: string) => void;
    },
    retry = true,
  ): Promise<void> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const res = await fetch(`/api/assistant/threads/${threadId}/message`, {
      method: "POST",
      headers,
      body: JSON.stringify({ message }),
    });
    if (res.status === 401 && retry && (await refresh())) {
      return this.assistantStream(threadId, message, handlers, false);
    }
    if (!res.ok || !res.body) throw new Error(`assistant stream failed: ${res.status}`);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const event = frame.match(/^event: (.*)$/m)?.[1];
        const data = frame.match(/^data: ([\s\S]*)$/m)?.[1];
        if (data === undefined) continue;
        if (event === "delta") handlers.onDelta?.(JSON.parse(data).text);
        else if (event === "tool_call") handlers.onToolCall?.(JSON.parse(data));
        else if (event === "tool_result") handlers.onToolResult?.(JSON.parse(data));
        else if (event === "proposed_action") handlers.onProposed?.(JSON.parse(data));
        else if (event === "error") handlers.onError?.(JSON.parse(data).message);
      }
    }
  },

  dashboard: (projectId?: string) =>
    request<DashboardData>(`/dashboard${projectId ? `?project_id=${projectId}` : ""}`),
  roadmap: (projectId?: string) =>
    request<RoadmapPhase[]>(`/roadmap${projectId ? `?project_id=${projectId}` : ""}`),
  /** The PRD lane board (GRPH-2345): every PRD in Now, Next, Later or Shipped. */
  roadmapLanes: (projectId?: string) =>
    request<RoadmapLanes>(`/roadmap?view=lanes${projectId ? `&project_id=${projectId}` : ""}`),
  links: (projectId?: string) =>
    request<GraphLink[]>(`/links${projectId ? `?project_id=${projectId}` : ""}`),
  mcpTools: () => request<{ live: number; tools: McpToolInfo[] }>("/mcp/tools"),
  events: (q: EventsQuery = {}) => request<EventPage>(`/events?${eventsQuery(q)}`),

  platform: (projectId: string) => request<PlatformConfig>(`/platform${projectQuery(projectId)}`),
  /** Derived architecture map of the running system (GRPH-1034). */
  stack: (projectId: string) =>
    request<StackTopology>(`/platform/stack${projectQuery(projectId)}`),
  /** Download the current Stack map as Markdown or JSON (GRPH-3277). */
  downloadStackExport: (projectId: string, format: "markdown" | "json") =>
    requestText(`/platform/stack/export${projectQuery(projectId)}&format=${encodeURIComponent(format)}`),
  /** The rule registry placed on the Rules map's fixed stages (GRPH-1156). */
  rulesFlow: (projectId: string) => request<RulesFlow>(`/rules/flow${projectQuery(projectId)}`),
  /** Every library rule's effective toggle, each value with its source and the org lock (GRPH-1262). */
  ruleToggles: (projectId: string) => request<RuleToggles>(`/rules/toggles${projectQuery(projectId)}`),
  /** A project's own value. A person's write: refused naming `rules.org_lock_holds` when locked. */
  setRuleToggle: (projectId: string, ruleId: string, body: RuleToggleWrite) =>
    request<RuleToggle>(`/rules/toggles/${encodeURIComponent(ruleId)}${projectQuery(projectId)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** Open rule proposals (GRPH-1775). */
  ruleProposals: (projectId: string, status = "open") =>
    request<import("@/lib/types").RuleProposal[]>(
      `/projects/${encodeURIComponent(projectId)}/rules/proposals?status=${encodeURIComponent(status)}`,
    ),
  /** A person adopts one or several proposals under one reason; a loosening is refused in a batch. */
  adoptRuleProposals: (projectId: string, proposalIds: number[], reason: string) =>
    request<import("@/lib/types").RuleProposal[]>(`/projects/${encodeURIComponent(projectId)}/rules/proposals/adopt`, {
      method: "POST",
      body: JSON.stringify({ proposal_ids: proposalIds, reason }),
    }),
  /** Import runs and their reports (GRPH-1951). */
  importRuns: (projectId: string) =>
    request<import("@/lib/types").ImportRunSummary[]>(`/projects/${encodeURIComponent(projectId)}/rules/import-runs`),
  importRun: (projectId: string, runId: number) =>
    request<import("@/lib/types").ImportRunReport>(`/projects/${encodeURIComponent(projectId)}/rules/import-runs/${runId}`),
  importRecommendation: (projectId: string, runId?: number) =>
    request<import("@/lib/types").ImportRecommendation>(
      `/projects/${encodeURIComponent(projectId)}/rules/recommendation${runId != null ? `?run_id=${runId}` : ""}`,
    ),
  adoptImportRun: (projectId: string, runId: number, findingIds: number[], reason: string) =>
    request<import("@/lib/types").RuleProposal[]>(
      `/projects/${encodeURIComponent(projectId)}/rules/import-runs/${runId}/adopt`,
      { method: "POST", body: JSON.stringify({ finding_ids: findingIds, reason }) },
    ),
  dismissRuleProposal: (projectId: string, proposalId: number, reason: string) =>
    request<import("@/lib/types").RuleProposal>(
      `/projects/${encodeURIComponent(projectId)}/rules/proposals/${proposalId}/dismiss`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  /** A person promotes an observing rule to active, with a reason (GRPH-1777). */
  promoteRule: (projectId: string, ruleId: string, reason: string) =>
    request<RuleToggle>(
      `/projects/${encodeURIComponent(projectId)}/rules/${encodeURIComponent(ruleId)}/promote`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  /** A project owner/admin removes a custom rule with a reason (GRPH-1939). Would-have rows and history stay. */
  removeCustomRule: (projectId: string, ruleId: string, reason: string) =>
    request<{ rule_id: string; project_id: string; removed: boolean; state: string; reason: string; org_rule_holds: boolean }>(
      `/projects/${encodeURIComponent(projectId)}/rules/custom/${encodeURIComponent(ruleId)}/remove`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  /** The would-have rows of one rule. */
  ruleObservations: (projectId: string, ruleId: string) =>
    request<import("@/lib/types").RuleObservation[]>(
      `/projects/${encodeURIComponent(projectId)}/rules/${encodeURIComponent(ruleId)}/observations`,
    ),
  ruleGuidance: (projectId: string, status = "adopted") =>
    request<import("@/lib/types").RuleGuidance[]>(
      `/projects/${encodeURIComponent(projectId)}/rules/guidance?status=${encodeURIComponent(status)}`,
    ),
  /** A person adopts or dismisses open guidance (GRPH-2137). The server takes no body. */
  decideRuleGuidance: (projectId: string, guidanceId: number, decision: "adopt" | "dismiss") =>
    request<import("@/lib/types").RuleGuidance>(
      `/projects/${encodeURIComponent(projectId)}/rules/guidance/${guidanceId}/${decision}`,
      { method: "POST" },
    ),
  customRules: (projectId: string) =>
    request<import("@/lib/types").CustomRule[]>(`/projects/${encodeURIComponent(projectId)}/rules/custom`),
  /** The rule primitive contract (GRPH-1773): the primitives, their stage and params. */
  rulePrimitiveContract: () => request<import("@/lib/types").RulePrimitiveContract>(`/rules/contract`),
  /** A project admin writes a custom rule; it holds at once (GRPH-1774). Refusals are the server's words. */
  createCustomRule: (projectId: string, body: import("@/lib/types").CustomRuleWrite) =>
    request<import("@/lib/types").CustomRule>(`/projects/${encodeURIComponent(projectId)}/rules/custom`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** Several of a project's own values under one reason, all-or-nothing (GRPH-1594). A refusal
   *  names the rule it refused (`<rule_id>: ...`) and nothing was saved. */
  setRuleToggles: (projectId: string, body: RuleToggleBatchWrite) =>
    request<RuleToggleBatchOut>(`/rules/toggles${projectQuery(projectId)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** Measured effect of one library rule (caught, escapes before/after, cost). Reads only. */
  ruleEffect: (projectId: string, ruleId: string) =>
    request<RuleEffect>(`/rules/effect${projectQuery(projectId)}&rule_id=${encodeURIComponent(ruleId)}`),
  /** The pack's profiles and this project's applied level (GRPH-1609). Reads only. */
  ruleProfiles: (projectId: string) => request<RuleProfiles>(`/rules/profiles${projectQuery(projectId)}`),
  /** How the project differs from one profile; turning a pinned-on rule off is `weakening`. */
  ruleProfileDrift: (projectId: string, profileId: string) =>
    request<RuleProfileDrift>(`/rules/profiles/${encodeURIComponent(profileId)}/drift${projectQuery(projectId)}`),
  /** Applied profiles the loaded pack has a newer version of, with the diff. Reads only. */
  ruleProfileUpdates: (projectId: string) =>
    request<RuleProfileUpdates>(`/rules/profiles/updates${projectQuery(projectId)}`),
  /** Apply a profile to this project: a person's act with one reason. Excepted rules stay as
   *  they are; with `skip_locked` the org-locked rules are skipped rather than refusing the lot. */
  applyRuleProfile: (projectId: string, profileId: string, body: RuleProfileApplyWrite) =>
    request<RuleProfileApplyOut>(`/rules/profiles/${encodeURIComponent(profileId)}/apply${projectQuery(projectId)}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** Accept the offered newer version; the server carries the last apply's exceptions and skips locked rules. */
  acceptRuleProfileUpdate: (projectId: string, profileId: string, body: { reason: string; version: string | null }) =>
    request<RuleProfileApplyOut>(
      `/rules/profiles/${encodeURIComponent(profileId)}/updates/accept${projectQuery(projectId)}`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  /** Files each prefix or glob matches in the indexed code graph; `files` is null when it can't count. */
  pathCounts: (projectId: string, paths: string[]) =>
    request<PathCounts>(
      `/projects/${encodeURIComponent(projectId)}/paths/count?${paths.map((p) => `path=${encodeURIComponent(p)}`).join("&")}`,
    ),
  /** The open items these exclusive-area prefixes would serialise. Read-only. */
  exclusiveAreasPreview: (projectId: string, paths: string[]) =>
    request<SerialisationPreview>(
      `/rules/exclusive_areas/preview?project_id=${encodeURIComponent(projectId)}${paths.map((p) => `&path=${encodeURIComponent(p)}`).join("")}`,
    ),
  /** The project's memory write mode, a person's change with a reason (GRPH-1497). */
  setMemoryWriteMode: (projectId: string, body: { mode: string; reason: string }) =>
    request<Project>(`/projects/${encodeURIComponent(projectId)}/memory-write-mode`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** Unmapped refusals grouped and ranked over the last `days` by the server (GRPH-1195). */
  unmappedRefusals: (projectId: string, days = 7) =>
    request<UnmappedRefusals>(`/rules/refusals/unmapped${projectQuery(projectId)}&days=${days}`),
  /** "N of M refusal sites name their rule", as the build published it (GRPH-1192). */
  refusalCoverage: (projectId: string) =>
    request<RefusalCoverage>(`/rules/refusal-coverage${projectQuery(projectId)}`),
  /** Suggestions from the project's own evidence; `sources` says what was and wasn't read (GRPH-1160). */
  recommendedRules: (projectId: string) =>
    request<RecommendedRules>(`/rules/recommended${projectQuery(projectId)}`),
  dismissRecommendedRule: (projectId: string, suggestionId: string) =>
    request<void>(`/rules/recommended/${encodeURIComponent(suggestionId)}/dismiss${projectQuery(projectId)}`, {
      method: "POST",
    }),
  dismissedRecommendedRules: (projectId: string) =>
    request<RuleSuggestion[]>(`/rules/recommended/dismissed${projectQuery(projectId)}`),
  restoreRecommendedRule: (projectId: string, suggestionId: string) =>
    request<void>(`/rules/recommended/${encodeURIComponent(suggestionId)}/dismiss${projectQuery(projectId)}`, {
      method: "DELETE",
    }),
  /** Per-deployable code-health overlay (GRPH-1035). */
  stackHealth: (projectId: string) =>
    request<StackHealth>(`/platform/stack/health${projectQuery(projectId)}`),
  /** The kept dependency inventory: commit, time, totals, stale mark (GRPH-3186). */
  stackInventory: (projectId: string) =>
    request<StackInventory>(`/platform/stack/inventory${projectQuery(projectId)}`),
  /** The inventory document itself, authenticated; a replaced one is a 410 (GRPH-3186). */
  downloadStackInventory: (projectId: string, scanId: string) =>
    requestText(`/platform/stack/inventory/${encodeURIComponent(scanId)}${projectQuery(projectId)}`),
  updatePlatform: (projectId: string, body: Partial<PlatformConfig>) =>
    request<PlatformConfig>(`/platform${projectQuery(projectId)}`, { method: "PATCH", body: JSON.stringify(body) }),
  // PRD-43 D1: mint or rotate the ingest token. Returns the plaintext ONCE.
  mintIngestToken: (projectId: string) =>
    request<{ token: string; prefix: string }>(`/public/ingest-token${projectQuery(projectId)}`, { method: "POST" }),
  // PRD-43 D4: set per-surface flags (intake, form, roadmap, issues, requests, capture_identity).
  updateSurfaceFlags: (projectId: string, flags: Record<string, boolean>) =>
    request<PlatformConfig>(`/public/surface-flags${projectQuery(projectId)}`, { method: "PUT", body: JSON.stringify(flags) }),
  // PRD-43 D4: org-wide enable-all feedback (intake + form for every project).
  enableAllFeedback: (orgId: string) =>
    request<{ projects_updated: number; feedback_default_on: boolean }>(`/orgs/${orgId}/enable-all-feedback`, { method: "POST" }),
  aiProviders: () => request<{ providers: AiProvider[] }>("/platform/providers"),

  // ---- Credentials (PRD-25). Deployment-scoped: the project id in the query resolves the
  // SCOPE server-side (org under hosted multi-tenancy, the deployment otherwise). It is not a
  // filter — every credential the caller's scope owns comes back, which is the whole point of
  // the view that replaced the per-project provider table.
  credentials: (projectId: string) =>
    request<{ credentials: Credential[] }>(`/platform/credentials${projectQuery(projectId)}`),
  /** The caller's own scope default (GRPH-2119) — no project needed, and no scope can be named. */
  scopeDefaultCredential: () =>
    request<{ default: ScopeDefaultCredential | null }>("/platform/credentials/scope-default"),
  deciderRoles: (projectId: string) =>
    request<{ project_id: string; roles: DeciderRoleView[]; scorers?: Record<string, TierScorerView[]>;
              tier_cheap_models?: string[] }>(
      `/platform/credentials/decider-roles${projectQuery(projectId)}`),
  /** Point delegation.tier at a stored scorer whose gate passed; its numbers come from `s0`
   *  server-side (GRPH-2306). */
  pointTierScorer: (projectId: string, name: string) =>
    request<{ project_id: string; decider_roles: Record<string, unknown> }>(
      `/platform/credentials/decider-roles/tier-scorer${projectQuery(projectId)}`, {
        method: "PUT", body: JSON.stringify({ name }),
      }),
  /** Turn the project's delegation.tier pointer off (GRPH-2306). */
  clearTierScorer: (projectId: string) =>
    request<{ project_id: string; decider_roles: Record<string, unknown> }>(
      `/platform/credentials/decider-roles/tier-scorer${projectQuery(projectId)}`, { method: "DELETE" }),
  createCredential: (projectId: string, body: CredentialIn) =>
    request<{ id: string; state: string }>(`/platform/credentials${projectQuery(projectId)}`, {
      method: "POST", body: JSON.stringify(body),
    }),
  updateCredential: (projectId: string, id: string, body: Partial<CredentialIn>) =>
    request<{ id: string; state: string }>(`/platform/credentials/${id}${projectQuery(projectId)}`, {
      method: "PATCH", body: JSON.stringify(body),
    }),
  deleteCredential: (projectId: string, id: string) =>
    request<void>(`/platform/credentials/${id}${projectQuery(projectId)}`, { method: "DELETE" }),
  retryCredential: (projectId: string, id: string) =>
    request<{ id: string; state: string; last_error: string; validation_attempts: number }>(
      `/platform/credentials/${id}/retry${projectQuery(projectId)}`, { method: "POST" }),
  setScopeDefaults: (projectId: string, body: ScopeDefaults) =>
    request<ScopeDefaults & { scope: string }>(`/platform/credentials/defaults${projectQuery(projectId)}`, {
      method: "PUT", body: JSON.stringify(body),
    }),
  setProjectCredential: (projectId: string, body: { credential_id?: string | null; model_override?: string; decider_credential_id?: string | null }) =>
    request<{ project_id: string; credential_id: string | null; model_override: string; decider_credential_id: string | null }>(
      `/platform/credentials/project${projectQuery(projectId)}`, {
        method: "PUT", body: JSON.stringify(body),
      }),
  setProjectRoles: (projectId: string, roles: Record<string, { credential_id?: string; model_override?: string }>) =>
    request<{ project_id: string; chat_roles: Record<string, { credential_id?: string; model_override?: string }>; known_roles: string[] }>(
      `/platform/credentials/roles${projectQuery(projectId)}`, {
        method: "PUT", body: JSON.stringify({ roles }),
      }),
  startReindex: (projectId: string) =>
    request<{ started: { table: string; total: number }[] }>(`/platform/reindex${projectQuery(projectId)}`, {
      method: "POST",
    }),
  reindexStatus: (projectId: string) =>
    request<ReindexStatus>(`/platform/reindex${projectQuery(projectId)}`),
  saveProviders: (projectId: string, body: { active_chat_provider?: string; providers?: Record<string, ProviderConfigUpdate> }) =>
    request<PlatformConfig>(`/platform${projectQuery(projectId)}`, { method: "PATCH", body: JSON.stringify(body) }),
  /** The installations granted onto one project (GRPH-P136). GitHub is connected for a
   *  project only when a GitHub installation is listed here — never from the old
   *  `github_connected` / `github_account` strings, which no longer have a form. */
  projectInstallations: (projectId: string) =>
    request<{ project_id: string; installations: InstallationView[] }>(`/platform/installations${projectQuery(projectId)}`),
  gdriveConnect: (projectId: string, account: string, folder: string) =>
    request<PlatformConfig>(`/platform/gdrive/connect${projectQuery(projectId)}`, { method: "POST", body: JSON.stringify({ account, folder }) }),
  gdriveDisconnect: (projectId: string) =>
    request<PlatformConfig>(`/platform/gdrive/disconnect${projectQuery(projectId)}`, { method: "POST" }),
  gdriveSync: (projectId: string) =>
    request<SyncReport>(`/platform/gdrive/sync${projectQuery(projectId)}`, { method: "POST" }),
  // Sync storage on Specs (GRPH-1320): folder path, blob directory, index; row sync states.
  syncStorage: (projectId: string) =>
    request<SyncStorageStatus>(`/platform/sync-storage${projectQuery(projectId)}`),
  saveSyncStorage: (projectId: string, body: { folder_path?: string; blob_dir?: string }) =>
    request<SyncStorageStatus>(`/platform/sync-storage${projectQuery(projectId)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** `exportPaths` names export-only files a person chose to export again over a store edit. */
  runSyncStorage: (projectId: string, exportPaths?: string[]) =>
    request<SyncStorageStatus>(`/platform/sync-storage/run${projectQuery(projectId)}`, {
      method: "POST",
      ...(exportPaths && exportPaths.length ? { body: JSON.stringify({ export: exportPaths }) } : {}),
    }),
  // The box's publish destination (GRPH-1761). One pair for the deployment. The org admin
  // owns it while the box is linked; this save is the unlinked local path and branch.
  saveDestination: (body: { path: string; branch: string }) =>
    request<PublishDestination>("/sync/destination", { method: "PUT", body: JSON.stringify(body) }),
  // Turn git publishing on or off for this deployment (GRPH-1762). Box admin only; on runs one push.
  setPublishing: (enabled: boolean) =>
    request<PublishingAnswer>("/platform/sync-storage/publishing", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),

  // Local↔cloud sync link (AL-141). Status/link/unlink are instance-wide; push/purge/
  // export/import are per-project (the credential is resolved server-side).
  syncStatus: () => request<SyncStatus>("/sync/status"),
  // Toggle a specific project's graph-push opt-out — parameterized by project_id because the
  // Sync page scopes to any readable project, not only the globally-active one.
  syncSetGraph: (project_id: string, sync_graph: boolean) =>
    request<PlatformConfig>(`/platform?project_id=${encodeURIComponent(project_id)}`, {
      method: "PATCH",
      body: JSON.stringify({ sync_graph }),
    }),
  syncLink: (cloud_url: string, api_key: string, org: string) =>
    request<SyncStatus>("/sync/link", { method: "POST", body: JSON.stringify({ cloud_url, api_key, org }) }),
  syncLinkStart: (console_url: string) =>
    request<LinkStartResult>("/sync/link/start", { method: "POST", body: JSON.stringify({ console_url }) }),
  syncLinkPoll: () => request<LinkPollResult>("/sync/link/poll"),
  syncCloudProjects: () => request<CloudProjectsResult>("/sync/projects"),
  putProjectSync: (
    id: string,
    body: {
      sync_level?: string;
      cloud_permission?: string;
      create_in_org?: boolean;
      purge?: boolean;
      cloud_project_id?: string;
      cloud_project_tag?: string;
      share_details?: boolean;
    },
  ) => request<ProjectSyncResult>(`/sync/projects/${encodeURIComponent(id)}`, {
    method: "PUT", body: JSON.stringify(body),
  }),
  retryParked: (id: string) =>
    request<{ retried: number }>(`/sync/projects/${encodeURIComponent(id)}/retry-parked`, {
      method: "POST", body: "{}",
    }),
  syncBudget: () => request<SyncBudget>("/sync/budget"),
  putSyncBudget: (body: SyncBudget) =>
    request<SyncBudget>("/sync/budget", { method: "PUT", body: JSON.stringify(body) }),
  syncSaveProjectMap: (
    mappings: { local_project_id: string; cloud_project_id: string; cloud_project_tag?: string }[],
  ) =>
    request<{ mapping: unknown[] }>("/sync/projects", { method: "PUT", body: JSON.stringify({ mappings }) }),
  syncPushAll: () =>
    request<{ projects: ProjectPushResult[] }>("/sync/push", { method: "POST", body: JSON.stringify({}) }),
  syncUnlink: () => request<SyncStatus>("/sync/link", { method: "DELETE" }),
  syncOrg: () => request<SyncOrgOverview>("/sync/org"),
  syncPush: (project_id: string) =>
    request<{ project_id: string; pushed?: number; removed?: number; unchanged?: number; skipped?: boolean; reason?: string }>(
      "/sync/push", { method: "POST", body: JSON.stringify({ project_id }) }),
  syncPurge: (project_id: string) =>
    request<{ project_id: string; deleted_nodes?: number; deleted_edges?: number }>(
      "/sync/purge", { method: "POST", body: JSON.stringify({ project_id }) }),
  syncExport: (project_id: string) =>
    request<SyncBundle>(`/sync/export?project_id=${encodeURIComponent(project_id)}`),
  syncImport: (project_id: string, bundle: { nodes?: unknown[]; edges?: unknown[] }, prune: boolean) =>
    request<{ project_id: string; nodes_upserted: number; edges_upserted: number }>(
      "/sync/import", { method: "POST", body: JSON.stringify({ project_id, nodes: bundle.nodes ?? [], edges: bundle.edges ?? [], prune }) }),

  updateProject: (id: string, body: Partial<Project>) =>
    request<Project>(`/projects/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  /** Links this project is an end of, removed rows included (GRPH-2658). */
  projectLinks: (id: string) =>
    request<{ results: ProjectLinkView[] }>(`/projects/${encodeURIComponent(id)}/links`),
  /** Outgoing link. 403 detail names a missing write membership on the target. */
  createProjectLink: (id: string, toProjectId: string, ask?: ProjectLinkAsk) =>
    request<ProjectLink>(`/projects/${encodeURIComponent(id)}/links`, {
      method: "POST",
      body: JSON.stringify({ to_project_id: toProjectId, ...(ask ?? {}) }),
    }),
  /** The owner of the linked project answers a request (GRPH-3496). */
  answerProjectLink: (linkId: string, accept: boolean, actions?: { forward_actions: string[]; back_actions: string[] }) =>
    request<ProjectLink>(
      `/project-links/${encodeURIComponent(linkId)}/${accept ? "accept" : "decline"}`,
      { method: "POST", ...(accept && actions ? { body: JSON.stringify(actions) } : {}) },
    ),
  linkNegotiation: (linkId: string) =>
    request<LinkNegotiationRead>(`/project-links/${encodeURIComponent(linkId)}/negotiation`),
  /** Signs the text whose hash the person was shown; the server refuses when it has changed since (409). */
  signLinkContract: (linkId: string, contractHash: string) =>
    request<unknown>(`/project-links/${encodeURIComponent(linkId)}/negotiation/sign`, {
      method: "POST", body: JSON.stringify({ contract_hash: contractHash }) }),
  sendBackLinkContract: (linkId: string, note: string) =>
    request<unknown>(`/project-links/${encodeURIComponent(linkId)}/negotiation/send-back`, {
      method: "POST", body: JSON.stringify({ note }) }),
  answerLinkClause: (linkId: string, body: LinkAnswerBody) =>
    request<LinkAnswerResult>(`/project-links/${encodeURIComponent(linkId)}/negotiation/answer`, {
      method: "POST", body: JSON.stringify(body) }),
  putLinkActions: (linkId: string, direction: "forward" | "back", actions: string[]) =>
    request<{ actions: LinkActionState }>(`/project-links/${encodeURIComponent(linkId)}/actions`, {
      method: "PUT", body: JSON.stringify({ direction, actions }) }),
  projectLinkPage: (linkId: string) =>
    request<LinkPage>(`/project-links/${encodeURIComponent(linkId)}`),
  /** Either end may remove. Items already filed in the target stay. */
  removeProjectLink: (id: string, linkId: string) =>
    request<ProjectLink>(
      `/projects/${encodeURIComponent(id)}/links/${encodeURIComponent(linkId)}`,
      { method: "DELETE" },
    ),
  setPublishToOrg: (id: string, body: { specs?: boolean; item_digests?: boolean; stack_health?: boolean }) =>
    request<Project>(`/projects/${id}/publish-to-org`, { method: "PUT", body: JSON.stringify(body) }),
  /** GRPH-2406, GRPH-2726: the project's override for opting new approvals in to the standing watcher —
   * true, false, or null to inherit the org default. Owner or admin; changes no existing PRD. */
  setWatcherOptInOnApproval: (id: string, on: boolean | null) =>
    request<Project>(`/projects/${encodeURIComponent(id)}/watcher-opt-in-on-approval`, {
      method: "PUT",
      body: JSON.stringify({ on }),
    }),
  /** GRPH-3110: the arbiter switch and the questions it is started for. */
  arbiter: (id: string) => request<ArbiterState>(`/projects/${encodeURIComponent(id)}/arbiter`),
  /** GRPH-3110: turn the arbiter on or off. Owner or admin, signed in; an API key is refused. */
  setArbiter: (id: string, on: boolean) =>
    request<ArbiterState>(`/projects/${encodeURIComponent(id)}/arbiter`, {
      method: "PUT",
      body: JSON.stringify({ on }),
    }),
  /** GRPH-3424: follow the server, or set this project's own on or off. */
  setArbiterMode: (id: string, mode: "follow" | "on" | "off") =>
    request<ArbiterState>(`/projects/${encodeURIComponent(id)}/arbiter`, {
      method: "PUT",
      body: JSON.stringify({ mode }),
    }),
  /** GRPH-3424: the server's arbiter setting. */
  arbiterSetting: () => request<ArbiterSetting>("/settings/arbiter"),
  /** Server admin, signed in: change the server's switch, model or concurrency. */
  setArbiterSetting: (patch: { on?: boolean; model?: string; max_running?: number }) =>
    request<ArbiterSetting>("/settings/arbiter", { method: "PUT", body: JSON.stringify(patch) }),
  /** GRPH-3433: what the Arbiter page shows. */
  arbiterStatus: () => request<ArbiterStatus>("/settings/arbiter/status"),
  /** GRPH-3426: the watcher keys and what each machine reported. Server admin. */
  arbiterKeys: () => request<ArbiterKeyRow[]>("/settings/arbiter/keys"),
  /** Makes a watcher key; `plaintext` is in this reply and nowhere else. */
  makeArbiterKey: () =>
    request<ArbiterKeyRow & { plaintext: string }>("/settings/arbiter/keys", { method: "POST", body: JSON.stringify({}) }),
  /** Revoke one machine's key (the route that revokes arbiter watcher keys). */
  revokeArbiterKey: (keyId: string) =>
    request<void>(`/settings/arbiter/keys/${encodeURIComponent(keyId)}`, { method: "DELETE" }),
  /** GRPH-3200: turn "Look up industry standards" on or off. Owner or admin, signed in; an API key is refused. */
  setArbiterStandards: (id: string, standards: boolean) =>
    request<ArbiterState>(`/projects/${encodeURIComponent(id)}/arbiter`, {
      method: "PUT",
      body: JSON.stringify({ standards }),
    }),
  /** GRPH-3112: the agreement numbers, per question kind. */
  rulingsSummary: (id: string) =>
    request<RulingsSummary>(`/projects/${encodeURIComponent(id)}/rulings/summary`),
  members: (id: string) => request<Member[]>(`/projects/${id}/members`),

  chat: (message: string, projectId?: string) =>
    request<ChatResponse>("/agent/chat", {
      method: "POST",
      body: JSON.stringify({ message, project_id: projectId }),
    }),

  /** Stream a chat reply over SSE, invoking onDelta as tokens arrive. */
  async chatStream(
    message: string,
    handlers: { onDelta: (text: string) => void; onShards?: (shards: ShardHit[]) => void },
    projectId?: string,
    retry = true,
  ): Promise<void> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const res = await fetch("/api/agent/chat/stream", {
      method: "POST",
      headers,
      body: JSON.stringify({ message, project_id: projectId }),
    });
    if (res.status === 401 && retry && (await refresh())) {
      return this.chatStream(message, handlers, projectId, false);
    }
    if (!res.ok || !res.body) throw new Error(`stream failed: ${res.status}`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const event = frame.match(/^event: (.*)$/m)?.[1];
        const data = frame.match(/^data: ([\s\S]*)$/m)?.[1];
        if (!event || data === undefined) continue;
        if (event === "delta") handlers.onDelta(JSON.parse(data).text);
        else if (event === "shards") handlers.onShards?.(JSON.parse(data));
      }
    }
  },

  // ── Code structure graph ──────────────────────────────────────────────
  codeMap: (projectId?: string) =>
    request<CodeMap>(`/agent/code/map${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ""}`),
  codeNeighbors: (path: string, projectId?: string) =>
    request<CodeNeighbors>(
      `/agent/code/neighbors?path=${encodeURIComponent(path)}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ""}`,
    ),
  /**
   * Hubs, components and (given `a` and `b`) a shortest path — one read, because the service
   * was written to answer all three for this view. `edgeTypes` scopes every answer to the
   * edge kinds currently shown, so the panel cannot contradict the canvas beside it.
   */
  codeAnalysis: (opts: {
    projectId?: string;
    edgeTypes?: string[];
    limit?: number;
    a?: string;
    b?: string;
    /** Aborts the in-flight read when a newer target supersedes it, or Esc does. */
    signal?: AbortSignal;
  } = {}) => {
    const q = new URLSearchParams();
    if (opts.projectId) q.set("project_id", opts.projectId);
    // Omitted, never sent empty: `edge_types=` would ask for nothing and read as everything.
    if (opts.edgeTypes?.length) q.set("edge_types", opts.edgeTypes.join(","));
    if (opts.limit) q.set("limit", String(opts.limit));
    if (opts.a) q.set("a", opts.a);
    if (opts.b) q.set("b", opts.b);
    return request<CodeAnalysis>(`/agent/code/analysis?${q.toString()}`, { signal: opts.signal });
  },

  codeChat: (message: string, projectId?: string) =>
    request<CodeAnswer>("/agent/code", {
      method: "POST",
      body: JSON.stringify({ message, project_id: projectId }),
    }),

  // ── upstream "report an issue with Graphban" ───────────────────────
  upstreamConfig: () => request<{ enabled: boolean; target: string }>("/reports/upstream"),
  // `component` is required by the route (grph | gbc | gbr) — it names what the report is
  // about; a missing or unknown one answers 400 and nothing is sent.
  upstreamReport: (body: { component: UpstreamComponent; type: string; title: string; detail?: string }) =>
    request<{ ok: boolean; request_id: string | null; duplicates: unknown[] }>("/reports/upstream", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // ── item/request ↔ code bridge ────────────────────────────────────────
  codeForRef: (refId: string, projectId?: string) =>
    request<CodeForRefRow[]>(
      `/agent/code/for?ref_id=${encodeURIComponent(refId)}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ""}`,
    ),
  codeLink: (body: { ref_id: string; path: string; relation?: string }, projectId?: string) =>
    request<CodeRef>(`/agent/code/link${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ""}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  codeUnlink: (body: { ref_id: string; path: string; relation?: string }, projectId?: string) =>
    request<{ removed: number }>(`/agent/code/unlink${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ""}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /** Stream a code-graph answer over SSE. Emits a `nodes` event, then `delta`s, then `done`. */
  async codeChatStream(
    message: string,
    handlers: { onDelta: (text: string) => void; onNodes?: (nodes: CodeHit[]) => void },
    projectId?: string,
    retry = true,
  ): Promise<void> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
    const res = await fetch("/api/agent/code/stream", {
      method: "POST",
      headers,
      body: JSON.stringify({ message, project_id: projectId }),
    });
    if (res.status === 401 && retry && (await refresh())) {
      return this.codeChatStream(message, handlers, projectId, false);
    }
    if (!res.ok || !res.body) throw new Error(`stream failed: ${res.status}`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const event = frame.match(/^event: (.*)$/m)?.[1];
        const data = frame.match(/^data: ([\s\S]*)$/m)?.[1];
        if (!event || data === undefined) continue;
        if (event === "delta") handlers.onDelta(JSON.parse(data).text);
        else if (event === "nodes") handlers.onNodes?.(JSON.parse(data));
      }
    }
  },
};

export type { GitopsPatch, GitopsView, Status };

/** A document body's state in the Spec reader (GRPH-1319). Never a blank string standing in
 *  for "pending" or "unreadable": `body` is null unless `body_state` is `stored`. */
export type SpecBodyState = "stored" | "pending" | "unreadable" | "absent";

export interface SpecPrdFacts {
  prd_id: string;
  status: PrdStatus;
  version: string;
  content_hash: string;
  /** null = no baseline, which the reader labels; never an empty hash. */
  baseline_hash: string | null;
  baseline_version: string | null;
  design_set: SpecDesignSet | null;
  /** The spec versions this PRD's approval produced or relied on (GRPH-3261). */
  specs?: SpecPrdSpec[];
  /** Newest live draft of each spec this PRD currently holds (GRPH-3273). Empty: none. */
  drafts?: SpecPrdDraft[];
}

export interface SpecPrdDraft {
  id: string;
  slug: string;
  title: string;
  spec_version: string;
  base: string | null;
}

export interface SpecPrdSpec {
  project: string;
  slug: string;
  relation: "changes" | "relies";
  base: string | null;
  version: string | null;
  live_version: string | null;
  behind: number;
  /** Whether `live_version` is live. This is not the state of `version`. */
  live: boolean;
  /** State of `version`: approved, live or superseded. Empty when unread. */
  version_state: "approved" | "live" | "superseded" | "";
  /** Set when the Stack map this PRD cited was not fresh at approval: `stale` (last snapshot
   *  used) or `none` (no snapshot existed, and `version` is null). */
  stack_state?: "stale" | "none" | "";
  /** Document id of the recorded locked version, when the home project can be read. */
  id?: string | null;
}

export interface SpecScreen {
  screen: string;
  tier: string;
  tier_confirmed: boolean;
  /** none = no prompt yet; compiled = a candidate nobody accepted. */
  prompt: "none" | "compiled" | "accepted" | "stale";
  /** Why a compile of this screen would be refused now. Empty = compile is offered. */
  compile_refused: string[];
}

/** How a set aligns to its linked PRD. Absent on the payload = alignment is not available yet. */
export interface SpecAlignment {
  linked_prd: string | null;
  prd_passed: boolean;
  gaps: string[];
  functionally_complete: boolean;
  approved_to_build: boolean;
}

export interface SpecDesignSet {
  id: string;
  prd_id: string;
  status: string;
  stale_reason: string;
  constraints_hash: string;
  constraints_accepted: boolean;
  alignment?: SpecAlignment | null;
  preamble_version: number;
  body_state: SpecBodyState;
  body: string | null;
  screens: SpecScreen[];
  history: { constraints_hash: string; person: string; relayed_by: string; current: boolean }[];
}

export interface SpecPreamble {
  id: string;
  version: number;
  title: string;
  /** Null when the preamble cites no PRD; `prd_hash` is then null too. */
  cites_prd_id: string | null;
  prd_hash: string | null;
  content_hash: string;
  created_by: string;
  sections: { heading: string; text: string }[];
  body_state: SpecBodyState;
  body: string | null;
  history: { version: number; content_hash: string; created_by: string; governing: boolean }[];
  stale_sets: { id: string; prd_id: string; status: string; stale_reason: string; preamble_version: number }[];
}

/** File facts for one conflict on the Specs list. Neither body. */
export interface SpecLibraryConflict {
  ledger_hash: string;
  file_hash: string;
  file_name: string;
  byte_length: number;
  path: string;
}

/** One PRD on the Specs list. `baseline_hash` null means no baseline. `sync_state` is a row sync word. */
export interface SpecLibraryPrd {
  id: string;
  title: string;
  version: string;
  status: string;
  content_hash: string;
  baseline_hash: string | null;
  baseline_version: string | null;
  sync_state: string;
  conflict: SpecLibraryConflict | null;
}

/** The project preamble, slim. Null on the library when the project has none — not a 404. */
export interface SpecLibraryPreamble {
  id: string;
  title: string;
  version: number;
  content_hash: string;
}
/** What `POST /specs/ideas/start-flow` replies (GRPH-3255): the new idea as `put_idea`
 *  stores it — no PRD, never governing. `chunks` carry the seeded diagram's text. */
export interface SpecIdeaWrite {
  id: string;
  slug: string;
  title: string;
  status: string;
  prd_id: string | null;
  governing: boolean;
  version: number;
  content_hash: string;
  /** The stored row's `major.minor` (GRPH-3261); older servers leave it out. */
  spec_version?: string;
  chunks: { heading: string; text: string }[];
}

/** One reference document as the reader shows it (GRPH-2998). `body` is the text only when it
 *  hashes to the row; `sections` is what the row holds either way. `history` is every version
 *  of this title, oldest first; `current` marks the newest and `id` opens that version. */
export interface SpecReferenceDocument {
  id: string;
  kind: "reference" | "system_spec";
  slug?: string;
  title: string;
  version: number;
  content_hash: string;
  created_by: string;
  sections: { heading: string; text: string }[];
  body_state: SpecBodyState;
  body: string | null;
  history: { id: string; version: number; content_hash: string; created_by: string; current: boolean;
             status?: string; spec_version?: string; version_state?: string; prd_id?: string | null }[];
  /** GRPH-3261: a system spec's lifecycle — `idea`, `draft` or `approved` (locked) — its
   *  `major.minor` number, and the PRD it belongs to. Older servers leave them out. */
  status?: string;
  spec_version?: string;
  /** GRPH-3273: idea, draft, approved, live or superseded, from the server. */
  version_state?: string;
  prd_id?: string | null;
  /** GRPH-3008: what cites this document (any version). Null while the citation table is not
   *  built. Older servers leave both out. */
  cited_by?: CitedBy[] | null;
  cited_by_state?: CitedByState;
}

/** The contract on a project link, as `get_contract` returns it. `attached` false is "this link
 *  carries no contract" with a `reason`, and every document field is then null. The read
 *  carries the governing version only. `project_id` is the owning project. */
export interface SpecContract {
  attached: boolean;
  reason: string;
  id: string | null;
  version: number | null;
  content_hash: string | null;
  body: string | null;
  project_id: string | null;
  link_id: string | null;
}

/** What `PUT /project-links/{id}/contract` replies (GRPH-3014). `edited` is a new version
 *  stored by the owner; `filed` is the fix a proposal from the linking side became, else null. */
export interface ContractWriteResult {
  edited: boolean;
  reason: string;
  contract: SpecContract;
  filed: { id: string; project_id: string; title: string } | null;
}


/** A set-constraints row or a screen-prompt row. `status` is acceptance, or the prompt word. */
export interface SpecLibraryDocument {
  kind: "constraints" | "screen";
  set_id: string;
  prd_id: string;
  screen: string;
  title: string;
  status: string;
  hash: string;
  set_status: string;
}

/** A reference document or a link contract on the Specs list (GRPH-2997). No body. A
 *  reference's `prd_id` is the key of the PRD it is filed against, or null (GRPH-2999). A
 *  contract carries its link's ends and `owner`, true when this project holds the document. */
export type SpecLibraryOtherDocument =
  | { kind: "reference"; id: string; title: string; version: number; content_hash: string; prd_id: string | null }
  | {
      kind: "contract";
      id: string;
      title: string;
      version: number;
      content_hash: string;
      link_id: string;
      from_project_id: string;
      to_project_id: string;
      owner: boolean;
    };

/** The Specs page's one read. `conflict_ids` is sync conflicts only, not export or read failures. */
export interface SpecLibrary {
  prds: SpecLibraryPrd[];
  preamble: SpecLibraryPreamble | null;
  documents: SpecLibraryDocument[];
  conflict_ids: string[];
  /** Specs whose home is another deployment (GRPH-1677): read-only here. Absent on an older box. */
  remote_prds?: SpecLibraryRemotePrd[];
  /** Reference documents and link contracts (GRPH-2997). Absent on an older box. */
  documents_other?: SpecLibraryOtherDocument[];
  /** System-spec ideas: no PRD (GRPH-3257). Absent on an older box. Empty is none, not unread. */
  ideas?: SpecLibraryIdea[];
  /** System specs (GRPH-3271): each with its live version and any newer one. Absent on an older box. */
  specs?: SpecLibrarySpec[];
}

/** One system spec on the Diagrams tab. `live` is the version that describes the system today
 *  (null when none is live yet); `newer` is every approved or draft version past it. No body. */
export interface SpecLibrarySpec {
  kind: "system_spec";
  slug: string;
  title: string;
  /** The type tag: user-flow, auth-flow, logic-flow, architecture, data-model, mind-map, freeform. */
  diagram_type?: string;
  /** Every type the spec holds a diagram of; the type filter matches any of them. */
  diagram_types?: string[];
  live: { id: string; spec_version: string; content_hash: string } | null;
  newer: { id: string; spec_version: string; status: "approved" | "draft" }[];
}

/** One idea on the Specs list. No body. */
export interface SpecLibraryIdea {
  kind: "system_spec";
  id: string;
  slug: string;
  title: string;
  version: number;
  content_hash: string;
  status: string;
  /** The type tag; a missing tag counts as freeform. */
  diagram_type?: string;
  /** Every type the idea holds a diagram of; the type filter matches any of them. */
  diagram_types?: string[];
}

/** What `GET /specs/search` can be asked to search (GRPH-3000). `prd` is PRD baselines and
 *  `draft` is draft PRDs. `preamble`, `reference` and `contract` are searched only when named. */
export type SpecSearchKind = "prd" | "draft" | "design" | "preamble" | "reference" | "contract";

/** One search hit. `kind` says what the text is, so a reference document or a contract is
 *  never read as the spec. A PRD hit carries `prd_id` and `prd_key` (the key its row shows);
 *  any other hit carries `document_id`, and a contract hit its `link_id`. `heading` is the
 *  section the reader opens at, empty for text before the first heading. */
export interface SpecSearchHit {
  kind: string;
  status: string;
  heading: string;
  text: string;
  match: "vector" | "text";
  score: number;
  source_id: string;
  title?: string;
  prd_id?: string;
  prd_key?: string;
  document_id?: string;
  link_id?: string;
}

export interface SpecSearch {
  results: SpecSearchHit[];
  /** The kinds the server searched. */
  kinds: string[];
  /** Text matches `top_k` left out. */
  text_matches_cut: number;
  /** Set when nothing matched: what was excluded, in the server's words. */
  note?: string;
}

/** A spec owned by another deployment. `home` names it; `version` is the published hash. */
export interface SpecLibraryRemotePrd {
  id: string;
  title: string;
  home: string;
  version: string;
  read_only: true;
}

/** What one Drive sync run reports. The conflict record page reads it from router state. */
export interface SyncReport {
  folder: string;
  prds_dir: string;
  exported: string[];
  imported: string[];
  updated_db: string[];
  updated_file: string[];
  conflicts: string[];
  conflict_details?: ConflictDetail[];
  /** `failed` when a file write failed; the ledger row is left as it was. Not a conflict. */
  export_status?: "ok" | "failed";
  in_sync: number;
  /** Files the box could not read (permissions, corrupt bytes). Not conflicts, never blank bodies. */
  read_failures?: SyncReadFailure[];
  /** Export-only files (everything but PRDs/) a person edited in the store: not imported, and
   * not written over until a person exports them again (GRPH-3022). */
  store_changed?: SyncStoreChanged[];
}

export interface SyncStoreChanged {
  path: string;
  id: string;
  kind: string;
  title: string;
  version: number;
  ledger_hash: string;
  file_hash: string | null;
  /** Why the file could not be read, when it could not; empty otherwise. */
  error: string;
  state: "changed in the store, not imported";
}

export interface SyncReadFailure {
  file_name: string;
  path: string;
  error: string;
  /** The PRD whose file it is, when the last sync named it; null for a stray file. */
  prd_id: string | null;
}

/** One sync-storage path fact. `ok` false means the box cannot use it; `error` says why. */
export interface SyncPathFact {
  path: string;
  /** False: the default under SYNC_DIR is in effect. */
  configured: boolean;
  ok: boolean;
  writable: boolean;
  error: string;
  /** Folder only: where this project's files go, `<folder>/<project>`. */
  project_path?: string;
  /** Blob directory only: the default does not exist yet, and the first stored file creates it.
   *  `ok` is true then. Absent from a box older than GRPH-3155. */
  created_on_first_store?: boolean;
}

export type RowSyncState =
  | "in_sync"
  | "not_exported"
  | "ledger_changed"
  | "file_changed"
  | "conflict"
  | "read_failed"
  | "unknown";

export interface SyncStorageRow {
  prd_id: string;
  title: string;
  status: string;
  sync_state: RowSyncState;
  file_name: string;
  error: string;
}

/** The box's publish destination (GRPH-1761). Absent on a payload means it was not reported,
 * which is not the same as unconfigured. */
export interface PublishDestination {
  state: "configured" | "unconfigured";
  source: "org" | "local" | null;
  url: string;
  path: string;
  branch: string;
  /** Null: nothing was replaced. A value here is shown muted and is not the next publish target.
   * `url` is set when the replaced destination was the org's (an unlink or a changed URL). */
  previous: { path: string; url?: string; branch?: string } | null;
  /** The first empty field by its name (`url`, `path`, `branch`), null when both are set.
   * Absent on an older box: not reported. */
  missing?: "url" | "path" | "branch" | null;
  editable: boolean;
  publishing: boolean;
  /** `state` null: this box has not pulled. That is not `unknown`. */
  pull: { state: "ok" | "unknown" | "refused" | null; reason: string };
  code_remote_match: { checked: boolean; projects: { project_id: string; repo_url: string }[] };
}

/** The adapter that holds this box's documents (GRPH-3018), picked by `SPEC_STORE`: `local` or
 * `s3`. `endpoint` and `bucket` are present for `s3` only. It never carries a credential. */
export interface SyncStoreFact {
  adapter: string;
  endpoint?: string;
  bucket?: string;
}

export interface SyncStorageStatus {
  /** Omitted when this response did not name the store. That is "not reported", not local. */
  store?: SyncStoreFact;
  folder: SyncPathFact;
  blob_dir: SyncPathFact;
  index: { available: boolean; reason: string; chunks: number | null; mode: "vector" | "lexical" | null };
  rows: SyncStorageRow[];
  /** What a run would do, read without syncing. Null when the folder cannot be read. */
  report: SyncReport | null;
  last_run: { at: string | null; export_status: "ok" | "failed" | "not_run" | null; error: string };
  /** Present on the run response only: the report of the sync that just ran (null if it could not run). */
  run?: SyncReport | null;
  /** Omitted when this response did not carry a destination. That is "not reported", not unconfigured. */
  destination?: PublishDestination;
  /** The publication panel's facts (GRPH-1765). Omitted: not reported, which is not off. */
  publication?: PublicationFact;
}

/** The last publish result word (GRPH-P90). `not_run` until a push has finished. */
export type PublishResult =
  | "not_run"
  | "nothing_earned"
  | "already_published"
  | "published"
  | "remote_changed"
  | "version_differs"
  | "no_credential"
  | "rejected"
  | "rules_unknown"
  | "render_failed"
  | "unknown";

/** The four publish facts. The credential path is present only for a box admin on the box. */
export interface PublicationFact {
  destination: PublishDestination;
  publishing: { on: boolean; changed_by: "box_admin"; can_change: boolean; linked: boolean };
  credential: { set: boolean; mode: "file" | "git" | null; path?: string };
  last: { result: PublishResult; reason: string; at: string | null };
  /** Null: this box has never published. A failure does not clear it. */
  last_published: { commit: string; remote: string; branch: string; at: string | null } | null;
}

/** The answer to turning publishing on or off: the destination plus the push it ran, if any. */
export type PublishingAnswer = PublishDestination & { push: { result: string; reason?: string } | null };

/** One hash conflict from a sync report: facts only, neither body. */
export interface ConflictDetail {
  prd_id: string;
  status: string;
  ledger_hash: string;
  file_hash: string;
  file_name: string;
  byte_length: number;
  path: string;
}

/** An MCP client's authorization request, as the approval page read it from its web address
 *  (GRPH-3070). Passed back unchanged with the person's choice. */
export interface OAuthAuthorizeRequest {
  client_id: string;
  redirect_uri: string;
  response_type: string;
  scope: string;
  state: string | null;
  code_challenge: string | null;
  code_challenge_method: string | null;
  resource: string | null;
}

export type OAuthAccess = "read" | "write";

/** One connected MCP client (GRPH-3076): every row listed, the caller can end. */
export interface OAuthConnection {
  id: string;
  client_id: string;
  client_name: string;
  user_id: string;
  user_name: string;
  project_id: string;
  project_name: string;
  access: OAuthAccess;
  scope: string;
  created_at: string | null;
  last_used_at: string | null;
  approved_by_you: boolean;
}

/** What the approval page shows. `client_name` is the client's own and never verified. */
export interface OAuthConsent {
  client_id: string;
  client_name: string;
  client_name_verified: false;
  client_name_note: string;
  client_uri: string | null;
  redirect_uri: string;
  scopes_requested: string[];
  write_offered: boolean;
  default_access: OAuthAccess;
  projects: { id: string; name: string; tag: string; can_write: boolean }[];
}

export interface SpecSecurityFinding {
  id: string;
  severity: "critical" | "high" | "medium" | "low";
  summary: string;
  spec_part: string;
  confirmation: "test" | "reading" | "not confirmed";
  recommendation: string;
  state: "open" | "fixed" | "corrected" | "accepted";
  item_id: string | null;
  fixed_by_item: string | null;
  accepted_by: string | null;
  accepted_reason: string | null;
  accepted_until: string | null;
  rating?: "right" | "wrong" | "not useful" | null;
  details?: string;
}

export interface SpecReviewLevel {
  level: "off" | "advise" | "enforce";
  source: "person" | "default";
  set_by: string | null;
  set_at: string | null;
  ratings: { right: number; wrong: number; "not useful": number; unrated: number };
}

export interface SpecStackId { id: string; label: string; kind: string | null; link: string }

export interface SpecMatch {
  status: "measured" | "no_map" | "map_stale" | "incomplete";
  reason?: string;
  components?: {
    matched: string[]; recorded_not_drawn: string[]; drawn_not_recorded: string[];
    unlinked: string[]; unresolved: string[];
  };
  connections?: {
    matched: string[]; recorded_not_drawn: string[]; drawn_not_recorded: string[];
    unlinked: number; protocol_differences: { connection: string; drawn: string; recorded: string }[];
  };
  exceptions?: { off_map: { box: string; reason: string }[]; undrawn: { id: string; reason: string; in_map: boolean }[] };
  counts?: Record<string, number>;
}

export interface SpecCurrency {
  status: "current" | "changed" | "overdue" | "not_comparable";
  reviewed_at: string | null;
  added: string[];
  removed: string[];
  reason?: string;
}

export interface SpecApproval {
  slug: string;
  spec_version: string;
  status: "unreadable" | "unknown" | "by_author" | "commit_unverified" | "verified";
  approver: string | null;
  authors: (string | null)[];
  independent: boolean | null;
  commit: string;
  commit_state: "verified" | "unverified";
  commit_reason: string;
  unreadable_lines: number;
}

export type SpecRuleLevel = "enforce" | "observe" | "report";

export interface SpecRuleCheck {
  spec: string;
  rule: string;
  check: string | null;
  level: SpecRuleLevel;
  status: "passing" | "failing" | "stale" | "unchecked";
  reason: string;
}

export interface SpecTodo {
  key: string;
  action: string;
  why: string;
  who: "agent" | "person";
  blocking: boolean;
}

/** `GET /specs/{slug}/evidence` and the `evidence` of `get_document` on a live spec (GRPH-3464). */
export interface SpecDesignEvidence {
  slug: string;
  spec_version: string;
  approval: SpecApproval;
  currency: SpecCurrency;
  match: SpecMatch;
  labels: {
    status: "measured" | "incomplete";
    crossings: { connection: string; labelled: boolean; contradicted: boolean; auth?: string | null; transit: string | null }[];
    stores: { box: string; classes: string[]; labelled: boolean }[];
    counts: Record<string, number>;
  };
  rules: { rules: SpecRuleCheck[]; counts: Record<string, number> };
  security_review?: SpecEvidenceSecurity;
  project_head_sha?: string;
  todo: SpecTodo[];
  todo_count: number;
  blocking: boolean;
  /** What the server would refuse now, read from the same functions that refuse (GRPH-3795). */
  review_level?: "off" | "advise" | "enforce";
  holds?: { approval: string[]; signoff: string[] };
  differing_rules?: string[];
  levels?: Record<string, "report" | "observe" | "enforce">;
  /** Possible causes of the gaps, with their trails (GRPH-3736). Absent on an older server. */
  causes?: SpecCause[];
}

export interface SpecCauseDecision {
  decision: "confirmed" | "rejected";
  by: string;
  current: boolean;
  at: string | null;
  filed_item_id: string | null;
  reported_request_id: string | null;
}

export interface SpecCauseReportOffer { component: string; type: string; title: string; detail: string }

/** One possible cause with its trail (GRPH-3736). Only a possible cause until a person confirms it. */
export interface SpecCause {
  gap: { kind: "part" | "connection"; key: string };
  need: "spec" | "label";
  cause: string;
  tag: "Possible PRD gap" | "Possible prompt issue";
  possible: true;
  confirmed: boolean;
  trail_hash: string;
  decision: SpecCauseDecision | null;
  report_offer: SpecCauseReportOffer | null;
  trail: {
    status: string;
    range: { from: string; to: string } | null;
    tickets: { id: string; title: string }[];
    prd_section: { recorded: boolean; prd_id?: string; prd_key?: string; section?: string; version?: string; reason?: string } | null;
    instructions: { recorded: boolean; delegation_id?: string; hash?: string; reason?: string; skills?: Record<string, string | null> } | null;
    missing: string[];
  };
}

/** `GET /specs/causes`: each gap's trail and the causes nobody has decided (GRPH-3736). */
export interface SpecCauses {
  counts: { trails: number; with_missing_step: number; undecided: number; rejected: number } & Record<string, unknown>;
  undecided: { gap: { kind: string; key: string }; tag: string; label: string; tickets: { id: string; title: string }[] }[];
}

/** Security review as the Evidence tab shows it (GRPH-3464). */
export interface SpecEvidenceSecurity {
  status: "needed" | "reviewed" | "turned_off" | "not_required";
  required: boolean;
  needed: boolean;
  /** Needed although this version has a review: none of its reviews is independent (GRPH-3796). */
  not_independent?: boolean;
  matched: string[];
  reason: string;
  set_by: string | null;
  set_at: string | null;
  source: string;
  review: SpecSecurityReview;
}

export interface SpecDesignSummary {
  sent: Record<string, { status: string; counts?: Record<string, number> } & Record<string, unknown>>;
  specs: { slug: string; todo_count: number; blocking: boolean }[];
}

export type SpecSecurityReview =
  | { title: string; status: "Not reviewed" }
  | {
      title: string;
      status: "Reviewed";
      spec_version: string;
      current_version: string;
      commit: string;
      reviewer: string;
      model: string;
      independent: boolean;
      reviewed_at: string | null;
      sound: string[];
      not_checked: string[];
      not_true: { statement: string; item_id: string | null }[];
      decisions: string[];
      changed_sections: string[];
      findings: SpecSecurityFinding[];
      final_check: SpecFinalCheck | null;
    };

export interface SpecFinalCheck {
  id: string;
  prd_id: string;
  slug: string;
  spec_version: string;
  commit: string;
  counts: { matches: number; matches_by_reading: number; differs: number; not_verified: number };
  named: { matches: string[]; differs: string[]; not_verified: string[] };
  verdicts: { rule: string; verdict: string; label?: string }[];
  /** `user:<id>` or `agent:<name>`: who recorded this check. */
  recorded_by?: string;
}

/** A reviewed spec whose only final check read another version than the PRD approved. */
export interface StaleFinalCheck {
  slug: string;
  version: string;
  checked_version: string;
}

export interface PrdFinalCheck {
  checks: SpecFinalCheck[];
  missing?: string[];
  stale?: StaleFinalCheck[];
}

/** GET /prds/{id}/close-readiness. `unresolved_rules` are the rules the person closing decides. */
export interface CloseReadiness {
  can_close: boolean;
  mode: string | null;
  blocked_on: string | null;
  disclosure?: string | null;
  undispositioned: string[];
  final_check: SpecFinalCheck[];
  final_check_missing: string[];
  final_check_stale: StaleFinalCheck[];
  unresolved_rules: { rule: string; verdict: string; slug: string }[];
}

export interface ClosePrdBody {
  dispositions: {
    section: string;
    disposition: "promoted" | "deferred";
    promote_to?: "item" | "prd";
    reason?: string;
  }[];
  rule_decisions: { rule: string; decision: string }[];
}
