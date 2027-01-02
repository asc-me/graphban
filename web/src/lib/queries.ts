import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import * as React from "react";

import { api, type GitLabConsentBody, type LinkAnswerBody, type OAuthAccess, type OAuthAuthorizeRequest, type GitLabRotateBody, type OriginAppInstallBody, type OwnerCloseBody, type ProjectLinkAsk, type SpecSearchKind } from "./api";
import { httpsAddress, probeTrust, reportedHttpsPort } from "@/lib/https";
import type { CountsInclude, FlowPageQuery, RunsFilter, MyInvite, OnboardingMark, ProposalDecision, SetupConfirm } from "./types";
import type { AutoUpdatePatch, ContributionSetting, ContributionWrite, EventsQuery, FleetPolicy, GitopsPatch, RoutingReplayProposal, Item, ItemCreateBody, ItemDetail, LessonFilters, LogExportPatch, Project, ProjectArea, RequestItem, RuleProfileApplyWrite, RuleToggleBatchWrite, RuleToggleWrite, ShardClass } from "./types";

import type { TriageFeed } from "./types";

export const keys = {
  me: ["me"] as const,
  onboarding: ["onboarding"] as const,
  setup: (projectId: string) => ["setup", projectId] as const,
  waitingOnYou: (projectId: string) => ["waiting-on-you", projectId] as const,
  arbiter: (projectId: string) => ["arbiter", projectId] as const,
  arbiterSetting: ["arbiter-setting"] as const,
  arbiterStatus: ["arbiter-status"] as const,
  arbiterKeys: ["arbiter-keys"] as const,
  rulingsSummary: (projectId: string) => ["rulings-summary", projectId] as const,
  config: ["config"] as const,
  projects: ["projects"] as const,
  projectSummaries: ["projects", "summaries"] as const,
  orgs: ["orgs"] as const,
  myInvites: ["my-invites"] as const,
  orgMembers: (id: string) => ["org-members", id] as const,
  invites: (id: string) => ["org-invites", id] as const,
  items: ["items"] as const,
  counts: (projectId?: string) => ["counts", projectId] as const,
  shards: ["shards"] as const,
  harness: (projectId: string, versions: string, windowDays?: number) =>
    ["harness", projectId, versions, windowDays ?? null] as const,
  harnessGuidance: (projectId: string, windowDays?: number) =>
    ["harness-guidance", projectId, windowDays ?? null] as const,
  harnessCapacity: (projectId: string) => ["harness-capacity", projectId] as const,
  harnessImpact: (projectId: string, days: number) => ["harness-impact", projectId, days] as const,
  flowPage: (projectId: string, query: FlowPageQuery) => ["flow-page", projectId, query] as const,
  flowItem: (projectId: string, itemKey: string) => ["flow-item", projectId, itemKey] as const,
  harnessSavings: (projectId: string, windowDays?: number) =>
    ["harness-savings", projectId, windowDays ?? null] as const,
  harnessLadder: (projectId: string) => ["harness-ladder", projectId] as const,
  benchRequest: (projectId: string) => ["bench-request", projectId] as const,
  harnessCards: (projectId: string) => ["harness-cards", projectId] as const,
  lessons: (projectId: string, filters?: LessonFilters) =>
    ["lessons", projectId, filters ?? {}] as const,
  lesson: (projectId: string, id: string) => ["lesson", projectId, id] as const,
  /** Activity (PRD-47 S10): the whole selection is the key, so a lens or bucket change
   *  is a different query rather than a stale page with new chrome around it. */
  events: (q: EventsQuery) => ["events", q.projectId ?? "", q] as const,
  requests: ["requests"] as const,
  apiKeys: ["api-keys"] as const,
  oauthConnections: ["oauth-connections"] as const,
  prds: ["prds"] as const,
  prd: (id: string) => ["prd", id] as const,
  prdWatcherOptIn: (id: string) => ["prd-watcher-opt-in", id] as const,
  watchers: (projectId: string) => ["watchers", projectId] as const,
  prdVersions: (id: string) => ["prd-versions", id] as const,
  specPrd: (projectId: string, id: string) => ["spec-prd", projectId, id] as const,
  specPreamble: (projectId: string) => ["spec-preamble", projectId] as const,
  specDesignSet: (setId: string) => ["spec-design-set", setId] as const,
  specLibrary: (projectId: string) => ["spec-library", projectId] as const,
  specSecurityReview: (projectId: string, slug: string) => ["spec-security-review", projectId, slug] as const,
  specDocument: (projectId: string, docId: string) => ["spec-document", projectId, docId] as const,
  specSearch: (projectId: string, q: string, kinds: readonly string[]) =>
    ["spec-search", projectId, q, kinds.join(",")] as const,
  linkContract: (projectId: string, linkId: string) => ["link-contract", projectId, linkId] as const,
  prdRequests: (id: string) => ["prd-requests", id] as const,
  prdSuggestions: (id: string) => ["prd-request-suggestions", id] as const,
  closeReport: (id: string) => ["close-report", id] as const,
  prdFinalCheck: (id: string) => ["prd-final-check", id] as const,
  prdCloseReadiness: (id: string) => ["prd-close-readiness", id] as const,
  prdCompleteness: (id: string) => ["prd-completeness", id] as const,
  prdEvidence: (id: string) => ["prd-evidence", id] as const,
  auditCoverage: (id: string) => ["audit-coverage", id] as const,
  gitops: (projectId: string) => ["gitops", projectId] as const,
  /** Per-deployment tier map (GRPH-1003). Keyed by project because an override IS a
   *  per-deployment choice: the same committed catalog resolves differently in two projects. */
  fleetTierMap: (projectId?: string) => ["fleet-tier-map", projectId] as const,
  updateCheck: ["update-check"] as const,
  releaseStory: (tag: string) => ["release-story", tag] as const,
  https: ["https"] as const,
  autoUpdate: ["auto-update"] as const,
  rulePack: ["rule-pack"] as const,
  rulePackAvailable: ["rule-pack-available"] as const,
  /** No project id: log export is one config for the whole box (PRD-47 S15). */
  logExport: ["log-export"] as const,
  /** No project id: one GitHub App for the whole box (GRPH-2631). */
  githubApp: ["github-app"] as const,
  /** No project id: the installations catalog is one per box (GRPH-P136). */
  installations: ["installations"] as const,
  registrationStatus: ["registration-status"] as const,
  orgGitops: (orgId: string) => ["org-gitops", orgId] as const,
  contributions: (projectId: string, repo?: string) => ["contributions", projectId, repo ?? null] as const,
  contributionReady: (projectId: string) => ["contribution-ready", projectId] as const,
  contributionRequests: (projectId: string) => ["contribution-requests", projectId] as const,
};

// ── Deploy config + Organizations (hosted-only, AL-74b) ────────────────────
export function useConfig() {
  // Deploy flags rarely change within a session; cache hard so onboarding logic is stable.
  return useQuery({ queryKey: keys.config, queryFn: () => api.config(), staleTime: Infinity });
}

// ── Quick start (GRPH-P67) ────────────────────────────────────────────────
/** The caller's dialog progress. `onboarding: null` opens the dialog (D6). */
export function useOnboarding() {
  return useQuery({ queryKey: keys.onboarding, queryFn: () => api.onboarding() });
}

export function useMarkOnboarding() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mark: OnboardingMark) => api.markOnboarding(mark),
    onSuccess: (res) => qc.setQueryData(keys.onboarding, res),
  });
}

/** Approve a `gban login --pair` code (GRPH-1366). Rejects on an unknown, expired or taken code. */
export function useApproveCliPair() {
  return useMutation({ mutationFn: (userCode: string) => api.approveCliPair(userCode) });
}

/** Records `tour_completed_at` and `tour_skipped_stops` in `users.onboarding` (GRPH-1363). */
export function useCompleteTour() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (skippedStops: string[]) => api.completeTour(skippedStops),
    onSuccess: (res) => qc.setQueryData(keys.onboarding, res),
  });
}

/** Request an org (GRPH-1364). Rejects, storing nothing, when the relay could not deliver. */
export function useRequestOrg() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; email: string; note?: string }) => api.requestOrg(body),
    onSuccess: (res) => qc.setQueryData(keys.onboarding, res),
  });
}

/**
 * The setup checklist for one project. `pollMs` keeps it live while the dialog is watching
 * counters tick (step ④); a failed read is surfaced as an error, never as a pending list.
 */
export function useProjectSetup(projectId: string, pollMs?: number) {
  return useQuery({
    queryKey: keys.setup(projectId),
    queryFn: () => api.projectSetup(projectId),
    enabled: !!projectId,
    refetchInterval: pollMs || false,
  });
}

/** Home's "Waiting on you" row once the project is established (GRPH-2342). */
export function useWaitingOnYou(projectId: string, enabled = true) {
  return useQuery({
    queryKey: keys.waitingOnYou(projectId),
    queryFn: () => api.waitingOnYou(projectId),
    enabled: !!projectId && enabled,
  });
}

/** Step ①'s safety check. Retries off: a 403 is an answer, and the check simply hides. */
export function useInstancePosture(enabled = true) {
  return useQuery({ queryKey: ["setup-instance"], queryFn: () => api.instancePosture(), enabled, retry: false });
}

/** Settings → Machines and the dashboard Setup status card (GRPH-1442).

 *  The machines page has no live push (GRPH-2763). Regaining focus refetches, and the
 *  app-wide 15s stale window would swallow a result that arrived while the tab was away. */
export function useMachines() {
  return useQuery({
    queryKey: ["machines"],
    queryFn: () => api.machines(),
    refetchOnWindowFocus: true,
    staleTime: 0,
  });
}

/** The project page's connected repositories (GRPH-2692). Keyed under `machines` so a machine
 *  removal refreshes it too. */
export function useConnectedRepos(projectId: string) {
  return useQuery({
    queryKey: ["machines", "repos", projectId],
    queryFn: () => api.connectedRepos(projectId),
    enabled: !!projectId,
  });
}

/** The local harnesses this server may offer — AI settings and the new-project wizard's Model
 *  step (GRPH-P106). Keyed under `machines` so a machine removal refreshes it too; `enabled`
 *  lets the wizard read it only while open. */
export function useHarnessOffer(enabled = true) {
  return useQuery({ queryKey: ["machines", "harnesses"], queryFn: () => api.machineHarnesses(), enabled });
}

/** The caller's scope default chat credential (GRPH-2119), read by the wizard and Quick start
 *  Model steps before a project exists. Under `credentials` so a credential write refreshes it. */
export function useScopeDefaultCredential(enabled = true) {
  return useQuery({
    queryKey: ["credentials", "scope-default"],
    queryFn: () => api.scopeDefaultCredential(),
    enabled,
  });
}

export function useRemoveMachine() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.removeMachine(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["machines"] });
      qc.invalidateQueries({ queryKey: ["setup"] });
    },
  });
}

/** Settings → Machines: the caller's sign-ins (GRPH-P137 Sessions). User-scoped like
 *  `machines` — no project id belongs in the key. */
export function useSessions() {
  return useQuery({ queryKey: ["sessions"], queryFn: () => api.sessions() });
}

/** Sign out one session row. Invalidates the list so the row reads revoked at once —
 *  and the key registry, because signing out revokes every key the session owns
 *  (GRPH-2724): a Keys tab left on the pre-sign-out list would count dead keys as live. */
export function useRevokeSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.revokeSession(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sessions"] });
      qc.invalidateQueries({ queryKey: keys.apiKeys });
    },
  });
}

/** One web Test (GRPH-2763). The list refetches when it returns, focus or not. */
export function useTestMachineHarness() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; name: string }) => api.testMachineHarness(v.id, v.name),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["machines"] });
    },
  });
}

export function useConfirmSetup() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ projectId, body }: { projectId: string; body: SetupConfirm }) =>
      api.confirmSetup(projectId, body),
    // The response IS the refreshed checklist, so the rail redraws from server state.
    onSuccess: (res, { projectId }) => qc.setQueryData(keys.setup(projectId), res),
  });
}

export function useOrgs(enabled = true) {
  return useQuery({ queryKey: keys.orgs, queryFn: () => api.orgs(), enabled });
}

/** Change your org-only handle in one org; refreshes the org list. */
export function useSetOrgHandle() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { orgId: string; handle: string }) => api.setOrgHandle(v.orgId, v.handle),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.orgs }),
  });
}

/** Invitations addressed to you that are still pending. */
export function useMyInvites(enabled = true) {
  return useQuery({ queryKey: keys.myInvites, queryFn: () => api.myInvites(), enabled });
}

/** Turn an invitation down; drops it from your list. */
export function useDeclineInvite() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (inviteId: string) => api.declineMyInvite(inviteId),
    onSuccess: (_r, inviteId) => {
      qc.setQueryData<MyInvite[]>(keys.myInvites, (prev) => prev?.filter((i) => i.id !== inviteId));
      return qc.invalidateQueries({ queryKey: keys.myInvites });
    },
  });
}

/** Leave an org; refreshes the org list. */
export function useLeaveOrg() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (orgId: string) => api.leaveOrg(orgId),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.orgs }),
  });
}

export function useOrgMembers(orgId?: string) {
  return useQuery({
    queryKey: keys.orgMembers(orgId ?? ""),
    queryFn: () => api.orgMembers(orgId!),
    enabled: !!orgId,
  });
}

export function useInvites(orgId?: string) {
  return useQuery({
    queryKey: keys.invites(orgId ?? ""),
    queryFn: () => api.invites(orgId!),
    enabled: !!orgId,
  });
}

// ── Operator console (AL-94) ───────────────────────────────────────────────
/** Probe: a 404 means "not an operator" (or not hosted) — used to gate the nav entry. */
export function useIsPlatformAdmin() {
  return useQuery({
    queryKey: ["admin-me"],
    queryFn: () => api.adminWhoami(),
    retry: false,
    staleTime: Infinity,
  });
}

export function useAdminOrgs(enabled = true) {
  return useQuery({ queryKey: ["admin-orgs"], queryFn: () => api.adminOrgs(), enabled, retry: false });
}

export function useAdminUsers(enabled = true) {
  return useQuery({ queryKey: ["admin-users"], queryFn: () => api.adminUsers(), enabled, retry: false });
}

export function useAdminInvites(history = false, enabled = true) {
  return useQuery({
    queryKey: ["admin-invites", history],
    queryFn: () => api.adminInvites(history),
    enabled,
    retry: false,
  });
}

export function useAdminActivity(enabled = true) {
  return useQuery({
    queryKey: ["admin-activity"],
    queryFn: () => api.adminActivity(),
    enabled,
    retry: false,
  });
}

export function useAdminOrgRequests(enabled = true) {
  return useQuery({
    queryKey: ["admin-org-requests"],
    queryFn: () => api.adminOrgRequests(),
    enabled,
    retry: false,
  });
}

export function useAdminCreateInvite() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { email: string; plan?: string | null }) => api.adminCreateInvite(body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-invites"] });
      qc.invalidateQueries({ queryKey: ["admin-activity"] });
    },
  });
}

export function useAdminRevokeInvite() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.adminRevokeInvite(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-invites"] });
      qc.invalidateQueries({ queryKey: ["admin-activity"] });
    },
  });
}

export function useAdminDecideOrgRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; approve: boolean; note?: string }) =>
      api.adminDecideOrgRequest(v.id, v.approve, v.note ?? ""),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["admin-org-requests"] });
      qc.invalidateQueries({ queryKey: ["admin-activity"] });
    },
  });
}

export function useOrgOverview(orgId?: string) {
  return useQuery({
    queryKey: ["org-overview", orgId],
    queryFn: () => api.orgOverview(orgId!),
    enabled: !!orgId,
  });
}

export function useOrgGitops(orgId?: string) {
  return useQuery({
    queryKey: keys.orgGitops(orgId ?? ""),
    queryFn: () => api.orgGitops(orgId!),
    enabled: !!orgId,
  });
}

export function useUpdateOrgGitops(orgId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: GitopsPatch) => api.updateOrgGitops(orgId, body),
    onSuccess: (view) => {
      qc.setQueryData(keys.orgGitops(orgId), view);
      qc.invalidateQueries({ queryKey: ["gitops"] });
    },
  });
}

export function useDeployments(orgId?: string) {
  return useQuery({
    queryKey: ["deployments", orgId],
    queryFn: () => api.deployments(orgId!),
    enabled: !!orgId,
  });
}

export function useTeams(orgId?: string) {
  return useQuery({
    queryKey: ["teams", orgId],
    queryFn: () => api.teams(orgId!),
    enabled: !!orgId,
  });
}

/**
 * Every team write also invalidates the org roster and the project members.
 *
 * A grant MATERIALIZES — it writes real `Membership` rows — so a team change silently
 * moves what the Users screen shows. Leaving that cache stale would put two screens in
 * the same session disagreeing about who can reach what.
 */
function useTeamMutation<T>(orgId: string, fn: (v: T) => Promise<unknown>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["teams", orgId] });
      qc.invalidateQueries({ queryKey: keys.orgMembers(orgId) });
      qc.invalidateQueries({ queryKey: ["members"] });
    },
  });
}

export function useCreateTeam(orgId: string) {
  return useTeamMutation(orgId, (v: { name: string; description?: string }) =>
    api.createTeam(orgId, v.name, v.description ?? ""),
  );
}

export function useDeleteTeam(orgId: string) {
  return useTeamMutation(orgId, (teamId: string) => api.deleteTeam(teamId));
}

export function useAddTeamMember(orgId: string) {
  return useTeamMutation(orgId, (v: { teamId: string; userId: string }) =>
    api.addTeamMember(v.teamId, v.userId),
  );
}

export function useRemoveTeamMember(orgId: string) {
  return useTeamMutation(orgId, (v: { teamId: string; userId: string }) =>
    api.removeTeamMember(v.teamId, v.userId),
  );
}

export function useSetTeamGrant(orgId: string) {
  return useTeamMutation(orgId, (v: { teamId: string; projectId: string; access: string }) =>
    api.setTeamGrant(v.teamId, v.projectId, v.access),
  );
}

export function useRevokeTeamGrant(orgId: string) {
  return useTeamMutation(orgId, (v: { teamId: string; projectId: string }) =>
    api.revokeTeamGrant(v.teamId, v.projectId),
  );
}

export function useGalaxy(orgId?: string) {
  return useQuery({
    queryKey: ["galaxy", orgId],
    queryFn: () => api.orgGalaxy(orgId!),
    enabled: !!orgId,
  });
}

export function useCreateOrg() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (name: string) => api.createOrg(name),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.orgs }),
  });
}

function useMembershipMutation<T>(orgId: string, fn: (v: T) => Promise<unknown>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.orgMembers(orgId) });
    },
  });
}

export function useSetMemberRole(orgId: string) {
  return useMembershipMutation(orgId, (v: { userId: string; role: string }) =>
    api.setMemberRole(orgId, v.userId, v.role),
  );
}

export function useRemoveMember(orgId: string) {
  return useMembershipMutation(orgId, (userId: string) => api.removeMember(orgId, userId));
}

export function useSetProjectAccess(orgId: string) {
  return useMembershipMutation(orgId, (v: { projectId: string; userId: string; access: string }) =>
    api.setProjectAccess(v.projectId, v.userId, v.access),
  );
}

export function useCreateInvite(orgId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ email, role }: { email: string; role: string }) =>
      api.createInvite(orgId, email, role),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.invites(orgId) }),
  });
}

export function useRevokeInvite(orgId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (inviteId: string) => api.revokeInvite(orgId, inviteId),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.invites(orgId) }),
  });
}

export function usePrds(projectId?: string) {
  return useQuery({ queryKey: [...keys.prds, projectId], queryFn: () => api.prds(projectId), enabled: !!projectId });
}

export function useCloseReport(id: string) {
  return useQuery({ queryKey: keys.closeReport(id), queryFn: () => api.closeReport(id), enabled: !!id });
}

export function usePrdFinalCheck(id: string) {
  return useQuery({ queryKey: keys.prdFinalCheck(id), queryFn: () => api.prdFinalCheck(id), enabled: !!id, retry: false });
}

/** Read when the close dialog opens, not with the page: `enabled` is the dialog being open. */
export function useCloseReadiness(id: string, enabled: boolean) {
  return useQuery({
    queryKey: keys.prdCloseReadiness(id), queryFn: () => api.closeReadiness(id),
    enabled: !!id && enabled, retry: false, staleTime: 0,
  });
}

export function useClosePrd(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: import("./api").ClosePrdBody) => api.closePrd(id, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.closeReport(id) });
      qc.invalidateQueries({ queryKey: keys.prdCloseReadiness(id) });
      qc.invalidateQueries({ queryKey: keys.prdFinalCheck(id) });
    },
  });
}

export function usePrdCompleteness(id: string) {
  return useQuery({ queryKey: keys.prdCompleteness(id), queryFn: () => api.prdCompleteness(id), enabled: !!id });
}

export function usePrdEvidence(id: string) {
  return useQuery({ queryKey: keys.prdEvidence(id), queryFn: () => api.prdEvidence(id), enabled: !!id });
}

export function useAuditCoverage(id: string) {
  return useQuery({ queryKey: keys.auditCoverage(id), queryFn: () => api.auditCoverage(id), enabled: !!id });
}

export function useIntentDiff(id: string) {
  return useQuery({
    queryKey: ["intent-diff", id],
    queryFn: () => api.intentDiff(id),
    enabled: !!id,
  });
}

export function useGrillState(id: string) {
  return useQuery({
    queryKey: ["grill", id],
    queryFn: () => api.grillState(id),
    enabled: !!id,
  });
}

/** Deliberately leave one dimension open (AL-298).
 *
 * The server has honoured this since the grill could first conclude, and `api.grillDefer`
 * has wrapped it — with no call site anywhere in the app. An author stuck in a grill that
 * will not converge had the exit only over HTTP. Invalidates the PRD too: a deferral can
 * be what completes the grill, and completing it moves `status` to `approved`.
 */
export function useModelLoads(projectId: string) {
  return useQuery({
    queryKey: ["model-loads", projectId],
    queryFn: () => api.modelLoads(projectId),
    enabled: !!projectId,
  });
}

export function useGrillDefer(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { dimension: string; reason: string }) =>
      api.grillDefer(id, v.dimension, v.reason),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["grill", id] });
      qc.invalidateQueries({ queryKey: keys.prd(id) });
      qc.invalidateQueries({ queryKey: keys.prds });
    },
  });
}

export function usePrd(id: string) {
  return useQuery({ queryKey: keys.prd(id), queryFn: () => api.prd(id), enabled: !!id });
}

/** GRPH-2537: undismissed renames of the PRD that is open. Empty when nobody renamed it. */
export function usePrdRenumbers(id: string) {
  return useQuery({
    queryKey: ["prd-renumbers", id] as const,
    queryFn: () => api.prdRenumbers(id),
    enabled: !!id,
  });
}

export function useDismissPrdRenumber(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (noticeId: number) => api.dismissPrdRenumber(id, noticeId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["prd-renumbers", id] });
      qc.invalidateQueries({ queryKey: ["sync", "status"] });
    },
  });
}

/** GRPH-2307: the PRD's watcher opt-in and merge choice, and whether this person may switch them. */
export function usePrdWatcherOptIn(id: string) {
  return useQuery({ queryKey: keys.prdWatcherOptIn(id), queryFn: () => api.prdWatcherOptIn(id), enabled: !!id });
}

export function useSetPrdWatcherOptIn(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { opt_in: boolean; merge?: boolean }) => api.setPrdWatcherOptIn(id, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.prdWatcherOptIn(id) });
      void qc.invalidateQueries({ queryKey: keys.prd(id) });
    },
  });
}

/** GRPH-2307: the project's watchers by wave tag, for the Fleet page's Pause/Resume. */
export function useWatchers(projectId: string) {
  return useQuery({
    queryKey: keys.watchers(projectId),
    queryFn: () => api.watchers(projectId),
    enabled: !!projectId,
    refetchInterval: 30_000,
  });
}

export function useSetWatcherPause(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ watcher, paused }: { watcher: string; paused: boolean }) =>
      api.setWatcherPause(projectId, watcher, paused),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.watchers(projectId) }),
  });
}

/** Hashes and design set for the Spec reader's header (GRPH-1319). */
export function useSpecPrd(projectId: string, id: string) {
  return useQuery({
    queryKey: keys.specPrd(projectId, id),
    queryFn: () => api.specPrd(projectId, id),
    enabled: !!projectId && !!id,
  });
}

/** The project preamble. A 404 is "not found", which the reader says — not an empty body. */
export function useSpecPreamble(projectId: string) {
  return useQuery({
    queryKey: keys.specPreamble(projectId),
    queryFn: () => api.specPreamble(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useSpecDesignSet(setId: string) {
  return useQuery({
    queryKey: keys.specDesignSet(setId),
    queryFn: () => api.specDesignSet(setId),
    enabled: !!setId,
    retry: false,
  });
}

/** The Security review section of a system spec (GRPH-3472). */
export function useSpecSecurityReview(projectId: string, slug: string) {
  return useQuery({
    queryKey: keys.specSecurityReview(projectId, slug),
    queryFn: () => api.specSecurityReview(projectId, slug),
    enabled: !!projectId && !!slug,
    retry: false,
  });
}

/** The security review level and the counts of marks on findings (GRPH-3477). */
export function useSpecReviewLevel(projectId: string) {
  return useQuery({
    queryKey: ["spec-review-level", projectId] as const,
    queryFn: () => api.specReviewLevel(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

/** What enforce would hold now, for every live spec (GRPH-3795). */
export function useSpecEnforceHolds(projectId: string) {
  return useQuery({
    queryKey: ["spec-enforce-holds", projectId] as const,
    queryFn: () => api.specEnforceHolds(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

/** Evidence, the Specs summary and what enforce would hold all change with the level. */
function refreshSpecReviewReads(qc: ReturnType<typeof useQueryClient>, projectId: string) {
  qc.invalidateQueries({ queryKey: ["spec-design-evidence", projectId] });
  qc.invalidateQueries({ queryKey: ["spec-design-summary", projectId] });
  qc.invalidateQueries({ queryKey: ["spec-enforce-holds", projectId] });
}

export function useSetSpecReviewLevel(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (level: "off" | "advise" | "enforce") => api.setSpecReviewLevel(projectId, level),
    onSuccess: (saved) => {
      qc.setQueryData(["spec-review-level", projectId], saved);
      refreshSpecReviewReads(qc, projectId);
    },
  });
}

export function useRateSpecFinding(projectId: string, slug: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { findingId: string; rating: string }) =>
      api.rateSpecFinding(projectId, slug, v.findingId, v.rating),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.specSecurityReview(projectId, slug) });
      qc.invalidateQueries({ queryKey: ["spec-review-level", projectId] });
    },
  });
}

export function useAcceptSpecVerdictRisk(projectId: string, slug: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { rule: string; reason: string; until: string }) =>
      api.acceptSpecVerdictRisk(projectId, slug, v.rule, v.reason, v.until),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.specSecurityReview(projectId, slug) });
      refreshSpecReviewReads(qc, projectId);
    },
  });
}

/** One reference document (GRPH-2998). A 404 is "not found", which the reader says. */
export function useSpecDocument(projectId: string, docId: string) {
  return useQuery({
    queryKey: keys.specDocument(projectId, docId),
    queryFn: () => api.specDocument(projectId, docId),
    enabled: !!projectId && !!docId,
    retry: false,
  });
}

/** Start a flow from a mind map branch or a board section (GRPH-3255). The new idea
 *  refreshes the Specs list; the source document is not written, so its read stays. */
export function useStartFlow(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { doc_id: string; branch: string; kind: string }) =>
      api.startFlow(projectId, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
    },
  });
}

/** The contract on one project link (GRPH-2998). Keyed on the project the reader is in: the
 *  same link reads from either end, and each end has its own cache. */
export function useLinkContract(projectId: string, linkId: string) {
  return useQuery({
    queryKey: keys.linkContract(projectId, linkId),
    queryFn: () => api.linkContract(linkId),
    enabled: !!projectId && !!linkId,
    retry: false,
  });
}

/** Write or propose the contract on one link (GRPH-3014). A stored version refreshes the
 *  reader and the Specs list; a proposal changes neither, but the read is refetched anyway. */
export function usePutLinkContract(projectId: string, linkId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: string) => api.putLinkContract(linkId, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.linkContract(projectId, linkId) });
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
      qc.invalidateQueries({ queryKey: ["project-links", projectId] });
    },
  });
}

/** The Stack ids a diagram box can be linked to (GRPH-3460). Idle without a project. */
export function useSpecStackIds(projectId?: string) {
  return useQuery({
    queryKey: ["spec-stack-ids", projectId ?? ""] as const,
    queryFn: () => api.specStackIds(projectId!),
    enabled: !!projectId,
  });
}

/** A live spec's Evidence tab (GRPH-3464). `retry: false`: a failed load says so, never zeros. */
export function useSpecDesignEvidence(projectId: string, slug: string, enabled = true) {
  return useQuery({
    queryKey: ["spec-design-evidence", projectId, slug] as const,
    queryFn: () => api.specDesignEvidence(projectId, slug),
    enabled: enabled && !!projectId && !!slug,
    retry: false,
  });
}

/** The Specs page's Design evidence summary (GRPH-3464). */
export function useSpecDesignSummary(projectId?: string) {
  return useQuery({
    queryKey: ["spec-design-summary", projectId ?? ""] as const,
    queryFn: () => api.specDesignSummary(projectId!),
    enabled: !!projectId,
    retry: false,
  });
}

/** The causes nobody has decided, for the Specs page (GRPH-3736). */
export function useSpecCauses(projectId?: string) {
  return useQuery({
    queryKey: ["spec-causes", projectId ?? ""] as const,
    queryFn: () => api.specCauses(projectId!),
    enabled: !!projectId,
    retry: false,
  });
}

/** A person's answers on a possible cause: confirm, reject, file, report (GRPH-3736). */
export function useSpecCauseActions(projectId: string) {
  const qc = useQueryClient();
  const done = () => {
    qc.invalidateQueries({ queryKey: ["spec-design-evidence", projectId] });
    qc.invalidateQueries({ queryKey: ["spec-causes", projectId] });
  };
  const gapOf = (g: { kind: string; key: string }) => ({ kind: g.kind, key: g.key });
  return {
    decide: useMutation({ mutationFn: (v: { gap: { kind: string; key: string }; decision: "confirmed" | "rejected" }) => api.specCauseDecide(projectId, gapOf(v.gap), v.decision), onSuccess: done }),
    file: useMutation({ mutationFn: (v: { gap: { kind: string; key: string }; local?: boolean }) => api.specCauseFile(projectId, gapOf(v.gap), v.local), onSuccess: done }),
    filePrd: useMutation({ mutationFn: (v: { gap: { kind: string; key: string } }) => api.specCauseFilePrd(projectId, gapOf(v.gap)), onSuccess: done }),
    report: useMutation({ mutationFn: (v: { gap: { kind: string; key: string }; title: string; detail: string }) => api.specCauseReport(projectId, gapOf(v.gap), v.title, v.detail), onSuccess: done }),
  };
}

/** "Still correct": a person records it against a commit. Makes no version. */
export function useSpecReview(projectId: string, slug: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (commit: string) => api.specReview(projectId, slug, commit),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["spec-design-evidence", projectId, slug] });
      qc.invalidateQueries({ queryKey: ["spec-design-summary", projectId] });
    },
  });
}

/** Does the live design match the Stack map (GRPH-3460). */
export function useSpecMatch(projectId?: string) {
  return useQuery({
    queryKey: ["spec-match", projectId ?? ""] as const,
    queryFn: () => api.specMatch(projectId!),
    enabled: !!projectId,
  });
}

/** The Specs list (GRPH-1318). One read; the page filters it. A missing preamble is null, not an error. */
export function useSpecLibrary(projectId?: string) {
  return useQuery({
    queryKey: keys.specLibrary(projectId ?? ""),
    queryFn: () => api.specLibrary(projectId!),
    enabled: !!projectId,
  });
}

/** Full-text search for the Specs page search box (GRPH-3000). Idle until there is a query
 *  and at least one kind to search. */
export function useSpecSearch(projectId: string, q: string, kinds: SpecSearchKind[]) {
  return useQuery({
    queryKey: keys.specSearch(projectId, q, kinds),
    queryFn: () => api.specSearch(projectId, q, kinds),
    enabled: !!projectId && q.trim() !== "" && kinds.length > 0,
    retry: false,
  });
}

export function usePrdVersions(id: string) {
  return useQuery({ queryKey: keys.prdVersions(id), queryFn: () => api.prdVersions(id), enabled: !!id });
}

export function usePrdRequests(id: string) {
  return useQuery({ queryKey: keys.prdRequests(id), queryFn: () => api.prdRequests(id), enabled: !!id });
}

export function usePrdRequestSuggestions(id: string) {
  return useQuery({ queryKey: keys.prdSuggestions(id), queryFn: () => api.prdRequestSuggestions(id), enabled: !!id });
}

/** Link or unlink a request; the counts on the list and the suggestions both move. */
export function usePrdRequestLink(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { requestId: string; add: boolean }) =>
      v.add ? api.linkPrdRequest(id, v.requestId) : api.unlinkPrdRequest(id, v.requestId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.prdRequests(id) });
      qc.invalidateQueries({ queryKey: keys.prdSuggestions(id) });
      qc.invalidateQueries({ queryKey: keys.prds });
    },
  });
}

export function useDashboard(projectId?: string) {
  return useQuery({ queryKey: ["dashboard", projectId], queryFn: () => api.dashboard(projectId), enabled: !!projectId });
}

/**
 * The roadmap's two reads — PRD lanes and the legacy hand-entered milestones (GRPH-2347).
 * The lanes are placed on read from PRD state, so the board stays current by refetching:
 * on window focus and every minute. No push channel and no cross-page invalidation — Home
 * and Roadmap may disagree for one interval, and each is right as of its own last read.
 */
export const roadmapTiming = { pollMs: 60_000 };

export function useRoadmapLanes(projectId?: string) {
  return useQuery({
    queryKey: ["roadmap", "lanes", projectId],
    queryFn: () => api.roadmapLanes(projectId),
    enabled: !!projectId,
    refetchOnWindowFocus: true,
    refetchInterval: roadmapTiming.pollMs,
  });
}

export function useRoadmap(projectId?: string) {
  return useQuery({
    queryKey: ["roadmap", projectId],
    queryFn: () => api.roadmap(projectId),
    enabled: !!projectId,
    refetchOnWindowFocus: true,
    refetchInterval: roadmapTiming.pollMs,
  });
}

export function useLinks(projectId?: string) {
  return useQuery({ queryKey: ["links", projectId], queryFn: () => api.links(projectId), enabled: !!projectId });
}

/** How often the header's MCP chip re-reads, so a downed API turns it unavailable. Mutable for tests. */
export const mcpToolsTiming = { pollMs: 15000 };

export function useMcpTools() {
  return useQuery({ queryKey: ["mcp-tools"], queryFn: () => api.mcpTools(), refetchInterval: mcpToolsTiming.pollMs });
}

/**
 * One event by id, for a `?event=` link to a row outside the loaded page or range. The server has
 * no by-id route, so this reads the unranged ledger (no `range` is "no time filter") and finds
 * the id; `null` means the ledger has no such event, which the caller says out loud.
 */
export function useEventById(projectId: string | undefined, id: number | null, enabled: boolean) {
  return useQuery({
    queryKey: ["event", projectId ?? "", id] as const,
    enabled: enabled && id !== null,
    queryFn: async () => {
      const page = await api.events({ projectId, limit: 500 });
      return page.results.find((e) => e.id === id) ?? null;
    },
  });
}

export function useEvents(q: EventsQuery = {}) {
  return useQuery({ queryKey: keys.events(q), queryFn: () => api.events(q) });
}

export function useCodeMap(projectId?: string) {
  return useQuery({ queryKey: ["code-map", projectId], queryFn: () => api.codeMap(projectId) });
}

/**
 * Hubs / components / path for the graph overlay.
 *
 * Keyed on the edge types so toggling a chip refetches rather than serving a ranking computed
 * over edges the canvas is no longer drawing (PRD-20 AC-18). `enabled` keeps the request off
 * the wire until something actually opens the panel — this is the graph view's third query and
 * the heaviest of them.
 */
export function useCodeAnalysis(
  opts: { projectId?: string; edgeTypes?: string[]; limit?: number; a?: string; b?: string },
  enabled = true,
) {
  const { projectId, edgeTypes, limit, a, b } = opts;
  const types = [...(edgeTypes ?? [])].sort();
  return useQuery({
    queryKey: ["code-analysis", projectId, types.join(","), limit, a, b],
    queryFn: () => api.codeAnalysis({ projectId, edgeTypes: types, limit, a, b }),
    enabled,
  });
}

/**
 * Every credential in the caller's SCOPE (PRD-25 S5) — not just the active project's.
 *
 * Keyed on the project id even though the result is deployment-wide, because the id is what
 * resolves the scope server-side and two projects in different orgs must not share a cache
 * entry. `used_by` and `falling_back` come from the endpoint on every read rather than being
 * derived here: the tags exist so a delete refusal is predictable, and a tag computed from a
 * stale cache is exactly the drift this view was built to remove.
 */
export function useCredentials(projectId: string) {
  return useQuery({
    queryKey: ["credentials", projectId],
    queryFn: () => api.credentials(projectId),
    enabled: !!projectId,
  });
}

/** Each decider job's pointer, head and gate state (GRPH-P105 S1). */
export function useDeciderRoles(projectId: string) {
  return useQuery({
    queryKey: ["decider-roles", projectId],
    queryFn: () => api.deciderRoles(projectId),
    enabled: !!projectId,
  });
}

/** Switch a stored tier scorer on for delegation.tier, or off (`name: null`) — GRPH-2306. */
export function useSetTierScorer(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (name: string | null) =>
      name ? api.pointTierScorer(projectId, name) : api.clearTierScorer(projectId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["decider-roles", projectId] });
      qc.invalidateQueries({ queryKey: ["credentials", projectId] });
    },
  });
}

/** Re-index progress, PER TABLE. Polls only while a run is in flight. */
export function useReindexStatus(projectId: string) {
  return useQuery({
    queryKey: ["reindex", projectId],
    queryFn: () => api.reindexStatus(projectId),
    enabled: !!projectId,
    refetchInterval: (q) => (q.state.data?.running ? 2000 : false),
  });
}

/** Sync storage facts + row sync states (GRPH-1320). A GET is a read; Run sync is the write. */
export function useSyncStorage(projectId?: string) {
  return useQuery({
    queryKey: ["sync-storage", projectId],
    queryFn: () => api.syncStorage(projectId!),
    enabled: !!projectId,
  });
}

export function useSaveSyncStorage(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { folder_path?: string; blob_dir?: string }) => api.saveSyncStorage(projectId, body),
    onSuccess: (data) => {
      qc.setQueryData(["sync-storage", projectId], data);
      // A new folder changes what each row's sync state can be.
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
    },
  });
}

/** Save the unlinked box's path and branch (GRPH-1761). One pair for the deployment, so every
 * project's sync-storage read is refreshed. */
export function useSaveDestination(_projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { path: string; branch: string }) => api.saveDestination(body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["sync-storage"] });
    },
  });
}

/** Turn publishing on or off (GRPH-1762). A deployment fact, so every project's read refreshes.
 * It never writes a document body. */
export function useSetPublishing() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (enabled: boolean) => api.setPublishing(enabled),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["sync-storage"] });
    },
  });
}

export function useRunSyncStorage(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (exportPaths?: string[]) => api.runSyncStorage(projectId, exportPaths),
    onSuccess: (data) => {
      qc.setQueryData(["sync-storage", projectId], data);
      // A run can import a draft or pull a file edit into a draft body, and it moves sync state.
      qc.invalidateQueries({ queryKey: keys.prds });
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
    },
  });
}

export function usePlatform(projectId: string) {
  return useQuery({
    queryKey: ["platform", projectId],
    queryFn: () => api.platform(projectId),
    enabled: !!projectId,
  });
}

/** Derived architecture map (GRPH-1034). Polls gently — topology changes with fleet presence. */
/** Rules map (GRPH-1162). Stage state comes from the server; the view never recomputes it. */
export function useRulesFlow(projectId: string) {
  return useQuery({
    queryKey: ["rules-flow", projectId],
    queryFn: () => api.rulesFlow(projectId),
    enabled: !!projectId,
  });
}

/** Library rule toggles (GRPH-1262): the lock holder the flow does not carry. */
export function useRuleToggles(projectId: string) {
  return useQuery({
    queryKey: ["rule-toggles", projectId],
    queryFn: () => api.ruleToggles(projectId),
    enabled: !!projectId,
  });
}

/** Measured effect of one rule; an error or a missing endpoint reads as unavailable, never zero. */
export function useRuleEffect(projectId: string, ruleId: string | null) {
  return useQuery({
    queryKey: ["rule-effect", projectId, ruleId],
    queryFn: () => api.ruleEffect(projectId, ruleId as string),
    enabled: !!projectId && !!ruleId,
    retry: false,
  });
}

/** The last `set_rule_toggle` event on one rule in this project: who changed it, and when. */
export function useRuleToggleLastChange(projectId: string, ruleId: string) {
  const q: EventsQuery = { projectId, action: "set_rule_toggle", targetType: "rule", targetId: ruleId, limit: 1 };
  return useQuery({
    queryKey: keys.events(q),
    queryFn: async () => (await api.events(q)).results[0] ?? null,
    enabled: !!projectId,
  });
}

/** Per-prefix file counts for a path param; a failed count reads as "can't count", never 0. */
export function usePathCounts(projectId: string, paths: string[], enabled = true) {
  return useQuery({
    queryKey: ["path-counts", projectId, paths],
    queryFn: () => api.pathCounts(projectId, paths),
    enabled: !!projectId && enabled && paths.length > 0,
    retry: false,
  });
}

export function useExclusiveAreasPreview(projectId: string, paths: string[], enabled = true) {
  return useQuery({
    queryKey: ["exclusive-preview", projectId, paths],
    queryFn: () => api.exclusiveAreasPreview(projectId, paths),
    enabled: !!projectId && enabled && paths.length > 0,
    retry: false,
  });
}

/** Every `set_rule_toggle` event on one rule in this project, newest first: the full trail. */
export function useRuleHistory(projectId: string, ruleId: string, enabled: boolean) {
  const q: EventsQuery = { projectId, action: "set_rule_toggle", targetType: "rule", targetId: ruleId, limit: 50 };
  return useQuery({
    queryKey: keys.events(q),
    queryFn: async () => (await api.events(q)).results,
    enabled: !!projectId && enabled,
  });
}

function invalidateRuleToggles(qc: ReturnType<typeof useQueryClient>) {
  // The map draws the toggle (used / NOT USED) from the flow; the row's "changed by" from events.
  qc.invalidateQueries({ queryKey: ["rules-flow"] });
  qc.invalidateQueries({ queryKey: ["rule-toggles"] });
  qc.invalidateQueries({ queryKey: ["rule-effect"] });
  qc.invalidateQueries({ queryKey: ["events"] });
  // A hand change can drift the project from its applied level (GRPH-1600).
  qc.invalidateQueries({ queryKey: ["rule-profile-drift"] });
}

export function useSetRuleToggle(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ ruleId, body }: { ruleId: string; body: RuleToggleWrite }) =>
      api.setRuleToggle(projectId, ruleId, body),
    onSuccess: () => invalidateRuleToggles(qc),
  });
}

export function useRuleProposals(projectId: string) {
  return useQuery({
    queryKey: ["rule-proposals", projectId],
    queryFn: () => api.ruleProposals(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useAdoptedProposals(projectId: string) {
  return useQuery({
    queryKey: ["rule-proposals", projectId, "adopted"],
    queryFn: () => api.ruleProposals(projectId, "adopted"),
    enabled: !!projectId,
    retry: false,
  });
}

export function useDismissedProposals(projectId: string) {
  return useQuery({
    queryKey: ["rule-proposals", projectId, "dismissed"],
    queryFn: () => api.ruleProposals(projectId, "dismissed"),
    enabled: !!projectId,
    retry: false,
  });
}

/** Who decided a proposal, when, and why — read from the audit ledger, keyed by proposal id.
 * The proposals list does not carry `decided_by` / `decided_at` / `decided_reason`; the
 * `adopt_rule_proposal` / `dismiss_rule_proposal` events do (actor, ts, meta.reason). */
export function useProposalDecisions(projectId: string, decision: "adopt" | "dismiss") {
  const q: EventsQuery = { projectId, action: `${decision}_rule_proposal`, limit: 500 };
  return useQuery({
    queryKey: ["rule-proposals", projectId, "decisions", decision],
    queryFn: async () => {
      const out = new Map<number, ProposalDecision>();
      for (const e of (await api.events(q)).results) {
        const id = Number(e.meta?.proposal_id);
        if (!Number.isFinite(id) || out.has(id)) continue; // most-recent-first: keep the newest
        const by = typeof e.meta?.adopted_by === "string" ? e.meta.adopted_by : e.actor_label || e.actor_id;
        const reason = typeof e.meta?.reason === "string" ? e.meta.reason : null;
        out.set(id, { by, at: e.ts, reason });
      }
      return out;
    },
    enabled: !!projectId,
    retry: false,
  });
}

export function useRuleObservations(projectId: string, ruleId: string, enabled = true) {
  return useQuery({
    queryKey: ["rule-observations", projectId, ruleId],
    queryFn: () => api.ruleObservations(projectId, ruleId),
    enabled: !!projectId && enabled,
    retry: false,
  });
}

/** A project's guidance by status: `adopted` (the default) for the notes under a stage, `open`
 * for the proposals a person still has to adopt or dismiss (GRPH-2137). */
export function useRuleGuidance(projectId: string, status: "adopted" | "open" = "adopted") {
  return useQuery({
    queryKey: ["rule-guidance", projectId, status],
    queryFn: () => api.ruleGuidance(projectId, status),
    enabled: !!projectId,
    retry: false,
  });
}

/** A person adopts or dismisses one open guidance row (`rules.person_adopts`). */
export function useDecideRuleGuidance(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: number; decision: "adopt" | "dismiss" }) => api.decideRuleGuidance(projectId, v.id, v.decision),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["rule-guidance", projectId] });
      void qc.invalidateQueries({ queryKey: keys.waitingOnYou(projectId) });
    },
  });
}

export function usePromoteRule(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { ruleId: string; reason: string }) => api.promoteRule(projectId, v.ruleId, v.reason),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["rule-observations"] });
      invalidateProposals(qc);
    },
  });
}

/** A person removes a custom rule (GRPH-1939): it leaves the custom lists, the map and the toggles. */
export function useRemoveCustomRule(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { ruleId: string; reason: string }) => api.removeCustomRule(projectId, v.ruleId, v.reason),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["rule-observations"] });
      invalidateProposals(qc);
    },
  });
}

export function useCustomRules(projectId: string) {
  return useQuery({
    queryKey: ["custom-rules", projectId],
    queryFn: () => api.customRules(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useRulePrimitiveContract() {
  return useQuery({
    queryKey: ["rule-primitive-contract"],
    queryFn: () => api.rulePrimitiveContract(),
    staleTime: Infinity,
    retry: false,
  });
}

export function useCreateCustomRule(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: import("@/lib/types").CustomRuleWrite) => api.createCustomRule(projectId, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["custom-rules"] });
      invalidateRuleToggles(qc);
    },
  });
}

function invalidateProposals(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["waiting-on-you"] }); // the Rules badge counts these
  qc.invalidateQueries({ queryKey: ["rule-proposals"] });
  qc.invalidateQueries({ queryKey: ["custom-rules"] });
  invalidateRuleToggles(qc);
}

export function useAdoptRuleProposals(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { ids: number[]; reason: string }) => api.adoptRuleProposals(projectId, v.ids, v.reason),
    onSuccess: () => invalidateProposals(qc),
  });
}

export function useImportRuns(projectId: string) {
  return useQuery({
    queryKey: ["import-runs", projectId],
    queryFn: () => api.importRuns(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useImportRun(projectId: string, runId: number | null) {
  return useQuery({
    queryKey: ["import-runs", projectId, runId],
    queryFn: () => api.importRun(projectId, runId as number),
    enabled: !!projectId && runId != null,
    retry: false,
  });
}

/** The level the latest import run implies, with each finding's file (GRPH-2415). */
export function useImportRecommendation(projectId: string, runId?: number) {
  return useQuery({
    queryKey: ["import-runs", projectId, "recommendation", runId ?? "latest"],
    queryFn: () => api.importRecommendation(projectId, runId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useAdoptImportRun(projectId: string, runId: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { ids: number[]; reason: string }) => api.adoptImportRun(projectId, runId, v.ids, v.reason),
    onSuccess: () => {
      invalidateProposals(qc);
      void qc.invalidateQueries({ queryKey: ["import-runs", projectId] });
    },
  });
}

export function useDismissRuleProposal(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: number; reason: string }) => api.dismissRuleProposal(projectId, v.id, v.reason),
    onSuccess: () => invalidateProposals(qc),
  });
}

export function useSetRuleToggles(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: RuleToggleBatchWrite) => api.setRuleToggles(projectId, body),
    onSuccess: () => invalidateRuleToggles(qc),
  });
}

/** Quick configure (GRPH-1600): the pack's profiles and the project's applied level. */
export function useRuleProfiles(projectId: string) {
  return useQuery({
    queryKey: ["rule-profiles", projectId],
    queryFn: () => api.ruleProfiles(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

export function useRuleProfileDrift(projectId: string, profileId: string | null) {
  return useQuery({
    queryKey: ["rule-profile-drift", projectId, profileId],
    queryFn: () => api.ruleProfileDrift(projectId, profileId!),
    enabled: !!projectId && !!profileId,
    retry: false,
  });
}

export function useRuleProfileUpdates(projectId: string) {
  return useQuery({
    queryKey: ["rule-profile-updates", projectId],
    queryFn: () => api.ruleProfileUpdates(projectId),
    enabled: !!projectId,
    retry: false,
  });
}

function invalidateRuleProfiles(qc: ReturnType<typeof useQueryClient>) {
  invalidateRuleToggles(qc);
  qc.invalidateQueries({ queryKey: ["rule-profiles"] });
  qc.invalidateQueries({ queryKey: ["rule-profile-updates"] });
}

export function useApplyRuleProfile(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ profileId, body }: { profileId: string; body: RuleProfileApplyWrite }) =>
      api.applyRuleProfile(projectId, profileId, body),
    onSuccess: () => invalidateRuleProfiles(qc),
  });
}

export function useAcceptRuleProfileUpdate(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ profileId, reason, version }: { profileId: string; reason: string; version: string | null }) =>
      api.acceptRuleProfileUpdate(projectId, profileId, { reason, version }),
    onSuccess: () => invalidateRuleProfiles(qc),
  });
}

export function useSetMemoryWriteMode(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { mode: string; reason: string }) => api.setMemoryWriteMode(projectId, body),
    onSuccess: () => {
      invalidateRuleToggles(qc);
      qc.invalidateQueries({ queryKey: ["projects"] });
    },
  });
}

/** Unmapped refusals (GRPH-1195): aggregated on the server over a 7-day window. */
export function useUnmappedRefusals(projectId: string) {
  return useQuery({
    queryKey: ["rules-unmapped", projectId],
    queryFn: () => api.unmappedRefusals(projectId),
    enabled: !!projectId,
  });
}

/** Refusal coverage (GRPH-1192): read from the server, never computed from events. */
export function useRefusalCoverage(projectId: string) {
  return useQuery({
    queryKey: ["rules-refusal-coverage", projectId],
    queryFn: () => api.refusalCoverage(projectId),
    enabled: !!projectId,
  });
}

/** Recommended rules (GRPH-1164). Fetched when the panel opens; the server caches briefly. */
export function useRecommendedRules(projectId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["rules-recommended", projectId],
    queryFn: () => api.recommendedRules(projectId),
    enabled: !!projectId && enabled,
  });
}

export function useDismissRecommendedRule(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (suggestionId: string) => api.dismissRecommendedRule(projectId, suggestionId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["rules-recommended", projectId] }),
  });
}

export function useDismissedRecommendedRules(projectId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["rules-recommended", projectId, "dismissed"],
    queryFn: () => api.dismissedRecommendedRules(projectId),
    enabled: !!projectId && enabled,
  });
}

export function useRestoreRecommendedRule(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (suggestionId: string) => api.restoreRecommendedRule(projectId, suggestionId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["rules-recommended", projectId] }),
  });
}

export function useFleetPolicy(projectId: string) {
  return useQuery({
    queryKey: ["fleet-policy", projectId],
    queryFn: () => api.fleetPolicy(projectId),
    enabled: !!projectId,
  });
}

/** PUT replaces the whole policy: the caller passes the full `FleetPolicy` it read. */
export function useSaveFleetPolicy(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (policy: FleetPolicy) => api.saveFleetPolicy({ project_id: projectId, ...policy }),
    onSuccess: (data) => {
      qc.setQueryData(["fleet-policy", projectId], data);
      qc.invalidateQueries({ queryKey: ["rules-flow"] });
    },
  });
}

export function useStack(projectId: string) {
  return useQuery({
    queryKey: ["stack", projectId],
    queryFn: () => api.stack(projectId),
    enabled: !!projectId,
    refetchInterval: 30_000,
  });
}

/** Code-health overlay per deployable (GRPH-1035). Fetched when the overlay is on. */
export function useStackHealth(projectId: string, enabled = true) {
  return useQuery({
    queryKey: ["stack-health", projectId],
    queryFn: () => api.stackHealth(projectId),
    enabled: !!projectId && enabled,
    refetchInterval: 30_000,
  });
}

/** The kept dependency inventory and its stale mark (GRPH-3186). */
export function useStackInventory(projectId: string, enabled = true) {
  return useQuery({
    queryKey: ["stack-inventory", projectId],
    queryFn: () => api.stackInventory(projectId),
    enabled: !!projectId && enabled,
  });
}

// GRPH-1044: file work from the Stack overlay (a finding's Defrag, a stale/never-run CTA).
// The item carries the offer's `stack-filed:` tag; refetching health is what turns the
// button into "filed GRPH-n", so a reload never offers the same work twice.
export function useFileFromStack(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (bodies: Partial<ItemDetail>[]) =>
      bodies.reduce<Promise<Item[]>>(
        (acc, body) => acc.then(async (done) => [...done, await api.createItem(projectId, body)]),
        Promise.resolve([]),
      ),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["stack-health", projectId] });
      qc.invalidateQueries({ queryKey: keys.items });
    },
  });
}

// PRD-43 D1: mint or rotate the ingest token. Invalidates platform so the prefix read updates.
export function useMintIngestToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (projectId: string) => api.mintIngestToken(projectId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["platform"] }),
  });
}

// Instance-wide cloud link + per-project sync state (AL-141). Not project-keyed — the link
// is one per instance and the payload already carries every readable project's state.
export function useSyncStatus() {
  return useQuery({ queryKey: ["sync-status"], queryFn: () => api.syncStatus() });
}

// The Organization window (GRPH-1225). The server caches the cloud's answer 30 s; Retry
// refetches it. Asked only while the window is open on a linked box.
export function useSyncOrg(enabled: boolean) {
  return useQuery({ queryKey: ["sync-org"], queryFn: () => api.syncOrg(), enabled, retry: false });
}

/** Box project-sync read (`GET /api/sync/projects`). Instance-wide, like the link.
 *  A missing `local` is "this body was not that read", not "there are no projects". */
export function useSyncLocal(enabled = true) {
  return useQuery({
    queryKey: ["sync-local"],
    queryFn: () => api.syncCloudProjects(),
    retry: false,
    enabled,
    // GRPH-2659: re-read every few seconds while a first sync is still sending, so the
    // progress shown moves; otherwise the read is on demand.
    refetchInterval: (query) =>
      query.state.data?.local?.some((l) => l.sync_level === "sync" && l.backfill?.state === "running")
        ? SYNC_PROGRESS_POLL_MS
        : false,
  });
}

/** How often a running first sync's progress is re-read. */
export const SYNC_PROGRESS_POLL_MS = 4000;

/** Live flush budget. Instance-wide. An error is not a budget of zero. */
export function useSyncBudget(enabled = true) {
  return useQuery({ queryKey: ["sync-budget"], queryFn: () => api.syncBudget(), enabled, retry: false });
}

/** `DELETE /api/sync/link` from the Organization window. The link is instance-wide, so the
 *  gitops views drop with it rather than first-painting a pre-unlink contract. */
export function useSyncUnlink() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.syncUnlink(),
    onSuccess: () => {
      qc.removeQueries({ queryKey: ["gitops"] });
      qc.invalidateQueries({ queryKey: ["sync-status"] });
      qc.invalidateQueries({ queryKey: ["sync-org"] });
    },
  });
}

export function useReleaseStory(tag: string) {
  return useQuery({
    queryKey: keys.releaseStory(tag),
    queryFn: () => api.releaseStory(tag),
    retry: false,
  });
}

export function useUpdateCheck() {
  return useQuery({
    queryKey: keys.updateCheck,
    queryFn: () => api.updateCheck(),
    // A cached `current` after the feed goes down is the lie this page exists to prevent.
    staleTime: 0,
    retry: false,
  });
}

/** The installed pack. Server-wide, so no project id. */
export function useRulePack() {
  return useQuery({ queryKey: keys.rulePack, queryFn: () => api.rulePackStatus(), staleTime: 0, retry: false });
}

/** Newest pack on the feed. A cached `current` after the feed goes down is the lie to avoid. */
export function useRulePackAvailable() {
  return useQuery({ queryKey: keys.rulePackAvailable, queryFn: () => api.rulePackAvailable(), staleTime: 0, retry: false });
}

/** Deployment-wide (no project id). `staleTime: 0`: a cached "last auto-update" is stale news. */
export function useAutoUpdate() {
  return useQuery({
    queryKey: keys.autoUpdate,
    queryFn: () => api.autoUpdate(),
    staleTime: 0,
    retry: false,
  });
}

export function useUpdateAutoUpdate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: AutoUpdatePatch) => api.updateAutoUpdate(body),
    onSuccess: (data) => qc.setQueryData(keys.autoUpdate, data),
  });
}

export function useUsage(rangeDays = 30) {
  return useQuery({
    queryKey: ["usage", rangeDays],
    queryFn: () => api.usage(rangeDays),
  });
}

/** Registration outbox delivery for this box (GRPH-2110). Never cached past a render: a stale
 *  "0 pending" after the intake went down is the state this panel exists to show. */
export function useRegistrationStatus() {
  return useQuery({
    queryKey: keys.registrationStatus,
    queryFn: () => api.registrationStatus(),
    staleTime: 0,
    retry: false,
    refetchInterval: 60_000,
  });
}

/** Deployment-wide, so there is no project id in the key (PRD-47 S15). */
export function useLogExport() {
  return useQuery({
    queryKey: keys.logExport,
    queryFn: () => api.logExport(),
    // A cached `exporting` after the loop died, or a cached zero after a counter read failed,
    // is the lie this panel exists to prevent. Same reason `useUpdateCheck` drops the cache.
    staleTime: 0,
    retry: false,
  });
}

export function useUpdateLogExport() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: LogExportPatch) => api.updateLogExport(body),
    onSuccess: (data) => qc.setQueryData(keys.logExport, data),
  });
}

/** The live sample under the redaction choices ON SCREEN, saved or not. The flags are in the
 *  key so a toggle is a different query rather than a stale record with new chrome around it —
 *  and so the panel never recomputes the redaction rules itself. */
export function useLogExportSample(flags: {
  redact_summaries: boolean; redact_client_ips: boolean; mask_api_keys: boolean;
}) {
  return useQuery({
    queryKey: [...keys.logExport, "sample", flags],
    queryFn: () => api.logExportSample(flags),
    // A sample is a preview, not a fact about the box: keeping the last one while the next is
    // fetched avoids blinking the record on every checkbox.
    placeholderData: (previous) => previous,
  });
}

export function useLogExportTestBatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      endpoint?: string; protocol?: string; compression?: string;
      headers?: Record<string, string>;
    }) => api.logExportTestBatch(body),
    // The probe writes a `kind="test"` batch row, so `last batch` moves even though the 24h
    // counters must not. Re-read rather than patch one field of the status locally.
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.logExport }),
  });
}

/** The org's GitHub App (GRPH-2631). Deployment-wide, so there is no project id in the key. */
export function useGitHubApp() {
  return useQuery({
    queryKey: keys.githubApp,
    queryFn: () => api.githubApp(),
    // A cached "connected" after the App was disconnected, or a cached reach answer after the
    // installation was removed, is the lie this panel exists to prevent.
    staleTime: 0,
    retry: false,
  });
}

/** The box's installations by shelf (GRPH-2848). Reads the cache; it never calls the console. */
export function useInstallations() {
  return useQuery({
    queryKey: keys.installations,
    queryFn: () => api.installations(),
    staleTime: 0,
    retry: false,
  });
}

/** The installations granted onto one project (GRPH-P136). Readable by project members. */
export function useProjectInstallations(projectId: string) {
  return useQuery({
    queryKey: ["installations", "project", projectId],
    queryFn: () => api.projectInstallations(projectId),
    enabled: !!projectId,
    staleTime: 0,
    retry: false,
  });
}

/** Pull the org's catalog once. A failed pull still answers the page, as `unknown`. */
export function usePullInstallations() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.installationsPull(),
    onSuccess: (page) => qc.setQueryData(keys.installations, page),
  });
}

/** Install the Origin App with an uploaded key (GRPH-2867). The caller resets the mutation
 *  once it settles, so the key does not stay behind in the mutation's variables. */
export function useInstallOriginApp() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: OriginAppInstallBody) => api.installOriginApp(body),
    onSuccess: (page) => qc.setQueryData(keys.installations, page),
  });
}

/** The box-held GitLab consent (GRPH-2861): saves a new GitLab installation only once GitLab
 *  has confirmed the token's kind and the account's membership of every named project. */
export function useGitLabConsent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: GitLabConsentBody) => api.gitlabConsent(body),
    onSuccess: (page) => qc.setQueryData(keys.installations, page),
  });
}

/** Rotate a box-held GitLab service-account token, naming the current one by its
 *  fingerprint (GRPH-2859). */
export function useRotateGitLabToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ installationId, body }: { installationId: string; body: GitLabRotateBody }) =>
      api.rotateGitLabToken(installationId, body),
    onSuccess: (page) => qc.setQueryData(keys.installations, page),
  });
}

export function useGitHubAppManifest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { org: string; name: string }) => api.githubAppManifest(body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.githubApp }),
  });
}

export function useGitHubAppRotateKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (privateKey: string) => api.githubAppRotateKey(privateKey),
    onSuccess: (data) => qc.setQueryData(keys.githubApp, data),
  });
}

export function useGitHubAppCheckReach() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.githubAppCheckReach(),
    // The check writes the snapshot the view reads, so the answer is the whole panel.
    onSuccess: (data) => qc.setQueryData(keys.githubApp, data),
  });
}

export function useGitHubAppDisconnect() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.githubAppDisconnect(),
    onSuccess: (data) => qc.setQueryData(keys.githubApp, data),
  });
}

export function useProjectAreas(projectId: string) {
  return useQuery({
    queryKey: ["project-areas", projectId] as const,
    queryFn: () => api.projectAreas(projectId),
    enabled: !!projectId,
  });
}

export function usePutProjectAreas(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (areas: ProjectArea[]) => api.putProjectAreas(projectId, areas),
    onSuccess: (data) => qc.setQueryData(["project-areas", projectId], data),
  });
}

/** True when any stored repository sends finished work to another repository (GRPH-3565). */
export function hasSendingRepository(contributions: ContributionSetting[] | undefined): boolean {
  return (contributions ?? []).some((c) => c.method === "fork" || c.method === "shared");
}

/** Every stored contribution setting for the project (GRPH-3555, GRPH-3565). */
export function useContributions(projectId: string) {
  return useQuery({
    queryKey: keys.contributions(projectId),
    queryFn: () => api.contributions(projectId),
    enabled: !!projectId,
  });
}

/** One repository's contribution setting (GRPH-3555, GRPH-3559, P170). A repository with no
 * stored row reads as `own`. */
export function useContribution(projectId: string, repo: string) {
  return useQuery({
    queryKey: keys.contributions(projectId, repo),
    queryFn: () => api.contributions(projectId, repo),
    enabled: !!projectId && !!repo,
    select: (data): ContributionSetting | undefined => data.contributions[0],
  });
}

/** Finished `not_sent` tickets grouped by PRD or line (GRPH-3565, P170). */
export function useContributionReady(projectId: string) {
  return useQuery({
    queryKey: keys.contributionReady(projectId),
    queryFn: () => api.contributionReady(projectId),
    enabled: !!projectId,
  });
}

/** Contribution requests and their prepared previews (GRPH-3566, P170). */
export function useContributionRequests(projectId: string) {
  return useQuery({
    queryKey: keys.contributionRequests(projectId),
    queryFn: () => api.contributionRequests(projectId),
    enabled: !!projectId,
  });
}

/** Pick finished tickets to prepare for the target (GRPH-3566). */
export function useCreateContributionRequest(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { repo: string; items: string[] }) =>
      api.createContributionRequest(projectId, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["contribution-requests", projectId] });
      qc.invalidateQueries({ queryKey: ["contribution-ready", projectId] });
    },
  });
}

/** A signed-in person sends one exact prepared preview to its target (GRPH-3567). */
export function useSendContributionRequest(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      contributionId,
      repo,
      commit,
      previewId,
    }: {
      contributionId: string;
      repo: string;
      commit: string;
      previewId: string;
    }) => api.sendContributionRequest(projectId, contributionId, repo, commit, previewId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["contribution-requests", projectId] });
    },
  });
}

/** Save one repository's contribution setting; owner or admin only. */
export function useSetContribution(projectId: string, repo: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ContributionWrite) => api.setContribution(projectId, body),
    onSuccess: (saved) => {
      qc.setQueryData(keys.contributions(projectId, repo), { contributions: [saved] });
      qc.invalidateQueries({ queryKey: ["contributions", projectId] });
    },
  });
}

/** The review-key level and counts (GRPH-3504). */
export function useReviewKey(projectId: string) {
  return useQuery({
    queryKey: ["review-key", projectId] as const,
    queryFn: () => api.reviewKey(projectId),
    enabled: !!projectId,
  });
}

/** Switch the review-key level; owner or admin only. */
export function useSetReviewKey(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (level: "advise" | "enforce") => api.setReviewKey(projectId, level),
    onSuccess: (saved) => qc.setQueryData(["review-key", projectId], saved),
  });
}

export function useGitops(projectId: string) {
  return useQuery({
    queryKey: keys.gitops(projectId),
    queryFn: () => api.gitops(projectId),
    enabled: !!projectId,
    // Production QueryClient is staleTime 15s. A cached local `test` after
    // link, or a grey org row after unlink, is the lie this page exists to
    // prevent — drop the row when the pane unmounts so remount cannot
    // first-paint it. Sync link/unlink also removeQueries(["gitops"]).
    staleTime: 0,
    gcTime: 0,
  });
}

export function useUpdateGitops(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: GitopsPatch) => api.updateGitops(projectId, body),
    onSuccess: (data) => {
      qc.setQueryData(keys.gitops(projectId), data);
      // The Rules map draws the saved value and recomputes the stage pill from the server.
      qc.invalidateQueries({ queryKey: ["rules-flow"] });
    },
  });
}

export function useSetPublishToOrg(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { specs?: boolean; item_digests?: boolean; stack_health?: boolean }) => api.setPublishToOrg(projectId, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

/** GRPH-2406, GRPH-2726: the project override (true/false, or null to inherit the org default) that opts
 * PRDs in to the standing watcher as they are approved. */
export function useSetWatcherOptInOnApproval(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (on: boolean | null) => api.setWatcherOptInOnApproval(projectId, on),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

/** GRPH-3110: the project's arbiter switch, and whether this person may change it. */
export function useArbiter(projectId: string) {
  return useQuery({ queryKey: keys.arbiter(projectId), queryFn: () => api.arbiter(projectId), enabled: !!projectId });
}

/** GRPH-3112: the agreement numbers for the arbiter's recommendations, per question kind. */
export function useRulingsSummary(projectId: string, enabled = true) {
  return useQuery({
    queryKey: keys.rulingsSummary(projectId),
    queryFn: () => api.rulingsSummary(projectId),
    enabled: !!projectId && enabled,
  });
}

/** GRPH-3110: turn the arbiter on or off (owner or admin). */
export function useSetArbiter(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (on: boolean) => api.setArbiter(projectId, on),
    onSuccess: (state) => qc.setQueryData(keys.arbiter(projectId), state),
  });
}

/** GRPH-3424: follow the server, or set the project's own on or off (owner or admin). Also refreshes the Arbiter page. */
export function useSetArbiterMode(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mode: "follow" | "on" | "off") => api.setArbiterMode(projectId, mode),
    onSuccess: (state) => {
      qc.setQueryData(keys.arbiter(projectId), state);
      void qc.invalidateQueries({ queryKey: keys.arbiterStatus });
      void qc.invalidateQueries({ queryKey: ["triage-feed", projectId] });
    },
  });
}

/** GRPH-3424: the server's arbiter setting. */
export function useArbiterSetting() {
  return useQuery({ queryKey: keys.arbiterSetting, queryFn: () => api.arbiterSetting() });
}

/** GRPH-3433: what the Arbiter page shows. Re-read every 15 s while the page is open. */
export function useArbiterStatus() {
  return useQuery({ queryKey: keys.arbiterStatus, queryFn: () => api.arbiterStatus(), refetchInterval: 15_000 });
}

/** GRPH-3426: the watcher keys; `enabled` false for a person who is not a server admin. */
export function useArbiterKeys(enabled: boolean, refetchMs: number | false = false) {
  return useQuery({ queryKey: keys.arbiterKeys, queryFn: () => api.arbiterKeys(), enabled, refetchInterval: refetchMs });
}

export function useChangeArbiterSetting() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (patch: { on?: boolean; model?: string; max_running?: number }) => api.setArbiterSetting(patch),
    onSuccess: (state) => {
      qc.setQueryData(keys.arbiterSetting, state);
      void qc.invalidateQueries({ queryKey: keys.arbiterStatus });
    },
  });
}

export function useMakeArbiterKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.makeArbiterKey(),
    onSuccess: () => void qc.invalidateQueries({ queryKey: keys.arbiterKeys }),
  });
}

export function useRevokeArbiterKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: string) => api.revokeArbiterKey(keyId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.arbiterKeys });
      void qc.invalidateQueries({ queryKey: keys.arbiterStatus });
    },
  });
}

/** GRPH-3200: turn "Look up industry standards" on or off (owner or admin). */
export function useSetArbiterStandards(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (standards: boolean) => api.setArbiterStandards(projectId, standards),
    onSuccess: (state) => qc.setQueryData(keys.arbiter(projectId), state),
  });
}

/** GRPH-2726: the org default; every project that inherits resolves to it, so projects refetch too. */
export function useSetOrgWatcherOptIn(orgId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (on: boolean) => api.setOrgWatcherOptIn(orgId, on),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.orgs });
      void qc.invalidateQueries({ queryKey: keys.projects });
    },
  });
}

/** Every readable project, archived ones included and marked (GRPH-1955). */
export function useProjectsIncludingArchived() {
  return useQuery({ queryKey: [...keys.projects, "include-archived"], queryFn: api.projectsIncludingArchived });
}

export function useArchiveProject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, reason }: { id: string; reason: string }) => api.archiveProject(id, reason),
    // The prefix also covers the switcher's summaries and the include-archived read.
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

export function useUnarchiveProject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.unarchiveProject(id),
    // The prefix also covers the switcher's summaries and the include-archived read.
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

export function useMembers(projectId: string) {
  return useQuery({ queryKey: ["members", projectId], queryFn: () => api.members(projectId), enabled: !!projectId });
}

export function useMe() {
  return useQuery({ queryKey: keys.me, queryFn: api.me });
}

/** Agree to the current license (GRPH-2107). The caller hands the returned user to AuthContext. */
export function useAcceptLicense() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.acceptLicense(),
    onSuccess: (u) => qc.setQueryData(keys.me, u),
  });
}

export function useProjects() {
  return useQuery({ queryKey: keys.projects, queryFn: () => api.projects() });
}

/** Every diagram citation in one document, one request (GRPH-2705).
 *
 *  `retry` is off: a failed check is "could not check", and a retry that later
 *  succeeded would show resolved for a request that had already failed. No refetch
 *  on focus either — the document's tokens are the key, so a new body is a new request.
 */
export function useDiagramCitations(projectId: string, tokens: readonly string[]) {
  return useQuery({
    queryKey: ["diagram-citations", projectId, tokens],
    queryFn: () => api.resolveDiagramCitations(projectId, [...tokens]),
    enabled: projectId !== "" && tokens.length > 0,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: Infinity,
  });
}

/** The caller's seats, including `access` (`write` | `read` | `none`). */
export function useMyMemberships() {
  return useQuery({ queryKey: ["my-memberships"], queryFn: () => api.myMemberships() });
}

/** Links this project is an end of, including removed ones (GRPH-2658). */
export function useProjectLinks(projectId: string) {
  return useQuery({
    queryKey: ["project-links", projectId],
    queryFn: () => api.projectLinks(projectId),
    enabled: !!projectId,
  });
}

/** The link's page (GRPH-3678): every few seconds while agents are at work, slowly otherwise. */
export function useLinkPage(linkId: string) {
  return useQuery({
    queryKey: ["link-page", linkId],
    queryFn: () => api.projectLinkPage(linkId),
    enabled: !!linkId,
    refetchInterval: (q) => {
      const s = q.state.data?.state;
      return s === "negotiating" || s === "nothing_to_agree" ? 3000 : 30000;
    },
  });
}

const refreshLink = (qc: ReturnType<typeof useQueryClient>, linkId: string) =>
  Promise.all([
    qc.invalidateQueries({ queryKey: ["link-page", linkId] }),
    qc.invalidateQueries({ queryKey: ["link-negotiation", linkId] }),
    qc.invalidateQueries({ queryKey: ["project-links"] }),
  ]);

/** The text to sign, its hash, and what changed since this person last signed (GRPH-3679). */
export function useLinkNegotiation(linkId: string, enabled = true) {
  return useQuery({
    queryKey: ["link-negotiation", linkId],
    queryFn: () => api.linkNegotiation(linkId),
    enabled: !!linkId && enabled,
    retry: false,
  });
}

export function useSignLinkContract(linkId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (hash: string) => api.signLinkContract(linkId, hash),
    // A refused signature still refetches: the page then shows the text as it is now.
    onSettled: () => refreshLink(qc, linkId),
  });
}

export function useSendBackLinkContract(linkId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (note: string) => api.sendBackLinkContract(linkId, note),
    onSettled: () => refreshLink(qc, linkId),
  });
}

export function useAnswerLinkClause(linkId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: LinkAnswerBody) => api.answerLinkClause(linkId, body),
    onSettled: () => { void refreshLink(qc, linkId); void qc.invalidateQueries({ queryKey: ["triage-feed"] }); },
  });
}

export function usePutLinkActions(linkId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ direction, actions }: { direction: "forward" | "back"; actions: string[] }) =>
      api.putLinkActions(linkId, direction, actions),
    onSettled: () => refreshLink(qc, linkId),
  });
}

export function useCreateProjectLink(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (arg: string | { to: string; ask: ProjectLinkAsk }) =>
      typeof arg === "string"
        ? api.createProjectLink(projectId, arg)
        : api.createProjectLink(projectId, arg.to, arg.ask),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["project-links", projectId] }),
  });
}

export function useAnswerProjectLink(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ linkId, accept }: { linkId: string; accept: boolean }) =>
      api.answerProjectLink(linkId, accept),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["project-links", projectId] }),
  });
}

export function useRemoveProjectLink(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (linkId: string) => api.removeProjectLink(projectId, linkId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["project-links", projectId] }),
  });
}

/** PATCH a project and refresh every surface that paints its tile or accent. */
export function useUpdateProject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: Partial<Project> }) => api.updateProject(id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

/** Switcher rows for every readable project (GRPH-1131). One aggregate read, not N collections. */
export function useProjectSummaries(enabled = true) {
  return useQuery({ queryKey: keys.projectSummaries, queryFn: () => api.projectSummaries(), enabled });
}

export function useItems(projectId?: string) {
  return useQuery({ queryKey: [...keys.items, projectId], queryFn: () => api.items(projectId), enabled: !!projectId });
}

/** One item's full record — description, evidence, bounce reason — which the list omits. */
export function useItem(id: string | undefined, enabled = true) {
  return useQuery({ queryKey: [...keys.items, "detail", id], queryFn: () => api.item(id!), enabled: !!id && enabled });
}

export function useUpdateItem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: Partial<ItemDetail> }) => api.updateItem(id, body),
    onMutate: async ({ id, body }) => {
      await qc.cancelQueries({ queryKey: keys.items });
      // The `items` prefix holds both the project lists (Item[]) and the per-item detail
      // (ItemDetail, see useItem) — patch each by its shape, never .map an object.
      const prev = qc.getQueriesData<Item[] | ItemDetail>({ queryKey: keys.items });
      qc.setQueriesData<Item[] | ItemDetail>({ queryKey: keys.items }, (old) => {
        if (Array.isArray(old)) return old.map((it) => (it.id === id ? { ...it, ...body } : it));
        return old && old.id === id ? { ...old, ...body } : old;
      });
      return { prev };
    },
    onError: (_e, _v, ctx) => ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data)),
    onSettled: () => qc.invalidateQueries({ queryKey: keys.items }),
  });
}

export function useOwnerClose() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: { id: string } & OwnerCloseBody) => api.ownerClose(id, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.items }),
  });
}

/** Close as a duplicate or superseded, as the project owner (GRPH-1671). */
export function useResolveItem() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      kind,
      of,
      reason,
    }: {
      id: string;
      kind: "duplicate" | "superseded";
      of: string;
      reason?: string;
    }) => api.resolveItem(id, { kind, of, reason }),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.items }),
  });
}

export function useCreateItem(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ItemCreateBody) => api.createItem(projectId, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.items }),
  });
}

/** The project's maintenance line, or null when it has none (GRPH-1681). */
export function useMaintenanceLine(projectId?: string) {
  return useQuery({ queryKey: ["line", projectId], queryFn: () => api.line(projectId!), enabled: !!projectId });
}

/** Open fixes with no PRD and no line (GRPH-1686); a done fix is not listed (GRPH-2071). An error stays an error: it is never read as 0. */
export function useUnscopedFixes(projectId?: string) {
  return useQuery({
    queryKey: ["line", projectId, "unscoped"],
    queryFn: () => api.unscopedFixes(projectId!),
    enabled: !!projectId,
  });
}

/** The full item list (descriptions included), fetched only while `enabled`. */
export function useItemsFull(projectId?: string, enabled = true) {
  return useQuery({
    queryKey: [...keys.items, "full", projectId],
    queryFn: () => api.itemsFull(projectId),
    enabled: !!projectId && enabled,
  });
}

/**
 * Put one unscoped fix on the project's line (GRPH-1744). No optimistic patch: a refused move
 * must leave the row where it was. Success refreshes the items (the Maintenance count) and the
 * line reads (the unscoped count).
 */
export function usePutOnLine(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, lineId }: { id: string; lineId: string }) => api.updateItem(id, { line_id: lineId }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: keys.items });
      qc.invalidateQueries({ queryKey: ["line", projectId] });
    },
  });
}

export function useCreateLine(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.createLine(projectId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["line", projectId] }),
  });
}

export function useReorderItems() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (orderedIds: string[]) => api.reorderItems(orderedIds),
    onMutate: async (orderedIds) => {
      await qc.cancelQueries({ queryKey: keys.items });
      const prev = qc.getQueriesData<Item[] | ItemDetail>({ queryKey: keys.items });
      // Only the lists reorder; a cached ItemDetail under the same prefix is left alone.
      qc.setQueriesData<Item[] | ItemDetail>({ queryKey: keys.items }, (old) => {
        if (!Array.isArray(old)) return old;
        const map = new Map(old.map((i) => [i.id, i]));
        return orderedIds.map((id, idx) => ({ ...map.get(id)!, sort_order: idx }));
      });
      return { prev };
    },
    onError: (_e, _v, ctx) => ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data)),
    onSettled: () => qc.invalidateQueries({ queryKey: keys.items }),
  });
}

export function useShards(projectId?: string, limit?: number) {
  return useQuery({
    queryKey: [...keys.shards, projectId, limit ?? null],
    queryFn: () => api.shards(projectId, limit),
    enabled: !!projectId,
  });
}

/**
 * The shell's badge numbers, in one small request.
 *
 * The nav and the project bar previously called `useItems`, `useRequests`,
 * `useCandidateShards` and `useShards` purely to read `.length` off them, so every route paid
 * for the whole project: 765 KB of items, 740 KB of shards, 621 KB of candidates (GRPH-431).
 * Anything that needs the rows themselves still fetches them — this is only for counting.
 *
 * `include` asks for a measure the server computes only on request (`triage_waiting`, the
 * Triage page's own count, GRPH-2143). Home and the sidebar's Triage badge pass it; the server
 * holds its blocker and collision part between changes, so the shell's read stays bounded
 * (GRPH-2352).
 */
export function useCounts(projectId?: string, include: readonly CountsInclude[] = []) {
  return useQuery({
    // A prefix of `keys.counts(projectId)`, so invalidating the shell's counts refreshes these too.
    queryKey: include.length ? [...keys.counts(projectId), ...include] : keys.counts(projectId),
    // The shell's read passes no `include` at all, so its call is the plain one.
    queryFn: () => (include.length ? api.counts(projectId!, include) : api.counts(projectId!)),
    enabled: !!projectId,
  });
}

export function useAddShard(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { text: string; scope?: string }) => api.addShard(projectId, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.shards }),
  });
}

const CANDIDATE_FETCH_MS = 30_000;

function withFetchTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(
      () => reject(new Error(`${label} timed out after ${Math.round(ms / 1000)}s`)),
      ms,
    );
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (err) => {
        window.clearTimeout(timer);
        reject(err);
      },
    );
  });
}

export function useCandidateShards(projectId?: string) {
  return useQuery({
    queryKey: ["shard-candidates", projectId],
    queryFn: () =>
      withFetchTimeout(api.candidateShards(projectId), CANDIDATE_FETCH_MS, "Memory review queue"),
    enabled: !!projectId,
  });
}

export function useCandidateClusters(projectId?: string) {
  return useQuery({
    queryKey: ["shard-clusters", projectId],
    queryFn: () => api.candidateClusters(projectId),
    enabled: !!projectId,
  });
}

export function useScoredCandidates(projectId?: string) {
  return useQuery({
    queryKey: ["shard-scored", projectId],
    queryFn: () => api.scoredCandidates(projectId),
    enabled: !!projectId,
  });
}

// AL-227: shards the scorer published/rejected without a human — the review lane.
export function useAutoActions(projectId?: string) {
  return useQuery({
    queryKey: ["shard-auto-actions", projectId],
    queryFn: () => api.autoActions(projectId),
    enabled: !!projectId,
  });
}

/** GRPH-995: which judge grades this project's candidates, and whether it can answer.
 *  Read alongside the queue, never derived from it — a queue of ungraded rows cannot tell
 *  you whether the judge is off, absent, or failing. */
export function useJudgeStatus(projectId?: string) {
  return useQuery({
    queryKey: ["memory-judge-status", projectId],
    queryFn: () => api.judgeStatus(projectId),
    enabled: !!projectId,
  });
}

function invalidateReview(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["shard-candidates"] });
  qc.invalidateQueries({ queryKey: ["shard-clusters"] });
  qc.invalidateQueries({ queryKey: ["shard-scored"] });
  qc.invalidateQueries({ queryKey: ["shard-auto-actions"] });
  qc.invalidateQueries({ queryKey: ["memory-judge-status"] });
  qc.invalidateQueries({ queryKey: ["memory-queues"] });
  qc.invalidateQueries({ queryKey: ["memory-stale"] });
  qc.invalidateQueries({ queryKey: keys.shards });
}

export function useReviewShard() {
  const qc = useQueryClient();
  const invalidate = () => invalidateReview(qc);
  return {
    publish: useMutation({ mutationFn: (id: string) => api.publishShard(id), onSuccess: invalidate }),
    reject: useMutation({ mutationFn: (id: string) => api.rejectShard(id), onSuccess: invalidate }),
  };
}

// AL-227: undo an auto-action — return the shard to the candidate queue.
export function useUndoAutoShard() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.undoAutoShard(id),
    onSuccess: () => invalidateReview(qc),
  });
}

/** On-demand LLM judge (GRPH-650). Advisory — does not mutate the queue.
 *
 *  It CAN change the judge's own status: asking a decider that cannot answer is what records
 *  the failure against its credential row (GRPH-995), so the banner is re-read rather than
 *  left displaying the answer from before the question was asked. */
export function useJudgeShard() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.judgeShard(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["memory-judge-status"] }),
  });
}

/** GRPH-1175: the five queue counts. A queue whose source failed arrives as `failed`. */
export function useMemoryQueues(projectId?: string) {
  return useQuery({
    queryKey: ["memory-queues", projectId],
    queryFn: () => api.memoryQueues(projectId!),
    enabled: !!projectId,
  });
}

/** GRPH-1175: published shards that are stale or reported wrong, with the judge's call. */
export function useStaleShards(projectId?: string) {
  return useQuery({
    queryKey: ["memory-stale", projectId],
    queryFn: () => api.staleShards(projectId!),
    enabled: !!projectId,
  });
}

/** Retire a published shard (restorable for 14 days), restore it, keep it (resets staleness), or apply the judge's
 *  recommendations in bulk. Each re-reads the queues: a retire moves a row out of Stale. */
export function useSetShardClass() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; shardClass: ShardClass | "" }) => api.setShardClass(v.id, v.shardClass),
    onSuccess: () => invalidateReview(qc),
  });
}

export function useStaleActions() {
  const qc = useQueryClient();
  const invalidate = () => invalidateReview(qc);
  return {
    retire: useMutation({ mutationFn: (id: string) => api.retireShard(id), onSuccess: invalidate }),
    restore: useMutation({ mutationFn: (id: string) => api.restoreShard(id), onSuccess: invalidate }),
    keep: useMutation({ mutationFn: (id: string) => api.keepShard(id), onSuccess: invalidate }),
    apply: useMutation({
      mutationFn: (ids: string[]) => api.applyRecommendations(ids),
      onSuccess: invalidate,
    }),
  };
}

export function usePromoteCluster() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { publishId: string; rejectIds: string[] }) =>
      api.promoteCluster(v.publishId, v.rejectIds),
    onSuccess: () => invalidateReview(qc),
  });
}

/** PRD-38: the Harness page's whole read. Every number arrives with its `n` attached. */
export function useHarness(
  projectId?: string,
  opts: { versions?: "current" | "all"; windowDays?: number } = {},
) {
  const versions = opts.versions ?? "current";
  return useQuery({
    queryKey: keys.harness(projectId ?? "", versions, opts.windowDays),
    queryFn: () => api.harness(projectId!, { versions, windowDays: opts.windowDays }),
    enabled: !!projectId,
  });
}

export function useHarnessGuidance(projectId?: string, opts: { windowDays?: number } = {}) {
  return useQuery({
    queryKey: keys.harnessGuidance(projectId ?? "", opts.windowDays),
    queryFn: () => api.harnessGuidance(projectId!, { windowDays: opts.windowDays }),
    enabled: !!projectId,
  });
}

/** GRPH-P126: the Impact read; the range is part of the key, so changing it refetches. */
export function useHarnessImpact(projectId: string | undefined, days: number) {
  return useQuery({
    queryKey: keys.harnessImpact(projectId ?? "", days),
    queryFn: () => api.harnessImpact(projectId!, { days }),
    enabled: !!projectId,
  });
}

/** GRPH-2984: the Flow page; the period, filters and comparison are part of the key. */
export function useFlowPage(projectId: string | undefined, query: FlowPageQuery) {
  return useQuery({
    queryKey: keys.flowPage(projectId ?? "", query),
    queryFn: () => api.flowPage(projectId!, query),
    enabled: !!projectId,
  });
}

/** GRPH-2984: one item's timeline; fetched only once the row is opened. */
export function useFlowItem(projectId: string | undefined, itemKey: string | null) {
  return useQuery({
    queryKey: keys.flowItem(projectId ?? "", itemKey ?? ""),
    queryFn: () => api.flowItem(projectId!, itemKey!),
    enabled: !!projectId && !!itemKey,
  });
}

/** GRPH-P117: the savings measure for the chosen window. A below-floor row is still served
 *  with its n — the panel greys it; it is never a saving. */
export function useHarnessSavings(projectId?: string, opts: { windowDays?: number } = {}) {
  return useQuery({
    queryKey: keys.harnessSavings(projectId ?? "", opts.windowDays),
    queryFn: () => api.harnessSavings(projectId!, { windowDays: opts.windowDays }),
    enabled: !!projectId,
  });
}

/** PRD-62 S5: per-entitlement headroom and the org utilization rollup. A 402 (org off a
 *  capacity plan) is an error the Capacity tab shows the server's message for, so it does not retry. */
export function useHarnessCapacity(projectId?: string) {
  return useQuery({
    queryKey: keys.harnessCapacity(projectId ?? ""),
    queryFn: () => api.harnessCapacity(projectId!),
    enabled: !!projectId,
    retry: false,
  });
}

/** The fallback ladder in force for the caller: policy, their override, what resolves. */
export function useHarnessLadder(projectId?: string) {
  return useQuery({
    queryKey: keys.harnessLadder(projectId ?? ""),
    queryFn: () => api.harnessLadder(projectId!),
    enabled: !!projectId,
    retry: false,
  });
}

/** GRPH-1712: the routing replay for a draft policy, keyed on project and the draft itself. */
export function useHarnessReplay(projectId: string | undefined, proposal: RoutingReplayProposal) {
  return useQuery({
    queryKey: ["harness-replay", projectId ?? "", proposal] as const,
    queryFn: () => api.harnessReplay(projectId!, proposal),
    enabled: !!projectId,
    retry: false,
  });
}

/** A block's pieces (GRPH-2840). A drain moves them while the panel is open, so it re-reads. */
export function useItemPieces(itemId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["item-pieces", itemId] as const,
    queryFn: () => api.itemPieces(itemId),
    enabled,
    refetchInterval: 15_000,
  });
}

/** What each attempt's child was told (GRPH-3731). */
export function useItemInstructions(itemId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["item-instructions", itemId] as const,
    queryFn: () => api.itemInstructions(itemId),
    enabled,
  });
}

export function useHarnessRouting(itemId?: string) {
  return useQuery({
    queryKey: ["harness-routing", itemId ?? ""] as const,
    queryFn: () => api.harnessRouting(itemId!),
    enabled: !!itemId,
    retry: false,
  });
}

/** Write the caller's ladder through PUT /fleet/profile. The PUT replaces the whole profile, so
 *  the rest of it is read fresh and sent back unchanged; `ladder: null` clears the override. */
export function useSaveHarnessLadder(projectId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (ladder: string[] | null) => {
      const read = await api.fleetProfile(projectId);
      const p = read.override ?? read.profile;
      return api.saveFleetProfile({
        project_id: projectId ?? null, defaults: p?.defaults ?? [], weights: p?.weights ?? {},
        excludes: p?.excludes ?? [], budget_tokens: p?.budget_tokens ?? null, mix: p?.mix ?? null, ladder,
      });
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["harness-ladder", projectId] });
      qc.invalidateQueries({ queryKey: ["fleet-profile"] });
    },
  });
}

/** PRD-38 D7: the drafted recommendations, and the mark that quiets one until its numbers move. */
/** The open bench request, else the latest; polls while one is open. */
export function useBenchRequest(projectId?: string) {
  return useQuery({
    queryKey: keys.benchRequest(projectId ?? ""),
    queryFn: () => api.benchRequest(projectId!),
    enabled: !!projectId,
    retry: false,
    refetchInterval: (q) => {
      const st = q.state.data?.request?.status;
      return st === "queued" || st === "running" ? 5000 : false;
    },
  });
}

export function useCreateBenchRequest(projectId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mode: "quick" | "full" = "quick") => api.createBenchRequest(projectId!, mode),
    onSuccess: (request) => {
      qc.setQueryData(keys.benchRequest(projectId ?? ""), { request });
    },
  });
}

export function useHarnessCards(projectId?: string) {
  return useQuery({
    queryKey: keys.harnessCards(projectId ?? ""),
    queryFn: () => api.harnessRecommendations(projectId!),
    enabled: !!projectId,
  });
}

export function useMarkHarnessCard(projectId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { card_key: string; evidence_hash: string; action: "accept" | "dismiss" }) =>
      api.markHarnessRecommendation({ project_id: projectId!, ...body }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["harness-cards", projectId] });
    },
  });
}

export function useLessons(projectId?: string, filters?: LessonFilters) {
  return useQuery({
    queryKey: keys.lessons(projectId ?? "", filters),
    queryFn: () => api.lessons(projectId!, filters),
    enabled: !!projectId,
  });
}

export function useLesson(projectId?: string, id?: string) {
  return useQuery({
    queryKey: keys.lesson(projectId ?? "", id ?? ""),
    queryFn: () => api.lesson(projectId!, id!),
    enabled: !!projectId && !!id,
  });
}

function invalidateLessons(qc: ReturnType<typeof useQueryClient>, projectId: string, id: string) {
  qc.invalidateQueries({ queryKey: ["lessons", projectId] });
  qc.invalidateQueries({ queryKey: keys.lesson(projectId, id) });
}

export function useRecordLessonOutcome(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; kind: string; detail: string }) =>
      api.recordLessonOutcome(v.id, { kind: v.kind, detail: v.detail }),
    onSuccess: (row, v) => {
      qc.setQueryData(keys.lesson(projectId, v.id), row);
      invalidateLessons(qc, projectId, v.id);
    },
  });
}

export function usePromoteOrgLesson(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; override_reason?: string }) =>
      api.promoteOrgLesson(v.id, v.override_reason),
    onSuccess: (row, v) => {
      qc.setQueryData(keys.lesson(projectId, v.id), row);
      invalidateLessons(qc, projectId, v.id);
    },
  });
}

/** Retire a published lesson into a keeper (overlap sweep). Records `retired_into` on the event. */
export function useRetireLessonInto(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { id: string; intoId: string }) => api.retireShard(v.id, v.intoId),
    onSuccess: (_row, v) => {
      invalidateLessons(qc, projectId, v.id);
    },
  });
}

export function useRequests(projectId?: string) {
  return useQuery({ queryKey: [...keys.requests, projectId], queryFn: () => api.requests(projectId), enabled: !!projectId });
}

export function useTriageQueue(projectId: string) {
  return useQuery({
    queryKey: ["triage", projectId],
    queryFn: () => api.triageQueue(projectId),
    enabled: !!projectId,
  });
}

/** The unified triage feed. Not polled: the queue under a keyboard must not shift mid-press. */
export function useTriageFeed(projectId: string) {
  return useQuery({
    queryKey: ["triage-feed", projectId],
    queryFn: () => api.projectTriage(projectId),
    enabled: !!projectId,
  });
}

/** A second read of the feed, only while the open question waits on the arbiter (GRPH-3353). The
 *  page takes the open ticket's `decision` from it, so the queue itself still never shifts.
 *  Generation 0 starts from the feed fetched on this visit. A cached or later opening
 *  gets a new generation with no seed, so the opening read starts after selection. */
export function useTriageWatch(
  projectId: string, intervalMs: number | false,
  seed: { data: TriageFeed | undefined; updatedAt: number },
  generation = 0,
) {
  // Generations restart on each visit. A previous visit's watch must never settle this one.
  const visit = React.useId();
  return useQuery({
    queryKey: ["triage-watch", projectId, visit, generation],
    queryFn: () => api.projectTriage(projectId),
    enabled: !!projectId && intervalMs !== false,
    refetchInterval: intervalMs,
    ...(generation === 0
      ? { initialData: () => seed.data, initialDataUpdatedAt: () => seed.updatedAt }
      : {}),
    staleTime: Infinity,
  });
}

export function useAcceptRequest(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.acceptRequest(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["triage", projectId] });
      qc.invalidateQueries({ queryKey: keys.requests });
      qc.invalidateQueries({ queryKey: keys.items });
    },
  });
}

export function useVoteRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, delta }: { id: string; delta: number }) => api.voteRequest(id, delta),
    onMutate: async ({ id, delta }) => {
      await qc.cancelQueries({ queryKey: keys.requests });
      const prev = qc.getQueriesData<RequestItem[]>({ queryKey: keys.requests });
      qc.setQueriesData<RequestItem[]>({ queryKey: keys.requests }, (old) =>
        old?.map((r) => (r.id === id ? { ...r, votes: Math.max(0, r.votes + delta) } : r)),
      );
      return { prev };
    },
    onError: (_e, _v, ctx) => ctx?.prev?.forEach(([key, data]) => qc.setQueryData(key, data)),
    onSettled: () => qc.invalidateQueries({ queryKey: keys.requests }),
  });
}

export function useLinkRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, itemId }: { id: string; itemId: string | null }) =>
      api.linkRequest(id, itemId),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.requests }),
  });
}

export function usePublishRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.publishRequest(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.requests }),
  });
}

export function useUnpublishRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.unpublishRequest(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.requests }),
  });
}

export function useRequestComments(id: string) {
  return useQuery({
    queryKey: ["request-comments", id],
    queryFn: () => api.requestComments(id),
    enabled: !!id,
  });
}

export function useCreateRequestComment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body, visibility }: { id: string; body: string; visibility: "public" | "private" }) =>
      api.createRequestComment(id, body, visibility),
    onSuccess: (_d, { id }) => {
      void qc.invalidateQueries({ queryKey: ["request-comments", id] });
      void qc.invalidateQueries({ queryKey: keys.requests });
    },
  });
}

/**
 * GRPH-1229: at most one roster read in flight per project, and at most one queued behind it.
 *
 * The interval was never the overlap — React Query restarts it on every fetch and joins an
 * in-flight read. `refetch()` and `invalidateQueries` are: both default to `cancelRefetch`,
 * which abandons the pending read and starts another, while the server (which never sees the
 * abandon — `api.fleet` takes no signal) keeps computing the first. With a 10s roster every
 * roster action stacked one more full read on the server. A read asked for while one is
 * pending now waits for it and then runs once, so it still sees the write that prompted it;
 * any further asks in that window join the queued read rather than adding their own.
 */
type FleetRead = ReturnType<typeof api.fleet>;
const fleetReads = new Map<string, { running: Promise<unknown>; queued?: FleetRead }>();

function readFleet(projectId?: string): FleetRead {
  const k = projectId ?? "";
  const slot = fleetReads.get(k);
  if (slot?.queued) return slot.queued;
  const start = (): FleetRead => {
    const read = api.fleet(projectId);
    const running: Promise<unknown> = read.catch(() => {}).finally(() => {
      const cur = fleetReads.get(k);
      if (cur?.running === running && !cur.queued) fleetReads.delete(k);
    });
    fleetReads.set(k, { running });
    return read;
  };
  if (!slot) return start();
  slot.queued = slot.running.then(start);
  return slot.queued;
}

export function useFleet(projectId?: string, paused = false) {
  // Polled: presence is derived from last contact, so the roster only changes when time
  // passes. Without a refetch an agent that died stays green until somebody navigates away.
  return useQuery({
    queryKey: ["fleet", projectId],
    queryFn: () => readFleet(projectId),
    // Gated: without a project the server resolves the request against its default one,
    // so an ungated call renders another project's fleet for a frame before the real
    // one arrives. Harmless-looking, and exactly the class of thing D1 deleted.
    enabled: !!projectId,
    // `paused` (GRPH-2937): Live's Pause stops this observer's poll.
    refetchInterval: paused ? false : 15000,
  });
}

/**
 * The editable tier map (GRPH-1003 / PRD-47 G3).
 *
 * Its own query rather than a read off `useFleet`, which polls every 15s: the panel holds an
 * unsaved draft, and a poll landing underneath it is how an operator loses an edit they were
 * mid-way through. Not polled for the same reason. Gated on the project id exactly like
 * `useFleet` — without one the server resolves against its default project, which would
 * render (and then SAVE) another deployment's tier map.
 */
export function useFleetTierMap(projectId?: string) {
  return useQuery({
    queryKey: keys.fleetTierMap(projectId),
    queryFn: () => api.fleetTierMap(projectId),
    enabled: !!projectId,
  });
}

/**
 * Save the draft overrides. Both writes seed the cache from the response, so the panel's
 * "what is saved" baseline moves without a second round trip — and `fleet` is invalidated
 * because its `matrix` carries the same cells.
 *
 * `projectId` is required here where the read above gates on it: a write with no project has
 * no honest fallback, and `project_id: ""` would be a wrong-project write rather than a
 * refused one (PRD-21 D1.1).
 */
export function useSaveFleetTierMap(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (cells: { harness: string; tier: string; model: string | null }[]) =>
      api.saveFleetTierMap({ project_id: projectId, cells }),
    onSuccess: (map) => {
      qc.setQueryData(keys.fleetTierMap(projectId), map);
      qc.invalidateQueries({ queryKey: ["fleet", projectId] });
    },
  });
}

/** Drop every override for the project. What remains is the packaged matrix, not blanks. */
export function useClearFleetTierMap(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.clearFleetTierMap(projectId),
    onSuccess: (map) => {
      qc.setQueryData(keys.fleetTierMap(projectId), map);
      qc.invalidateQueries({ queryKey: ["fleet", projectId] });
    },
  });
}

/**
 * Observe Live board (PRD-33 D7). Polls at the interval the SERVER reports — same
 * contract as presence. Asking faster than agents heartbeat is fake freshness.
 */
export function useLive(projectId?: string, user?: string | null, paused = false) {
  const [intervalMs, setIntervalMs] = React.useState(50_000);
  return useQuery({
    queryKey: ["live", projectId, user ?? ""],
    queryFn: async () => {
      const res = await api.live(projectId!, user);
      if (res.heartbeat_interval_seconds > 0) {
        setIntervalMs(res.heartbeat_interval_seconds * 1000);
      }
      return res;
    },
    // `paused` (GRPH-2937): Live's Pause stops this observer's poll. The sidebar's own
    // observer of the same key is not Live's to stop.
    refetchInterval: paused ? false : intervalMs,
    enabled: !!projectId,
  });
}

/** The Live rooms (GRPH-P144): one project and its linked projects, each with its board.
 *  Polls at the interval the server reports, like the single board. */
export function useLiveRooms(projectId?: string, paused = false) {
  const [intervalMs, setIntervalMs] = React.useState(50_000);
  return useQuery({
    queryKey: ["live-rooms", projectId],
    queryFn: async () => {
      const res = await api.liveRooms(projectId!);
      const secs = res.rooms[0]?.board.heartbeat_interval_seconds ?? 0;
      if (secs > 0) setIntervalMs(secs * 1000);
      return res;
    },
    // GRPH-2937: Pause stops polling; it does not only freeze what is drawn.
    refetchInterval: paused ? false : intervalMs,
    enabled: !!projectId,
  });
}

/** Live "All projects" (GRPH-2937): each readable project's own room, one rooms read per
 *  project, keeping only the `self` room so a linked project is not drawn twice. */
export function useLiveRoomsAll(projectIds: string[], enabled: boolean, paused = false) {
  return useQueries({
    queries: projectIds.map((id) => ({
      queryKey: ["live-rooms", id],
      queryFn: () => api.liveRooms(id),
      refetchInterval: paused ? (false as const) : 50_000,
      enabled,
    })),
  });
}

/** The Stage Strip for one project (GRPH-P144): agents working at each stage now. Polled at
 *  heartbeat cadence like the board it is read from. */
export function useLiveStages(projectId?: string) {
  return useQuery({
    queryKey: ["live-stages", projectId],
    queryFn: () => api.liveStages(projectId!),
    refetchInterval: 50_000,
    enabled: !!projectId,
  });
}

/** The Runs report (GRPH-2215). Polled slowly: a run changes at drain cadence, not per call. */
export function useRuns(projectId: string | undefined, filter: RunsFilter = {}) {
  return useQuery({
    queryKey: ["runs", projectId, filter.outcome ?? "", filter.scope ?? "", filter.machine ?? ""],
    queryFn: () => api.runs(projectId!, filter),
    refetchInterval: 60_000,
    enabled: !!projectId,
  });
}

/**
 * One agent's feed (PRD-34 D6). Fetched only while the row is expanded, on the BOARD's clock —
 * the board learned `heartbeat_interval_seconds` from the server, and a second cadence for
 * the timeline would be a freshness the rows do not have (D9).
 */
export function useLiveFeed(projectId: string | undefined, agentId: string, intervalMs: number, enabled: boolean) {
  return useQuery({
    queryKey: ["live-feed", projectId, agentId],
    queryFn: () => api.liveFeed(projectId!, agentId),
    refetchInterval: intervalMs,
    enabled: enabled && !!projectId,
  });
}

/** The project-wide stream: the last calls across every agent, newest first. */
export function useLiveProjectFeed(projectId: string | undefined, intervalMs: number, enabled: boolean) {
  return useQuery({
    queryKey: ["live-feed", projectId, "project"],
    queryFn: () => api.liveProjectFeed(projectId!),
    refetchInterval: intervalMs,
    enabled: enabled && !!projectId,
  });
}

/**
 * Live presence for the graph views (PRD-20 D4).
 *
 * **Polled at the interval the SERVER reports**, not a hardcoded number: presence is only as
 * fresh as the heartbeat that feeds it, and asking faster than agents report renders a
 * confidence we do not have. The payload carries `heartbeat_interval_seconds`, so the cadence
 * corrects itself on the first response rather than needing a second call to learn it.
 * `enabled` lets a view that is not showing a graph stop paying for the poll at all.
 */
export function useFleetPresence(projectId?: string, enabled = true) {
  const [intervalMs, setIntervalMs] = React.useState(50_000);
  return useQuery({
    queryKey: ["fleet-presence", projectId],
    queryFn: async () => {
      const res = await api.fleetPresence(projectId);
      if (res.heartbeat_interval_seconds > 0) {
        setIntervalMs(res.heartbeat_interval_seconds * 1000);
      }
      return res;
    },
    refetchInterval: intervalMs,
    enabled: enabled && !!projectId,
  });
}

export function useApiKeys() {
  return useQuery({ queryKey: keys.apiKeys, queryFn: () => api.apiKeys() });
}

/** The bell's feed. Polled so a hand-off shows up without a reload; a failure stays an error. */
export function useMyAlerts(paused = false) {
  return useQuery({
    queryKey: ["my-alerts"],
    queryFn: () => api.myAlerts(),
    // `paused` (GRPH-2937): Live's Pause stops this observer's poll; the bell's own observer
    // of the same key keeps its interval.
    refetchInterval: paused ? false : 30_000,
    // A backgrounded tab pauses the interval; refetch on return (this query only, GRPH-1654).
    refetchOnWindowFocus: !paused,
  });
}

export function usePushStatus() {
  return useQuery({ queryKey: ["push-status"], queryFn: () => api.pushStatus() });
}

export function usePushSubscribe() {
  return useMutation({ mutationFn: (sub: { endpoint: string; keys: { p256dh: string; auth: string } }) => api.pushSubscribe(sub) });
}

export function useReadAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.readAlert(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["my-alerts"] }),
  });
}

/** The box's HTTPS status. No cache: a stale names list after a reissue is the lie to avoid. */
export function useHttpsStatus() {
  return useQuery({ queryKey: keys.https, queryFn: () => api.httpsStatus(), staleTime: 0, retry: false });
}

export function useHttpsNames() {
  const qc = useQueryClient();
  const done = () => qc.invalidateQueries({ queryKey: keys.https });
  return {
    add: useMutation({ mutationFn: (n: string) => api.httpsAddName(n), onSuccess: done }),
    remove: useMutation({ mutationFn: (n: string) => api.httpsRemoveName(n), onSuccess: done }),
  };
}

/** The MCP sign-in address (GRPH-3068). An empty value goes back to the reported HTTPS address. */
export function useHttpsSignin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (address: string) => api.httpsSignin(address),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.https }),
  });
}

/** GRPH-3070: what the MCP client approval page shows for one authorization request. */
export function useOAuthConsent(req: OAuthAuthorizeRequest) {
  return useQuery({
    queryKey: ["oauth-consent", req],
    queryFn: () => api.oauthDescribe(req),
    staleTime: Infinity,
    retry: false,
  });
}

/** Approve or decline; each answers where to send the browser next (the client's address). */
export function useOAuthDecision(req: OAuthAuthorizeRequest) {
  return {
    approve: useMutation({
      mutationFn: (v: { projectId: string; access: OAuthAccess }) =>
        api.oauthApprove(req, v.projectId, v.access),
    }),
    deny: useMutation({ mutationFn: () => api.oauthDeny(req) }),
  };
}

/** GRPH-3076: connected MCP clients beside the API keys. */
export function useOAuthConnections() {
  return useQuery({ queryKey: keys.oauthConnections, queryFn: async () => (await api.oauthConnections()).connections });
}

/** End one connection; its tokens stop working at once, and its key leaves the key list. */
export function useEndOAuthConnection() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.endOAuthConnection(id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: keys.oauthConnections });
      void qc.invalidateQueries({ queryKey: keys.apiKeys });
    },
  });
}

/** Tier 2/3: upload, Let's Encrypt, stop using, and the redirect switch. Each returns the new status. */
export function useHttpsCertificate() {
  const qc = useQueryClient();
  const done = () => qc.invalidateQueries({ queryKey: keys.https });
  return {
    upload: useMutation({
      mutationFn: (v: { certificate: string; key: string; address: string }) =>
        api.httpsUpload(v.certificate, v.key, v.address),
      onSuccess: done,
    }),
    letsEncrypt: useMutation({ mutationFn: (d: string) => api.httpsLetsEncrypt(d), onSuccess: done }),
    stop: useMutation({ mutationFn: () => api.httpsStopUsing(), onSuccess: done }),
    redirect: useMutation({ mutationFn: (on: boolean) => api.httpsRedirect(on), onSuccess: done }),
  };
}

/**
 * Where the secure address of this box is, seen from this page (P83 D6). `onHttp`: the page is
 * open over plain http. `address`: the https:// address, only when the box says HTTPS is ready
 * (never guessed from a failed read), on the port the box reports (WEB_HTTPS_PORT, GRPH-2098) —
 * 8443 only when it reports none. `trusted` is "unknown" until a probe of that same address from
 * this browser succeeds.
 */
export function useSecureAddress(probe = false) {
  const status = useHttpsStatus();
  const onHttp = typeof window !== "undefined" && window.location.protocol === "http:";
  const available = !!status.data?.ready && status.data.names.length > 0;
  const address = available
    ? httpsAddress(window.location, reportedHttpsPort(status.data))
    : null;
  const trust = useQuery({
    queryKey: ["https-trust", address],
    queryFn: () => probeTrust(address as string),
    enabled: probe && onHttp && !!address,
    staleTime: 0,
    retry: false,
  });
  return { onHttp, address, trusted: trust.data === "trusted", trustKnown: trust.data !== undefined };
}

export function useLinkOversight(orgId?: string) {
  return useQuery({
    queryKey: ["link-oversight", orgId ?? ""],
    queryFn: () => api.linkOversight(orgId!),
    enabled: !!orgId,
    refetchInterval: 30_000,
  });
}

/** One act on a link or its thread; refreshes the oversight view and the bell. */
export function useLinkAct() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (act: () => Promise<unknown>) => act(),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["link-oversight"] });
      qc.invalidateQueries({ queryKey: ["my-alerts"] });
    },
  });
}

/** One run's detail (GRPH-2216). Left-behind checks run on each read, so no long cache. */
export function useRunDetail(projectId: string | undefined, runId: string | undefined) {
  return useQuery({
    queryKey: ["run", projectId, runId],
    queryFn: () => api.runDetail(projectId!, runId!),
    enabled: !!projectId && !!runId,
  });
}
