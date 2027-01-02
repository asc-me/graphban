"""Rule registry (GRPH-1155 / PRD-P61 §3): every delivery rule, declared as data.

Describes rules that code already enforces; it creates no enforcement. A drawn rule must
never read as an enforced one, so `enforced` is reserved for a rule with a server refusal
path, and `tests/test_rules_registry.py` fails the PR that moves an enforcer without moving
its entry here.
"""
# area: rules
from __future__ import annotations

import ast
import dataclasses
import fnmatch
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import Item
from app.services import gitops, items
from app.version import __version__

ENFORCEMENTS = ("enforced", "checked", "external", "advisory", "unmeasured")
ENFORCER_KINDS = (
    "graphban_source", "ci_job", "scan", "skill", "doc", "context", "forge", "supervisor",
)
TRUTHS = ("db", "code", "repo_file", "derived")
SCOPES = ("project", "org", "platform")
CHANNELS = ("context", "skill", "doc")
#: GRPH-2367 / GRPH-P121 "Risk mark on rules": the risk class a refusal under a rule carries.
#: `high` — the work itself was wrong or unproven (red suite, unmet acceptance point, a test
#: that cannot fail, conflict with the base, change outside declared files, broken migration,
#: secret in a commit, unreviewed work). `standard` — the record was incomplete (missing
#: evidence, PR link or attestation line, naming or format) or the rule governs process or
#: permission rather than the work. The mark here is the single source of truth; the console
#: never derives or overrides it.
RISKS = ("high", "standard")
GITOPS_ALL_MODELS = gitops.GITOPS_MODELS

def matches_shared(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """True when `path` is a shared file: exact, a `/` or `/**` prefix, or a glob.

    `**/name` matches `name` at the repo root as well as any directory. `docs/**` matches
    `docs` and everything under it. The fleet's `worktree.path_matches` is the same rule
    for the merge-time regeneration; keep them together.
    """
    path = (path or "").strip().replace("\\", "/")
    if not path:
        return False
    for raw in patterns or ():
        pat = (raw or "").strip().replace("\\", "/")
        if not pat:
            continue
        if path == pat or (pat.endswith("/") and path.startswith(pat)):
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3].rstrip("/")
            if prefix and (path == prefix or path.startswith(prefix + "/")):
                return True
            continue
        if pat.startswith("**/"):
            rest = pat[3:]
            if rest and (path == rest or path.endswith("/" + rest)
                         or fnmatch.fnmatchcase(path, rest)):
                return True
        if any(c in pat for c in "*?[") and fnmatch.fnmatchcase(path, pat):
            return True
    return False


REPO_URL = "https://github.com/asc-me/graphban"
BACKEND_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Enforcer:
    kind: str
    ref: str
    #: For `graphban_source`: the refusal — an exception class the file raises, or a function
    #: in it that raises (tested by `raises_symbol`, not by a substring match).
    symbol: str = ""


@dataclass(frozen=True)
class Rule:
    id: str
    #: One of `STAGE_IDS` — the node of the flow (PRD-P61 §4) the rule governs.
    stage: str
    title: str
    summary: str
    enforcement: str
    enforcer: Enforcer
    truth: str
    scope: str = "project"
    channel: str | None = None
    models: tuple[str, ...] = GITOPS_ALL_MODELS
    gitops_field: str | None = None
    extra: dict = field(default_factory=dict)
    #: One of `RISKS`. Keyword-only and with no default: a rule declared without its mark does
    #: not construct, so no library rule can ship unmarked (GRPH-2367).
    risk: str = field(kw_only=True)

    def __post_init__(self) -> None:
        if self.risk not in RISKS:
            raise ValueError(f"rule {self.id!r} has risk {self.risk!r}; expected one of {RISKS}")


def _src(path: str, symbol: str = "") -> Enforcer:
    return Enforcer("graphban_source", path, symbol)


_GITOPS_CONTEXT = Enforcer("context", "get_context.gitops")

_GITOPS_RULES = (
    Rule("gitops.base_branch", "merge", "Base branch",
         "Which branch work is cut from and merged back to.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="base_branch",
         risk="standard"),
    Rule("gitops.no_push_to_base", "merge", "No push to base",
         "Agents open a pull request instead of pushing to the base branch.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="no_push_to_base",
         models=("prs_to_base", "prs_to_integration"), risk="high"),
    Rule("gitops.branch_name_pattern", "build", "Branch naming",
         "Branches follow the project's naming pattern.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context",
         gitops_field="branch_name_pattern", risk="standard"),
    Rule("gitops.pr_title_pattern", "merge", "PR title pattern",
         "Pull request titles follow the project's pattern.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="pr_title_pattern",
         models=("prs_to_base", "prs_to_integration"), risk="standard"),
    Rule("gitops.reviewer_bar", "review", "Reviewer bar",
         "What counts as a review: a Graphban sign-off, a forge approval, or both.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="reviewer_bar",
         risk="standard"),
    Rule("gitops.model", "merge", "Gitops model",
         "The branching model the project runs (which of the gitops presets).",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="model",
         risk="standard"),
    Rule("release.version_from", "release", "Version source",
         "Where the release version comes from (tag, semver or calver).",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="version_from",
         risk="standard"),
    Rule("release.release_defined_in", "release", "Release process location",
         "The single path or URL where the project's release process is written.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context",
         gitops_field="release_defined_in", risk="standard"),
    Rule("gitops.merge_method", "merge", "Merge method",
         "How the supervisor merges a PR: squash (default), merge or rebase.",
         "advisory", _GITOPS_CONTEXT, "db", channel="context", gitops_field="merge_method",
         risk="standard"),
)

RULES: tuple[Rule, ...] = _GITOPS_RULES + (
    Rule("gate.approval_earned_by_grill", "spec", "Approval is earned by the grill",
         "A PRD becomes approved by finishing its grill, never by setting the field.",
         "enforced", _src("app/services/prds.py", "ApprovalNotEarned"), "code", risk="standard"),
    Rule("gate.approved_body_is_baseline", "spec", "An approved body is its baseline",
         "An approved PRD's body is not edited in place; a change goes through "
         "request_rebaseline and is frozen when its grill completes.",
         "enforced", _src("app/services/prds.py", "PrdApproved"), "code", risk="standard"),
    Rule("gate.decompose_requires_approval", "plan", "Decompose needs approval",
         "Tasks are filed from a PRD only once it has earned approval.",
         "enforced", _src("app/services/prds.py", "DecomposeRequiresApproval"), "code",
         risk="standard"),
    Rule("gate.shard_weight_refresh", "build",
         "The CI gate key files only the shard-weight refresh",
         "Filing the shard-weight refresh item needs the gate scope, and the swamp CI "
         "gate key may find or file only that item. A planner key stays out of GitHub "
         "(GRPH-2771).",
         "enforced", _src("app/mcp_server.py", "Refused"), "code", risk="standard"),
    Rule("outside_review.request_refused", "review",
         "An outside review request names a real pull request",
         "request_review refuses an address that is not a GitHub pull request, a request with "
         "no acceptance points (showing the shape to send), a repository the box cannot read, "
         "a repository that is not the project's own and a pull request from a fork, naming "
         "which (GRPH-3048, GRPH-3049).",
         "enforced", _src("app/services/outside_review.py", "request_review"), "code",
         risk="standard"),
    Rule("review.no_ci_run_recorded", "review",
         "No CI: the sign-off records a run of the named test command",
         "On a project a person marked as having no CI, a sign-off is refused without the "
         "reviewer's run of the project's test command at the attested commit (a test receipt "
         "naming the command, 0 failed). The run is stored as the reviewer's own "
         "attestation, never as suite_green; with the setting off, suite_green is required "
         "as before (GRPH-3052).",
         "enforced", _src("app/services/fleet.py", "_no_ci_gate"), "code", risk="high"),
    Rule("review.not_checked_settled", "review",
         "A point marked not checked waits for a person",
         "A reviewer marks a point it could not check (an Apple test on a Linux reviewer) as "
         "not checked; the sign-off is refused until a signed-in person settles each such "
         "point (GRPH-3052).",
         "enforced", _src("app/services/fleet.py", "_no_ci_gate"), "code", risk="high"),
    Rule("spec.remote_is_read_only", "plan", "Another deployment's spec is read-only",
         "A spec whose home is another deployment is shown here but cannot be decomposed; "
         "the refusal names its home box.",
         "enforced", _src("app/services/spec_pull.py", "RemoteSpecRefused"), "code",
         risk="standard"),
    Rule("gitops.observe_answer_required", "build", "Observe before the plan",
         "A gitops plan's Observe step needs a named answer before it, or the plan, can move on.",
         "enforced", _src("app/services/gitops.py", "refuse_observe_progress"), "code",
         risk="standard"),
    Rule("gitops.checklist_needs_evidence", "build", "Checklist children need evidence",
         "A gitops checklist child cannot reach review or done without evidence.",
         "enforced", _src("app/services/gitops.py", "refuse_already_progress"), "code",
         risk="standard"),
    Rule("gitops.owned_by_org", "build", "Gitops owned by the org",
         "On a linked instance the git process is set by the org admin; project edits are refused.",
         "enforced", _src("app/services/gitops.py", "Refused"), "code", scope="org",
         risk="standard"),
    Rule("sync.link_needs_box_admin", "build", "Linking the box needs a box admin",
         "Linking, re-pointing or unlinking this deployment's cloud org is done by the box's "
         "operator or an owner/admin of one of their projects, not by any member.",
         "enforced", _src("app/routers/sync.py", "refuse_unless_box_admin"), "code", scope="org",
         risk="standard"),
    Rule("sync.destination_owned_by_org", "build", "The org owns a linked box's destination",
         "On a linked deployment the publish URL and branch are set by the org admin; a local "
         "path and branch saved on the box are refused and the stored pair is left as it is.",
         "enforced", _src("app/routers/sync.py", "put_box_destination"), "code", scope="org",
         risk="standard"),
    Rule("sync.publishing_needs_box_admin", "build", "Publishing needs a box admin",
         "Turning this deployment's git publishing on or off, and setting its credential, is "
         "done by an admin of the box. An org admin and a non-admin on the box see the switch "
         "and cannot change it; the org never turns publishing on for a machine.",
         "enforced", _src("app/routers/platform.py", "_refuse_unless_box_admin"), "code",
         scope="org", risk="standard"),
    Rule("release.hosted_channel", "build", "A hosted box's channel is the operator's",
         "The release channel is instance-wide, and fleet and the CLI install from it. On a "
         "hosted box the operator sets it; a signed-in tenant, platform admin included, is "
         "refused and the stored channel does not change.",
         "enforced", _src("app/routers/platform.py", "_refuse_channel_change"), "code",
         scope="org", risk="standard"),
    Rule("release.channel_needs_box_admin", "build", "The release channel needs a box admin",
         "On a self-hosted box the release channel is the box's choice. A signed-in member who "
         "is not a box admin is refused; the operator, or an owner or admin of one of their "
         "projects, sets it.",
         "enforced", _src("app/routers/platform.py", "_refuse_channel_change"), "code",
         scope="org", risk="standard"),
    Rule("release.install_needs_box_admin", "build", "Installing an update needs a box admin",
         "On a self-hosted box, starting an install or changing auto-update is the box's call. A "
         "signed-in member who is not a box admin is refused before anything runs.",
         "enforced", _src("app/routers/platform.py", "_refuse_install_unless_box_admin"), "code",
         scope="org", risk="standard"),
    Rule("settings.needs_box_admin", "build", "Box-wide settings need the box admin",
         "On a self-hosted box, the HTTPS, sign-in address, log export, GitHub App, installation "
         "and client-metadata settings belong to the box admin. A signed-in person who is not "
         "the box admin is refused.",
         "enforced", _src("app/routers/settings.py", "_operator"), "code",
         scope="org", risk="standard"),
    Rule("release_story.needs_owner_or_admin", "build", "A release story draft is the owner's or an admin's",
         "Starting, stopping, reading and editing the draft of a release story needs the "
         "project's owner or an admin, or the release script's key for that project. A member "
         "who is neither is refused.",
         "enforced", _src("app/routers/releases.py", "_draft_check"), "code",
         scope="org", risk="standard"),
    Rule("release_story.replace_needs_yes", "build", "Replacing an edited card needs an explicit yes",
         "Drafting one card again replaces it. A card a person edited is replaced only when the "
         "request says so (`replace_edited`); without it the request is refused.",
         "enforced", _src("app/routers/releases.py", "draft_start"), "code",
         scope="org", risk="standard"),
    Rule("github_app.hosted_operator", "build", "A hosted box's GitHub App is the operator's",
         "The App belongs to the box's org and its private key is a box secret. On a hosted "
         "box the operator connects it; the callback that receives the App's id and key is "
         "refused for a signed-in tenant, platform admin included.",
         "enforced", _src("app/routers/settings.py", "github_app_callback"), "code",
         scope="org", risk="standard"),
    Rule("github_app.reach_needs_app", "build", "Reach is asked only for a connected App",
         "Checking whether the App's installation reaches each project's repository needs an "
         "App to ask with. With none connected the check is refused and says to create one "
         "first; a repository GitHub could not be asked about is `unknown`, not this refusal.",
         "enforced", _src("app/routers/settings.py", "check_github_app_reach"), "code",
         scope="org", risk="standard"),
    Rule("installation.unsupported_read_only", "build",
         "A connector this version does not know is read-only",
         "A cached catalog row whose connector this box does not know is shown read-only and "
         "labelled as unsupported. A local save over it is refused, naming the connector, "
         "even one that names a connector the box does know: the box never turns the "
         "console's row into one it can mint for.",
         "enforced", _src("app/routers/settings.py", "save_installation"), "code",
         scope="org", risk="standard"),
    Rule("installation.origin_installation_required", "build",
         "Only the Origin App's key acts as the installation",
         "The Origin connector is an Origin App installed in the customer's namespace; the "
         "holder stores the app's Ed25519 private key and mints `oit_` tokens with it. A user "
         "API key or a team admin key acts as a person or a team, not as the installation, so "
         "it is refused at install and nothing is stored.",
         "enforced", _src("app/routers/settings.py", "_install_origin_app"), "code",
         scope="org", risk="standard"),
    Rule("installation.origin_test_mint", "build",
         "An Origin install mints one test token before anything is saved",
         "Origin verifies the app JWT against the public key it kept, so the holder proves "
         "the uploaded key by minting one test token with it before it saves the "
         "installation. A test mint that fails saves no installation and no key, and the "
         "refusal names Origin's error. A box-held Origin installation is not saved without "
         "its App key either: that would be an installation no test mint ever proved.",
         "enforced", _src("app/routers/settings.py", "_install_origin_app"), "code",
         scope="org", risk="standard"),
    Rule("installation.gitlab_rotation_needs_fingerprint", "build",
         "Rotating the GitLab token names the current one",
         "The box holds the GitLab service account's token encrypted and shows only its "
         "fingerprint and expiry. Rotation is refused unless the caller names the stored "
         "token's fingerprint, so a stale page or a second person cannot replace a token they "
         "have not seen; nothing changes on a refusal.",
         "enforced", _src("app/routers/settings.py", "rotate_gitlab_token"), "code",
         scope="org", risk="standard"),
    Rule("installation.gitlab_service_account_only", "build",
         "The GitLab connector takes only a service account's token",
         "The GitLab connector is a service account on the top-level group. GitLab's answer "
         "to `GET /user` says which kind of token was pasted: a group access token, a project "
         "access token or a person's PAT is refused at consent and at a pasted rotation, the "
         "refusal names the kind offered, and nothing is written.",
         "enforced", _src("app/routers/settings.py", "store_gitlab_token"), "code",
         scope="org", risk="standard"),
    Rule("installation.gitlab_consent_complete", "build",
         "The GitLab consent names the group, the projects and the token",
         "The box-held GitLab consent form refuses a submit with the top-level group, the "
         "projects or the service-account token missing, names the missing field, and does "
         "not ask GitLab. There is no token-format check: GitLab's answer is the validation.",
         "enforced", _src("app/routers/settings.py", "gitlab_consent"), "code",
         scope="org", risk="standard"),
    Rule("installation.gitlab_consent_membership", "build",
         "The GitLab consent saves nothing for a project the account is not a member of",
         "Before the box-held GitLab consent saves, GitLab is asked whether the service account "
         "is a member of each named project. A project GitLab says it is not a member of is "
         "refused, naming that project, and nothing is saved.",
         "enforced", _src("app/routers/settings.py", "gitlab_consent"), "code",
         scope="org", risk="standard"),
    Rule("sync.publish_to_org_needs_admin", "build", "Publish to org needs a project admin",
         "Turning a project's publish-to-org switches (specs, item digests) off or on is done by "
         "its owner or an admin, not by any member.",
         "enforced", _src("app/routers/projects.py", "set_publish_to_org"), "code",
         risk="standard"),
    Rule("audit_export.needs_admin", "build", "The auditor export needs a project admin",
         "Downloading a project's auditor export (who built, reviewed and checked each merged "
         "change) is done by its owner or an admin, not by any member.",
         "enforced", _src("app/routers/projects.py", "get_audit_export"), "code",
         risk="standard"),
    Rule("prd.watcher_opt_in_owner_or_admin", "build",
         "A PRD's watcher opt-in is set by its owner or a project admin",
         "Opting a PRD in to (or out of) standing watchers is done by a signed-in person who "
         "owns the PRD or administers its project; any other member is refused, and an agent "
         "API key cannot reach the endpoint.",
         "enforced", _src("app/routers/prds.py", "set_watcher_opt_in"), "code", risk="standard"),
    Rule("project.watcher_opt_in_on_approval_needs_admin", "build",
         "Opting new approvals in to the standing watcher needs a project admin",
         "Turning on or off the project setting that opts PRDs in to the standing watcher when "
         "they are approved is done by a signed-in project owner or admin; any other member is "
         "refused, and an agent API key cannot reach the endpoint.",
         "enforced", _src("app/routers/projects.py", "set_watcher_opt_in_on_approval"), "code",
         risk="standard"),
    Rule("project.review_key_rule_needs_admin", "build",
         "Changing the review-key level needs a project admin",
         "Switching a project's review-key level between advise and enforce is done by a "
         "signed-in project owner or admin; any other member is refused, and an agent API key "
         "cannot reach the endpoint.",
         "enforced", _src("app/routers/projects.py", "set_review_key"), "code",
         risk="standard"),
    Rule("project.archive_person_only", "build", "Archiving a project is a person's act",
         "Archiving, unarchiving or deleting a project is done by a signed-in person; an agent "
         "API key is refused with a 403 that names this rule.",
         "enforced", _src("app/routers/projects.py", "get_person"), "code", risk="standard"),
    Rule("project.archive_needs_admin", "build", "Archiving a project needs a project admin",
         "Archiving or unarchiving a project is done by its owner or an admin, not by any member.",
         "enforced", _src("app/routers/projects.py", "_require_archive_admin"), "code",
         risk="standard"),
    Rule("project.delete_needs_admin", "build", "Deleting a project needs an admin",
         "Permanently deleting a project wipes it and frees its id and tag for reuse, so it is "
         "an admin's act: the caller holds owner or admin on the project and is an admin of "
         "the deployment (an org admin when hosted, the box admin on self-host). An owner who "
         "is not one archives instead. An agent API key is refused before that, under "
         "project.archive_person_only.",
         "enforced", _src("app/routers/projects.py", "_require_delete_admin"), "code",
         risk="standard"),
    Rule("project.archived_refuses_writes", "build", "An archived project refuses work writes",
         "Claiming, delegating, creating or updating an item in an archived project is refused, "
         "and its custom and adopted rules stop holding and recording. Its history stays "
         "readable.",
         "enforced", _src("app/services/projects.py", "refuse_if_archived"), "code",
         risk="standard"),
    Rule("stack.snapshot_needs_write", "build", "Saving a Stack snapshot needs project write",
         "Saving the current Stack map as the next version is done by a signed-in person who "
         "can write the project, or by a project-write API key. A read-only caller is refused.",
         "enforced", _src("app/routers/platform.py", "_require_stack_snapshot_write"), "code",
         risk="standard"),
    Rule("project_links.write_membership", "plan",
         "A project link needs write membership on the target",
         "Creating or removing a link is refused, naming the project, when the person who "
         "minted the calling key cannot write the target. A missing project stays not-found "
         "(GRPH-2576).",
         "enforced", _src("app/security/authz.py", "require_write_membership"), "code",
         risk="standard"),
    Rule("project_links.actions_owner_only", "plan",
         "Only a signed-in owner changes what agents can do over a link",
         "An owner of the project the agents act in turns any action on or off; an owner of "
         "the agents' own project turns actions off only. Keys, agents and everyone else are "
         "refused; an action an adopted link rule holds off cannot be turned on (GRPH-3666).",
         "enforced", _src("app/routers/projects.py", "put_link_actions"), "code",
         risk="standard"),
    Rule("project_links.clause_answer_owner_only", "plan",
         "Only a signed-in owner of one of the two projects answers a contract clause",
         "The question on a clause the agents stopped on is answered by a signed-in owner of "
         "either linked project. Keys, agents and everyone else are refused, and turning an "
         "action on inside the answer follows the same rule as the actions list (GRPH-3672).",
         "enforced", _src("app/routers/projects.py", "answer_link_clause"), "code",
         risk="standard"),
    Rule("project_links.actions_link_gone", "plan",
         "A gone link's action list cannot be changed",
         "Saving actions on a removed project link is refused with 409, naming that the "
         "link is gone (GRPH-3666).",
         "enforced", _src("app/routers/projects.py", "put_link_actions"), "code",
         risk="standard"),
    Rule("project_links.reach", "plan",
         "A project link lets the linking side read and file, not build",
         "Through a live link, an agent holding the linking project may read the linked "
         "project's items, PRDs and specs, file an item there, and add a dependency from "
         "one of its own items. Until the linked project claims an item this project filed, "
         "the linking project may edit its description, acceptance and touchpoints, withdraw "
         "it, or add a note. Once that project claims it, or the item leaves backlog and next, "
         "only a note. It never sets status, and an item it did not file stays refused. A "
         "claim, review, sign-off or edit of a PRD it neither filed nor is joined to is "
         "refused, naming the link and the tool. A "
         "removed link refuses a read or a filing with the gone sentence; an update after "
         "removal stays the scope sentence. An adopted link rule on the linking project "
         "narrows that reach and never widens it; an act outside the adopted allow list "
         "is refused naming that rule. A fix can be filed in either direction: the linked "
         "project may file a fix on the linking project, read it back and add a note, edit "
         "or withdraw it until that project claims it, and reach nothing else of it. A draft "
         "PRD can be filed in either direction with create_prd: the filing project may read "
         "it back, and withdraw it until the receiving project takes it up. In either "
         "direction, the filing project, or a project whose own PRD is joined to it by an "
         "accepted PRD link, may edit a PRD's title and body until it is approved; once it "
         "is taken up, a body edit names one section and carries the current base_hash. An "
         "approved, closed or rebaselined PRD is a fix or a new PRD. Across the link nobody "
         "sets status, grills, approves, decomposes, closes or requests a rebaseline "
         "(GRPH-2577, GRPH-2578, GRPH-2580, GRPH-2806, GRPH-2914, GRPH-3115).",
         "enforced", _src("app/security/authz.py", "through_link"), "code",
         risk="standard"),
    Rule("setup.posture_needs_instance_admin", "build", "The instance posture needs an instance admin",
         "Whether this box's secrets and signup are safe to expose is read only by its operator "
         "(hosted) or an owner of one of its projects (self-host); anyone else learns nothing.",
         "enforced", _src("app/routers/setup.py", "instance_posture"), "code", scope="org",
         risk="standard"),
    Rule("keys.rotate_only_where_it_replaces", "build", "A key is rotated only where rotating replaces it",
         "Rotate refuses a revoked key, a link key (relink instead), a fleet-wave key (End wave) "
         "and a key a gban command minted and stored (rerun that command).",
         "enforced", _src("app/routers/apikeys.py", "rotate_key"), "code", risk="standard"),
    Rule("keys.renew_only_an_idled_out_key", "build", "Only an idled-out agent key is renewed",
         "Renewal mints a successor from the caller's session for a session-owned key that "
         "idled out. A live key is never rotated; a key revoked by sign-out, owner ending or "
         "a person, a person's or the org's key, and a key already renewed are refused "
         "(GRPH-P137, GRPH-2721).",
         "enforced", _src("app/routers/apikeys.py", "renew_key"), "code", risk="standard"),
    Rule("keys.fleet_mint_within_asking_key", "build",
         "A key mints a fleet key only within what it holds",
         "An API key that asks for a fleet key gets no role and no scope it does not hold "
         "itself, and a fleet wave key cannot mint at all. The minted key keeps the asking "
         "key's owner, its PRD limit and its expiry (GRPH-2779).",
         "enforced", _src("app/services/fleet.py", "FleetMintRefused"), "code",
         risk="standard"),
    Rule("keys.prd_limited", "build", "A key limited to one PRD claims only that PRD's work",
         "A key minted with prd_id is pinned to the PRD's project, its agents claim and review "
         "only that PRD's items, it writes (update_item, bounce, sign_off, release_item, "
         "link_items, heartbeat) only that PRD's items and never moves an item to another "
         "PRD, and it may not act as an agent registered on another key.",
         "enforced", _src("app/security/authz.py", "require_prd_key_caller"), "code",
         risk="standard"),
    Rule("keys.review_seat_limited", "build",
         "A review-seat key reviews only its own item, on its own seat",
         "A key minted with review_seat and item (by the credential that minted that "
         "review-only seat) registers only on that seat, then reads that item and its "
         "PRD, the project's rules, code graph and notes, claims only that item's review, "
         "heartbeats, reports usage, and signs off or bounces only that item. Every other "
         "tool and every route but /api/mcp and the start-up routes of gbfleet up is "
         "refused by name, and the key dies with its seat (GRPH-3087, GRPH-3503).",
         "enforced", _src("app/security/authz.py", "_review_refused"), "code",
         risk="standard"),
    Rule("keys.build_only", "build",
         "A builder key cannot claim a review or sign off",
         "A key minted with build_only (GRPH-3503) builds as an ordinary worker key and is "
         "refused claim_review, sign_off and bounce, whatever the project's review-key rule "
         "is. A drain mints one per builder so the builder and the reviewer hold different "
         "keys. Combining it with a review seat or an arbiter seat is refused.",
         "enforced", _src("app/services/fleet.py", "refuse_build_only_review"), "code",
         risk="standard"),
    Rule("keys.signin_core_tools", "build",
         "A signed-in client gets the core tools and no fleet role",
         "The credential an MCP sign-in mints holds no planner or worker role. It cannot join "
         "a fleet, claim work, sign off work or send work back: register_agent, claim_next, "
         "next_cluster, claim_cluster, claim_review, sign_off, bounce, release_item, delegate "
         "and every role-gated tool are left out of its tool list and refused by name, and "
         "update_item may not write done or the branch for it (GRPH-3073).",
         "enforced", _src("app/services/fleet.py", "_signin_refused"), "code",
         risk="standard"),
    Rule("keys.signin_approval", "build",
         "Only a signed-in person approves an MCP client",
         "Approving an MCP sign-in needs a person signed in to the web app: an API key, as "
         "X-API-Key or Bearer, is refused by name (GRPH-3070).",
         "enforced", _src("app/routers/oauth.py", "_signed_in_person"), "code",
         risk="standard"),
    Rule("keys.signin_write_needs_write", "build",
         "A person gives an MCP client write access only where they can write",
         "Approving an MCP client read and write is refused on a project the approving person "
         "cannot write to; read-only is still open to them (GRPH-3070).",
         "enforced", _src("app/routers/oauth.py", "approve"), "code", risk="standard"),
    Rule("keys.signin_end_connection", "build",
         "Only its approver or a project admin ends an MCP sign-in connection",
         "Ending an MCP client's connection is refused to anybody but the person who approved "
         "it and an owner or admin of its project; ending it kills its access token, refresh "
         "token and any unused code at once (GRPH-3076).",
         "enforced", _src("app/routers/oauth.py", "end_connection"), "code", risk="standard"),
    Rule("keys.arbiter_limited", "build",
         "An arbiter key recommends only on its own question",
         "A key minted with arbiter_seat and question (by the credential that minted that "
         "review-only seat) registers only on that seat, reads items, PRDs, published memory "
         "and related work in the question's project only, heartbeats, reports usage, and "
         "calls recommend_ruling on its own question only. Every other tool — including one "
         "added later — and every route but /api/mcp is refused by name, and the key "
         "authenticates no one once its question is answered or its seat revoked (GRPH-3109).",
         "enforced", _src("app/security/authz.py", "_arbiter_refused"), "code",
         risk="standard"),
    Rule("keys.spec_review_limited", "build",
         "A spec-review key reviews only its own spec",
         "A key minted with spec_review_seat and spec_slug registers only on that seat, reads "
         "the spec, the code, the items and the rules, heartbeats, reports usage, and calls "
         "record_spec_review on its own spec only. Every tool that builds, edits a spec, files "
         "an item, signs off or approves, and any tool added later, is refused by name "
         "(GRPH-3467).",
         "enforced", _src("app/security/authz.py", "_spec_review_refused"), "code",
         risk="standard"),
    Rule("keys.negotiation_limited", "build",
         "A negotiation key takes only its own side's turn",
         "A key minted for one contract negotiation and one side reads like a normal read key "
         "of its own project (and in the other project only what the link's action list "
         "allows), reads its negotiation with get_negotiation and takes that side's turn with "
         "take_turn. Every other write, and any tool added later, is refused by name; it never "
         "carries `gate` or a fleet role, reaches only /api/mcp, and ends when its turn is "
         "stored, the negotiation stops, or after 20 minutes. Text from the other project is "
         "returned as material (GRPH-3670).",
         "enforced", _src("app/security/authz.py", "_negotiation_refused"), "code",
         risk="standard"),
    Rule("spec_review.tier", "build", "A spec review never runs on the cheap tier",
         "record_spec_review refuses an agent that declared no tier or a tier other than "
         "frontier or the hardest-task tier (GRPH-3467).",
         "enforced", _src("app/services/spec_reviews.py", "_reviewer_standing"), "code",
         risk="standard"),
    Rule("spec_review.not_the_author", "build", "The author of a spec does not review it",
         "record_spec_review refuses the agent that wrote the spec; a reviewer sharing a key, "
         "or a vendor and model, with the author is stored as not independent (GRPH-3467).",
         "enforced", _src("app/services/spec_reviews.py", "_reviewer_standing"), "code",
         risk="standard"),
    Rule("spec_review.not_the_builder", "build", "The builder of cited code does not review it",
         "record_spec_review refuses the agent that built an item the spec cites; a reviewer "
         "sharing a key, or a vendor and model, with that builder is stored as not independent "
         "(GRPH-3467).",
         "enforced", _src("app/services/spec_reviews.py", "_reviewer_standing"), "code",
         risk="standard"),
    Rule("spec_review.approval_held", "build", "At enforce, a critical or high finding holds a spec's approval",
         "Accepting a system spec is refused while the project's security review level is "
         "enforce and the spec has an open critical or high finding or a required review not "
         "made on its newest version. Medium and low findings hold nothing; at advise nothing "
         "is refused; an accepted risk releases it (GRPH-3476).",
         "enforced", _src("app/services/spec_reviews.py", "require_approval_clear"), "code",
         risk="standard"),
    Rule("spec_review.signoff_held", "build", "At enforce, a verdict of differs holds sign-off",
         "sign_off is refused while the project's security review level is enforce and a "
         "stored change verdict of differs at the reviewed commit has no accepted risk "
         "(GRPH-3476).",
         "enforced", _src("app/services/spec_reviews.py", "require_signoff_clear"), "code",
         risk="standard"),
    Rule("spec_review.person_only", "build",
         "Only a person sets the level, rates a finding or accepts a risk",
         "Setting the security review level, accepting the risk of a rule that differs, and "
         "marking a finding are refused to an agent, and the first two to anyone but the "
         "project's owner or an admin (GRPH-3476).",
         "enforced", _src("app/routers/specs.py", "put_review_level"), "code",
         risk="standard"),
    Rule("spec_review.final_check_needs_write", "build",
         "Recording a final check needs project write",
         "POST /api/prds/{id}/final-check is refused to a key that can read the PRD's project "
         "but not write it (GRPH-3475). A key that cannot read the project is told the PRD "
         "does not exist.",
         "enforced", _src("app/routers/prds.py", "prd_record_final_check"), "code",
         risk="standard"),
    Rule("spec_review.seat_only", "build", "Only a spec-review seat records a spec review",
         "record_spec_review is refused to a key with no spec_review_seat_id, and to a call "
         "that names an agent not registered on the calling key (GRPH-3467).",
         "enforced", _src("app/mcp_server.py", "tool_record_spec_review"), "code",
         risk="standard"),
    Rule("arbiter.outside_work_goes_to_person", "build",
         "A question about work built outside the fleet is never given to the arbiter",
         "An arbiter key cannot be minted for a decision wait about an item filed by "
         "request_review (or that is one): that question goes to a person (GRPH-3109).",
         "enforced", _src("app/services/fleet.py", "_arbiter_binding"), "code",
         risk="standard"),
    Rule("arbiter.one_start_per_question", "build",
         "One arbiter runs on a question version at a time",
         "Minting an arbiter key records its start, and a question version with a start that "
         "has no ending refuses another with a 409, never a 403, so a watcher retires the seat "
         "and looks again; no try is used. A start with no ending after 20 minutes is given up "
         "and counts as one try (GRPH-3425).",
         "enforced", _src("app/services/arbiter_starts.py", "begin"), "code",
         risk="standard"),
    Rule("arbiter.turned_off", "build",
         "No arbiter starts once it is turned off",
         "A start asked for after the arbiter was turned off, for the project or the server it "
         "follows, is refused with a 409 and no key is minted; no try is used (GRPH-3425).",
         "enforced", _src("app/services/arbiter_starts.py", "begin"), "code",
         risk="standard"),
    Rule("arbiter.at_start_limit", "build",
         "At most the server's limit of arbiters run at once",
         "POST /api/arbiter/starts counts every start with no ending, from any machine, under "
         "a lock and refuses with a 409 at the server's max_running; no seat, key or start is "
         "left behind and no try is used. A start made through POST /api/fleet/keys counts but "
         "is never refused by it (GRPH-3427).",
         "enforced", _src("app/services/arbiter_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("negotiation.not_this_turn", "build",
         "An agent starts only on the turn that is open",
         "POST /api/arbiter/turns/starts names the negotiation, side and round from the turns list; a turn that was stored, passed on or whose link was removed is refused. A 409 that leaves no seat, key or start behind and uses no try (GRPH-3675).",
         "enforced", _src("app/services/negotiation_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("negotiation.one_start_per_turn", "build",
         "One agent runs on a negotiation turn at a time",
         "A turn with a start that has no ending refuses another start; a start with no ending after 20 minutes is given up as one failure. A 409 that leaves no seat, key or start behind and uses no try (GRPH-3675).",
         "enforced", _src("app/services/negotiation_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("negotiation.needs_person", "build",
         "No third agent after two failures on a turn",
         "After two failures on one turn a person is asked once (Try again) and no agent is started until they answer. A 409 that leaves no seat, key or start behind and uses no try (GRPH-3675).",
         "enforced", _src("app/services/negotiation_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("negotiation.behind_arbiter", "build",
         "A negotiation agent waits for the arbiter's questions",
         "A start is refused while any arbiter question is waiting and could start. A 409 that leaves no seat, key or start behind and uses no try (GRPH-3675).",
         "enforced", _src("app/services/negotiation_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("arbiter.model_not_chosen", "build",
         "No arbiter starts until the server has a model chosen",
         "POST /api/arbiter/starts is a 409 while no arbiter model is chosen; nothing is "
         "minted, no try is used and the reason is stored as the last failure (GRPH-3428).",
         "enforced", _src("app/services/arbiter_starts.py", "_check_model"), "code",
         risk="standard"),
    Rule("arbiter.model_below_frontier", "build",
         "The arbiter runs only on a frontier or S model",
         "POST /api/arbiter/starts is a 409 when the stored model, or the one the start "
         "names, is not at frontier or S in the packaged tier map; no other model is used, "
         "nothing is minted, no try is used and the reason is stored as the last failure "
         "(GRPH-3428).",
         "enforced", _src("app/services/arbiter_starts.py", "_check_model"), "code",
         risk="standard"),
    Rule("arbiter.paused", "build",
         "A machine whose arbiter model is out of quota or signed out gets no starts",
         "An arbiter start that ends out_of_quota or signed_out adds no try and pauses its "
         "machine until the reset time, or 30 minutes; POST /api/arbiter/starts then refuses "
         "that machine with a 409 and uses no try. After the time one start is allowed "
         "(GRPH-3429). A start whose question already carries a recommendation is recorded "
         "as recommended instead, even if that ending is reported (GRPH-3432).",
         "enforced", _src("app/services/arbiter_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("arbiter.not_wanted", "build",
         "A start needs a question the server still wants an arbiter for",
         "POST /api/arbiter/starts is a 409 when the question's version changed, it already has "
         "a recommendation, a start is running or its tries are used; nothing is minted "
         "(GRPH-3427).",
         "enforced", _src("app/services/arbiter_starts.py", "start_one"), "code",
         risk="standard"),
    Rule("project.arbiter_person_only", "build",
         "The arbiter is turned on by a signed-in project owner or admin",
         "A project's arbiter switch is off until a signed-in owner or admin turns it on "
         "(PUT /api/projects/{id}/arbiter). An API key is refused by name and so is any other "
         "member; while it is off a ruling-wanted watcher starts no child (GRPH-3110).",
         "enforced", _src("app/routers/projects.py", "_arbiter_person"), "code",
         risk="standard"),
    Rule("project.contribution_owner_or_admin", "build",
         "A contribution setting is changed by a signed-in owner or admin",
         "A repository's contribution method, target and paths never sent are changed only "
         "by a signed-in project owner or admin through PUT "
         "/api/projects/{id}/contributions. An agent API key can read them and is refused "
         "writing with a 403 naming this rule; any other member is refused too (GRPH-3555).",
         "enforced", _src("app/routers/projects.py", "_contribution_person"), "code",
         risk="standard"),
    Rule("project.contribution_send_person_only", "build",
         "A person presses Send on a contribution preview",
         "Only a signed-in project writer can approve a prepared contribution preview "
         "through POST /api/projects/{id}/contributions/requests/{contribution_id}/send. "
         "An agent API key is refused with a 403 naming this rule, and the watcher opens "
         "only the exact approved preview (GRPH-3567).",
         "enforced", _src("app/routers/projects.py", "_contribution_sender"), "code",
         risk="standard"),
    Rule("project.contribution_send_preview_current", "build",
         "Send approves the exact preview the person saw",
         "A signed-in person's Send on a contribution preview names the prepared commit "
         "the page displayed; when it differs from the preview the server holds the "
         "press is refused with a 409 saying the preview changed, and the page reloads "
         "the preview (GRPH-3567).",
         "enforced", _src("app/routers/projects.py", "send_contribution_request"), "code",
         risk="standard"),
    Rule("keys.arbiter_watcher_limited", "build",
         "The arbiter watcher's key reaches only its four calls",
         "The whole-server watcher's key (gb_wk_, no project, no expiry) reaches "
         "/api/arbiter/wanted, /starts, /tries and /watcher and nothing else: every other "
         "route, /api/mcp included, and a path with no route is refused by name, and a route "
         "added later is refused until it is named (GRPH-3426).",
         "enforced", _src("app/security/authz.py", "refuse_arbiter_watcher"), "code",
         risk="standard"),
    Rule("settings.arbiter_key_person_only", "build",
         "The arbiter watcher's key is made, listed and revoked by a signed-in person",
         "POST, GET and DELETE /api/settings/arbiter/keys refuse an API key by name; nothing "
         "changes (GRPH-3426).",
         "enforced", _src("app/routers/settings.py", "_watcher_key_admin"), "code",
         risk="standard"),
    Rule("settings.arbiter_key_needs_box_admin", "build",
         "The arbiter watcher's key is managed by a server admin",
         "The same routes refuse a signed-in person who is not a server admin; nothing "
         "changes (GRPH-3426).",
         "enforced", _src("app/routers/settings.py", "_watcher_key_admin"), "code",
         risk="standard"),
    Rule("settings.arbiter_person_only", "build",
         "The server's arbiter setting is changed by a signed-in person",
         "PUT /api/settings/arbiter refuses an API key by name; nothing changes (GRPH-3424).",
         "enforced", _src("app/routers/settings.py", "put_arbiter_setting"), "code",
         risk="standard"),
    Rule("settings.arbiter_needs_box_admin", "build",
         "The server's arbiter setting is changed by a server admin",
         "PUT /api/settings/arbiter refuses a signed-in person who is not a server admin (the "
         "check behind full sync); nothing changes and each admin change writes an audit event "
         "(GRPH-3424).",
         "enforced", _src("app/routers/settings.py", "put_arbiter_setting"), "code",
         risk="standard"),
    Rule("fleet.in_progress_has_a_holder", "build", "An item an agent starts has a lease holder",
         "An agent's update_item(status=in_progress) on an item nobody holds claims it for that "
         "agent, through the same gates as claim_item, or is refused. It never leaves an "
         "in_progress item with no holder (GRPH-2497).",
         "enforced", _src("app/services/items.py", "claim_for_in_progress"), "code",
         risk="standard"),
    Rule("fleet.touchpoints_respect_held_areas", "build",
         "A touchpoint add does not take an area another agent holds",
         "Adding touchpoints to your own claimed item is refused, naming the holder, when a new "
         "path collides with another agent's live area reservation. The claim stands "
         "(GRPH-2497).",
         "enforced", _src("app/services/items.py", "refuse_held_touchpoints"), "code",
         risk="standard"),
    Rule("prd_links.one_org", "plan", "A PRD link joins two PRDs of one organization",
         "A link request to a PRD in another organization, one the caller cannot read, or one "
         "that does not exist gets one indistinguishable refusal (GRPH-P104 S1).",
         "enforced", _src("app/services/links.py", "_refuse_prd"), "code", scope="org",
         risk="standard"),
    Rule("prd_links.write_access", "plan", "A PRD link is requested and decided with write access",
         "A link is requested from a PRD the caller can write, decided by someone who can write "
         "the receiving project, and unlinked by someone who can write either side.",
         "enforced", _src("app/services/links.py", "Refused"), "code", risk="standard"),
    Rule("prd_links.person_decides", "plan", "A person decides a PRD link by default",
         "Accepting or declining an incoming PRD link is a person's act unless the organization "
         "lets a receiving agent; unlinking is always a person's (needs_person). While the two "
         "projects have an open project link (either direction), a PRD link between them is "
         "accepted on request, naming that project link, and a receiving agent may accept one "
         "still pending; a removed project link does not count, and a pair that was ever declined "
         "or unlinked waits for a person again (GRPH-2805). The first decision "
         "wins; a later one is refused already_decided.",
         "enforced", _src("app/services/links.py", "_needs_person"), "code", scope="org",
         risk="standard"),
    Rule("reach.deploy_not_delegable", "plan", "Deploy-reach work is not delegated",
         "An item declared reach=deploy acts on a running system and is never delegated.",
         "enforced", _src("app/services/delegation.py", "Refused"), "code", risk="high"),
    Rule("reach.acknowledge_signals", "plan", "Reach signals need an acknowledgement",
         "Work whose text suggests a running system needs acknowledge_reach=true to delegate.",
         "enforced", _src("app/services/delegation.py", "Refused"), "code", risk="high"),
    Rule("reach.item_ack_planner_only", "plan", "Only a planner records an item reach acknowledgement",
         "ack_reach is a planner's judgement that the item's prose reads like deployment work "
         "but the work stays in the worktree, kept on the item for later delegations; a "
         "worker cannot acknowledge its own item (GRPH-2727).",
         "enforced", _src("app/mcp_server.py", "Refused"), "code", risk="high"),
    Rule("close.resolution_points_at_the_work", "review", "A duplicate points at finished work",
         "An item closed as a duplicate or superseded skips the attestation only because it "
         "names the work that replaced it: a duplicate's target must be done, in the same "
         "project, and the agent holding the item cannot close it this way.",
         "enforced", _src("app/services/items.py", "ResolutionRefused"), "code", risk="standard"),
    Rule("review.not_own_work", "review", "Not your own work",
         "The agent that built an item cannot sign it off.",
         "enforced", _src("app/services/fleet.py", "SelfReview"), "code", risk="high"),
    Rule("decision.filer_cannot_answer", "build", "The asker does not answer its own question",
         "The agent that filed a decision wait cannot answer it; another agent or a person does.",
         "enforced", _src("app/services/waits.py", "OwnWaitRefused"), "code", risk="standard"),
    Rule("decision.one_open_per_subject", "build", "One open question per subject",
         "While a question on a subject is open in a project, filing another on that subject "
         "there is refused, naming the open one so the asker depends on it. The same subject "
         "in another project is a separate question.",
         "enforced", _src("app/services/items.py", "SubjectOpen"), "code", risk="standard"),
    Rule("decision.question_names_issue", "build", "A new question names its issue",
         "When an agent files a question through MCP create_item, it says what the issue is, and a "
         "recommendation from the asker carries a reason and one of the options or its own text; "
         "otherwise it is refused saying what to add. REST POST /api/items does not take `issue`.",
         "enforced", _src("app/mcp_server.py", "tool_create_item"), "code", risk="standard"),
    Rule("decision.subject_names_project", "build", "A question with a subject names its project",
         "A key that can see several projects names the project when it files a question with "
         "a subject.",
         "enforced", _src("app/mcp_server.py", "tool_create_item"), "code", risk="standard"),
    Rule("ruling.sources_resolve", "build", "A recommendation cites what decides it",
         "Each source of an arbiter's recommendation resolves, as answer_wait's do; one with no "
         "source must say that nothing recorded decides the question.",
         "enforced", _src("app/services/rulings.py", "SourceRefused"), "code", risk="standard"),
    Rule("ruling.one_per_version", "build", "One recommendation per version of a question",
         "A decision wait carries one recommendation for each version of its question and "
         "options; a new one waits for the question to change.",
         "enforced", _src("app/services/rulings.py", "AlreadyRecommended"), "code",
         risk="standard"),
    Rule("ruling.not_by_a_party", "build", "No recommendation from a party to the question",
         "An agent that asked a question, or built or reviewed the item that waits on it, "
         "cannot recommend an answer to it (GRPH-3109).",
         "enforced", _src("app/services/rulings.py", "PartyRefused"), "code", risk="standard"),
    Rule("ruling.purpose_conflict_needs_preamble", "build",
         "A purpose conflict needs a stated purpose",
         "An arbiter's recommendation may say how it goes against the project's preamble; that "
         "is refused on a decline and when the project has no preamble (GRPH-3156).",
         "enforced", _src("app/services/rulings.py", "PurposeConflictRefused"), "code",
         risk="standard"),
    Rule("ruling.standards_need_switch", "build",
         "Industry standards only when the project allows the search",
         "An arbiter's recommendation may carry the industry standards its web search found, "
         "and whether it searched, only while the project's \"Look up industry standards\" "
         "switch is on; each needs an https URL, within bounded counts and lengths, and is "
         "never a source (GRPH-3200).",
         "enforced", _src("app/services/rulings.py", "StandardsRefused"), "code",
         risk="standard"),
    Rule("ruling.accept_by_person", "build", "Only a signed-in person accepts a recommendation",
         "Accept on an arbiter's recommendation records it as the person's own answer; an agent "
         "or an API key cannot accept one, and an answer an agent passes on is stored as "
         "passed on (GRPH-3111).",
         "enforced", _src("app/services/rulings.py", "AcceptNeedsPerson"), "code",
         risk="standard"),
    Rule("ruling.accept_current_version", "build", "An answer is checked against the question as it is now",
         "When the question or its options changed after the page loaded, an answer that names "
         "the version it was read on (Accept, an option or written text) is refused and the "
         "page shows the new version; the check is made in the transaction that records the "
         "answer. An answer that names no version is not checked.",
         "enforced", _src("app/services/rulings.py", "QuestionChanged"), "code",
         risk="standard"),
    Rule("ruling.says_same_needed", "build", "An answer-first answer says whether it matches",
         "On a question chosen to be answered first, when the person's answer and the "
         "recommendation are not both one of the options, nothing is recorded until the person "
         "says whether they mean the same.",
         "enforced", _src("app/services/rulings.py", "SaysSameNeeded"), "code",
         risk="standard"),
    Rule("review.adversarial_evidence", "review", "Sign-off needs adversarial evidence",
         "Work above the effort threshold is signed off only with a sabotage receipt.",
         "enforced", _src("app/services/fleet.py", "MissingAdversarialEvidence"), "code",
         risk="high"),
    Rule("review.attest_the_head", "review", "Attest the head, not the base",
         "A sign-off names the commit reviewed, never the commit the branch was cut from.",
         "enforced", _src("app/services/fleet.py", "AttestedTheBase"), "code", risk="high"),
    Rule("review.predicates_compared", "review", "Predicates must have run",
         "A check that could not run is not a pass; it needs a comparison or a recorded waiver.",
         "enforced", _src("app/services/fleet.py", "UncomparedPredicate"), "code", risk="high"),
    Rule("review.clause_capability", "review", "Reviewer holds the clause's capability",
         "An acceptance clause needing a tool or a human is signed off only by a reviewer "
         "who declared it.",
         "enforced", _src("app/services/fleet.py", "ClauseCapability"), "code", risk="high"),
    Rule("review.acceptance_covered", "review", "Every acceptance clause is tested",
         "Sign-off names a test for each clause under ## Acceptance.",
         "enforced", _src("app/services/fleet.py", "MissingAcceptanceCoverage"), "code",
         risk="high"),
    Rule("review.dependencies_done", "review", "Open dependencies are not signed off",
         "Sign-off refuses an item while a dependency link points at work that is not done. "
         "A planner can waive it on the record with a reason.",
         "enforced", _src("app/services/fleet.py", "DependenciesOpen"), "code", risk="high"),
    Rule("memory.independent_adjudication", "learn", "Agents do not publish their own memory",
         "An agent may discard its candidate shard; only an independent judge publishes one.",
         "advisory", _src("app/services/memory.py", "agent_publish"), "code", channel="doc",
         risk="standard"),
    Rule("memory.write_mode", "learn", "Memory write mode",
         "Whether a candidate shard waits for review, is published on a judge's score, or is "
         "published with no assessment at all (trusted). A person sets it, with a reason.",
         "advisory", _src("app/services/memory.py"), "db", channel="doc", risk="standard"),
    Rule("memory.write_access", "learn", "Changing memory needs write access",
         "Retiring, restoring or applying recommendations to a shard needs write access to its "
         "project, or to at least one project when the shard has none.",
         "enforced", _src("app/routers/memory.py", "refuse_memory_write"), "code", risk="standard"),
    Rule("memory.retire_window", "learn", "Retire and restore follow the shard's state",
         "Only a published shard can be retired or kept, and a retired shard can be restored for "
         "14 days; after that the retirement is final.",
         "enforced", _src("app/services/memory.py", "RetireRefused"), "code", risk="standard"),
    Rule("review.role_gated_tools", "review", "Role-gated tools",
         "MCP tools outside an agent's role are refused.",
         "enforced", _src("app/services/fleet.py", "check_tool_role"), "code", risk="standard"),
    Rule("review.reviewer_diversity", "review", "Reviewer diversity",
         "Review should come from a different vendor than the builder.",
         "advisory", _src("app/services/fleet.py"), "code", channel="doc", risk="standard"),
    Rule("merge.ci_green", "merge", "Merged work passed CI",
         "CI attests suite_green on each item's branch; this reads the latest attestation on a "
         "merged item.",
         "checked", Enforcer("ci_job", ".github/workflows/ci.yml"), "derived", risk="high"),
    Rule("forge.branch_protection", "merge", "Forge branch protection",
         "The forge refuses direct pushes to the base branch.",
         "external", Enforcer("forge", "branch protection"), "derived", risk="high"),
    Rule("forge.required_checks", "merge", "Forge required checks",
         "Which checks the forge requires before a pull request can merge.",
         "external", Enforcer("forge", "required status checks"), "derived", risk="high"),
    Rule("plan.budget_cap", "plan", "Budget cap",
         "The gbfleet supervisor stops a worker that exceeds its budget.",
         "external", Enforcer("supervisor", "gbfleet budget cap"), "db", scope="org",
         risk="standard"),
    Rule("rules.person_adopts", "learn", "A person adopts a rule",
         "Only a person's request turns a library rule on or off or changes its params; "
         "agents and the recommendation engine only suggest.",
         "enforced", _src("app/services/rule_toggles.py", "Refused"), "code", risk="standard"),
    Rule("rules.org_lock_holds", "learn", "An org lock holds",
         "A project cannot override a library rule its org has locked.",
         "enforced", _src("app/services/rule_toggles.py", "Refused"), "code", scope="org",
         risk="standard"),
    Rule("rules.toggle_needs_admin", "learn", "Toggles need a project admin",
         "A project's library rule toggles are set by its owner or an admin.",
         "enforced", _src("app/services/rule_toggles.py", "Refused"), "code", risk="standard"),
    Rule("rules.proposal_cited", "learn", "A rule proposal is cited and checkable",
         "A rule proposal needs a citation that resolves (an item, observation or lesson of the "
         "project, a file present at the cited commit, or a url), a valid draft and a "
         "computable direction; a citation that could not be checked is a refusal.",
         "enforced", _src("app/services/rule_proposals.py", "Refused"), "code", risk="standard"),
    Rule("line.one_per_project", "plan", "One maintenance line per project",
         "A project has at most one maintenance line; a second create_line is refused and "
         "names the existing line.",
         "enforced", _src("app/services/lines.py", "Refused"), "code", risk="standard"),
    Rule("org.only_owner_cannot_leave", "build", "The only owner cannot leave",
         "A member may leave an organization, but its only owner is refused until somebody "
         "else is made an owner.",
         "enforced", _src("app/services/orgs.py", "leave_org"), "code", scope="org",
         risk="standard"),
    Rule("build.blocker_names_what_it_waits_on", "build", "A blocker names what it waits on",
         "Marking a ticket blocked through update_item, create_item or the REST route needs "
         "a blocker, an unfinished dependency or a wait:* tag. A blocker names an item key, "
         "a person or a decision and the step they take, a typed wait or a blocking-fix "
         "filing; a note naming none of these, or a person with no step, is refused, so no "
         "blocker can gate a drain after what it waited on has landed.",
         "enforced", _src("app/services/items.py", "refuse_unnamed_blocker"), "code",
         risk="standard"),
    Rule("plan.dependency_links_are_acyclic", "plan", "Dependency links form no cycle",
         "A dependency link a → b is refused when b already depends on a, directly or through "
         "other dependency links; two items waiting on each other never become ready. A "
         "blocker naming such an item is skipped with a note on the item instead.",
         "enforced", _src("app/services/links.py", "create_link"), "code", risk="standard"),
    Rule("agents.operating_loop", "build", "Operating loop",
         "Agents follow the operating loop and invariants in AGENTS.md.",
         "advisory", Enforcer("doc", "AGENTS.md"), "repo_file", channel="doc", risk="standard"),
)

RULES_BY_ID = {r.id: r for r in RULES}


def risk_of(rule_id: str) -> str | None:
    """The risk mark of a library rule — static (`RULES`) or pack (`LIBRARY_RISK`) — or None
    for an id the library does not mark (an org's own rule is GRPH-2368's). None is unmarked,
    never a guess at `standard`."""
    rule = RULES_BY_ID.get(rule_id)
    return rule.risk if rule is not None else LIBRARY_RISK.get(rule_id)


#: The two levels a gate row is keyed by (GRPH-P121 "Gate rows").
GATE_LEVELS = ("observe", "enforce")


def levels_in_force(db: Session, project_id: str | None) -> dict[str, str]:
    """Rule id -> its level (one of `GATE_LEVELS`) for every rule that applies to the project
    right now (GRPH-2386). A sign-off keeps this beside its audit row, so the work summary's
    gate rows can count the item in the row of each rule, at the level the rule had at that
    moment, without rebuilding toggle history.

    - A static rule with a server refusal path (`enforced`) has no switch: it is in force for
      every project, at `enforce`. A static rule that is advisory, checked or external gates
      nothing and has no level, so it is not listed — never drawn as enforcing.
    - A library rule or an org's own rule that is on is `observe` while it observes and
      `enforce` once active. One that is off, or that no longer loads against its primitive
      (unmeasured), is not listed.
    """
    from app.services import rule_toggles

    out = {r.id: "enforce" for r in RULES
           if r.enforcement == "enforced" and r.id not in rule_toggles.LIBRARY}
    for t in rule_toggles.effective(db, project_id):
        lib = rule_toggles.LIBRARY.get(t["rule_id"])
        if t.get("unmeasured_reason") or (lib is not None and lib.unmeasured_reason):
            continue
        if t.get("state") == "observing":
            out[t["rule_id"]] = "observe"
        elif t["on"]["value"]:
            out[t["rule_id"]] = "enforce"
    return out


#: A review bounce's KIND, as the reviewer records it, and the risk class (one of `RISKS`) it
#: reads back as (GRPH-2369). For a review bounce the reviewer's recorded kind decides the
#: class — nothing derives it from the reason text (`harness.bounce_category` is a keyword
#: guess).
BOUNCE_KIND_RISK = {"defect": "high", "record": "standard"}
BOUNCE_KINDS = tuple(BOUNCE_KIND_RISK)


def bounce_risk_class(kind: str | None) -> str | None:
    """The risk class a bounce's recorded kind reads back as, or None when it names none.

    None is not a class. A bounce without a kind is left out of the review gate rows, so an
    unrecorded class is never guessed; a kind outside `BOUNCE_KINDS` is refused at the bounce
    and reads back as None here too.
    """
    return BOUNCE_KIND_RISK.get(kind) if isinstance(kind, str) else None


def review_gate_bounces(kinds) -> dict[str, int]:
    """Review bounces counted per risk class — the review gate rows' bounce input.

    Takes each bounce's recorded kind. A bounce whose kind is missing (or unreadable) adds to
    no class: it appears in no review gate row, rather than in a guessed one. A class with no
    bounce is absent, not 0, because the caller decides which rows it sends.
    """
    out: dict[str, int] = {}
    for kind in kinds:
        risk = bounce_risk_class(kind)
        if risk is not None:
            out[risk] = out.get(risk, 0) + 1
    return out


#: Library rules (the signed pack's, `rule_toggles.LIBRARY`) whose primitive's refusal cites the
#: rule id from code. They are drawn from the pack, not from `RULES` — a static entry here would
#: draw each twice — so a refusal citing one is valid without being in `RULES_BY_ID`.
LIBRARY_BOUND_RULE_IDS = frozenset({"review.sabotage_required", "review.gap_blocks_sign_off",
                                    "review.distinct_vendor", "build.engine_evidence",
                                    "accept.human_clause_blocks", "build.found_bug"})

#: GRPH-2367: the risk mark of each library rule the signed pack carries (`rule_toggles.LIBRARY`).
#: The pack's templates hold no mark, and their ids are fixed in code (each gate checks
#: `RULE in LIBRARY`), so the mark is declared here, beside the static rules', and read through
#: `risk_of`. A pack rule absent from this table has no mark, and a test fails on it.
LIBRARY_RISK: dict[str, str] = {
    # high: the work itself was wrong or unproven.
    "review.sabotage_required": "high",       # a test that cannot fail
    "review.gap_blocks_sign_off": "high",     # an acceptance point not met
    "accept.human_clause_blocks": "high",     # an acceptance point nobody could check
    "build.engine_evidence": "high",          # the suite not shown green on every engine
    "merge.reopen_on_red": "high",            # a red suite after merge
    "merge.done_predicates": "high",          # done without the predicates (suite_green, ...)
    "review.sign_off_before_done": "high",    # done without review
    "build.undeclared_files": "high",         # a change outside declared files
    "plan.exclusive_areas": "high",           # two items on one single-writer path
    "plan.review_holds": "high",              # a path git cannot merge, built under a review
    "review.outside_review": "high",          # outside code run on this deployment's machines
    # standard: the record was incomplete, or the rule shapes process.
    "review.evidence_attached": "standard",   # missing evidence
    "review.distinct_vendor": "standard",
    "review.staff_every_row": "standard",
    "build.found_bug": "standard",
    "build.test_scope": "standard",
    "build.generated_files": "standard",
    "plan.shared_files": "standard",      # docs, generated files and lockfiles do not chain
    "plan.path_classes": "standard",
}

#: Package data written by the build of what ships — `graphban_pack.py` runs
#: `scripts/refusal_ratchet.py publish`, which writes nothing for a failing tree (GRPH-1185).
#: Gitignored: a source tree or editable install has none and reports unpublished.
REFUSAL_COVERAGE_FILE = Path(__file__).resolve().parents[1] / "data" / "refusal_coverage.json"


def refusal_coverage(path: Path | None = None) -> dict:
    """"N of M refusal sites name their rule", as the build of this package measured it.

    Read, never computed: a number worked out at runtime would come from whatever tree is
    deployed, failing or not. No file is `published: False` — nobody measured — and never a
    zero, which would read as "no refusal names its rule"."""
    import json

    try:
        data = json.loads((path or REFUSAL_COVERAGE_FILE).read_text())
    except (FileNotFoundError, ValueError):
        return {"published": False, "n": None, "m": None, "commit": None,
                "published_at": None}
    return {"published": True, "n": data["n"], "m": data["m"],
            "commit": data.get("commit") or None, "published_at": data.get("published_at")}


def source_url(path: str, version: str | None = None) -> str:
    """Graphban's own repo at the running release tag — not the tenant's code graph."""
    # The tag is the bare CalVer (`2026.10.24`) — scripts/graphban_release.py publishes no `v`.
    return f"{REPO_URL}/blob/{version or __version__}/backend/{path}"


def repo_file_url(path: str, version: str | None = None) -> str:
    """A repo-root file (ci.yml, AGENTS.md, docs/…) at the running release tag."""
    return f"{REPO_URL}/blob/{version or __version__}/{path}"


def _enforcer_out(e: Enforcer) -> dict:
    if e.kind == "graphban_source":
        url = source_url(e.ref)
    elif e.kind in ("ci_job", "doc"):
        url = repo_file_url(e.ref)
    else:
        url = ""
    return {"kind": e.kind, "ref": e.ref, "url": url}


#: Exception classes that ARE a refusal by policy. A function enforcer counts only when it
#: raises one of these — a bare `raise` of anything else (an `Unavailable`, a `ValueError`)
#: is an error path, and reporting it as enforcement would be a drawn rule read as a held one.
REFUSAL_CLASSES = ("Refused", "Forbidden")
#: The refusal class that carries `rule_id=`; the others cannot name a rule.
RULE_NAMING_CLASSES = ("Refused",)


def _raise_names(node: ast.Raise) -> set[str]:
    exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    if isinstance(exc, ast.Name):
        return {exc.id}
    if isinstance(exc, ast.Attribute):
        return {exc.attr}
    return set()


def _names_rule(node: ast.Raise, rule_id: str, consts: dict[str, str]) -> bool:
    """`raise Refused(..., rule_id="x")` — the raise carries the rule it enforces. The id may
    be a module-level string constant (`rule_id=OBSERVE_RULE`)."""
    call = node.exc
    if not isinstance(call, ast.Call):
        return False
    for k in call.keywords:
        if k.arg != "rule_id":
            continue
        v = k.value
        if isinstance(v, ast.Constant) and v.value == rule_id:
            return True
        if isinstance(v, ast.Name) and consts.get(v.id) == rule_id:
            return True
    return False


def raises_symbol(source: str, symbol: str, rule_id: str | None = None) -> bool:
    """True when `symbol` is a refusal in `source`: `raise symbol(...)`, or a function named
    `symbol` whose body raises a refusal class (`REFUSAL_CLASSES`). A name that only appears
    in a comment or string is not one, and neither is a function raising something else.

    With `rule_id`, a shared refusal class (`Refused`) counts only at a raise that names that
    rule, so one rule's raise cannot vouch for another's."""
    if not symbol:
        return False
    tree = ast.parse(source)
    consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
              and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
              for t in n.targets if isinstance(t, ast.Name)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and node.exc is not None and symbol in _raise_names(node):
            if (rule_id is None or symbol not in RULE_NAMING_CLASSES
                    or _names_rule(node, rule_id, consts)):
                return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == symbol:
            for n in ast.walk(node):
                if (isinstance(n, ast.Raise) and n.exc is not None
                        and _raise_names(n) & set(REFUSAL_CLASSES)
                        and (rule_id is None or not _raise_names(n) & set(RULE_NAMING_CLASSES)
                             or _names_rule(n, rule_id, consts))):
                    return True
    return False


def gitops_view_fields() -> set[str]:
    """Every value the gitops view resolves, read from its schema — a field added there
    without a registry entry fails `test_gitops_rules_cover_the_view`."""
    from app.schemas import GitopsField, GitopsFields, GitopsView
    top = {n for n, f in GitopsView.model_fields.items() if f.annotation is GitopsField}
    return top | set(GitopsFields.model_fields)


def _db_value(rule: Rule, view) -> dict:
    if rule.gitops_field is None:
        return {"value": None, "source": "unmeasured"}
    holder = view.fields if rule.gitops_field in gitops.FIELDS else view
    f = getattr(holder, rule.gitops_field)
    return {"value": f.value, "source": f.source}


BUDGET_CAP = "plan.budget_cap"
MEMORY_WRITE_MODE = "memory.write_mode"
ADJUDICATION = "memory.independent_adjudication"


def _write_mode(db: Session, project_id: str | None) -> str:
    from app.services import rule_toggles
    return rule_toggles.memory_write_mode(db, project_id)


def _budget_cap_value(db: Session, project_id: str | None) -> dict:
    from app.services import fleet_profiles
    policy = fleet_profiles.policy_of(db, project_id)
    cap = ((policy or {}).get("caps") or {}).get("per_item_tokens")
    if cap is None:
        return {"value": None, "source": "unmeasured"}
    return {"value": str(cap), "source": "project"}


def registry(db: Session, project_id: str | None, view=None) -> list[dict]:
    """`view` is a gitops view the caller already resolved: one fetch per request, because on
    a linked box each resolve is an org fetch and two of them can disagree (GRPH-1196)."""
    if view is None:
        view = gitops.resolve(db, project_id)
    from app.services import rule_toggles
    out = []
    for r in RULES:
        if r.id in rule_toggles.LIBRARY:
            # GRPH-1603: a static rule the pack now carries (`memory.write_mode`) is drawn once,
            # from the library, where its value and source resolve.
            continue
        d = {
            "id": r.id, "stage": r.stage, "title": r.title, "summary": r.summary,
            "enforcement": r.enforcement, "channel": r.channel,
            "enforcer": _enforcer_out(r.enforcer), "truth": r.truth, "scope": r.scope,
            "models": list(r.models), "value": None, "source": None, "control": None,
        }
        if r.id == MEMORY_WRITE_MODE:
            d["value"], d["source"], d["control"] = _write_mode(db, project_id), "project", "select"
        elif r.truth == "db":
            v = _budget_cap_value(db, project_id) if r.id == BUDGET_CAP else _db_value(r, view)
            d["value"], d["source"] = v["value"], v["source"]
            # Setting a gitops value moves unmeasured -> advisory, never to enforced.
            if v["source"] == "unmeasured" and r.gitops_field and r.id != BUDGET_CAP:
                d["enforcement"], d["channel"] = "unmeasured", None
        if r.id == ADJUDICATION and _write_mode(db, project_id) == "trusted":
            # GRPH-1497: a rule drawn must not read stronger than what holds it.
            d["not_used_reason"] = ("this project publishes agent memory without adjudication "
                                    f"({MEMORY_WRITE_MODE} = trusted)")
        out.append(d)
    return out + _library_entries(db, project_id)


def _library_entries(db: Session, project_id: str | None) -> list[dict]:
    """Library rules (GRPH-1262 / PRD-P63 D3): `truth = db` for the state and params, which
    resolve project → org → platform default, and `control = toggle`. Drawn at the level the
    PRIMITIVE provides; a rule that is off stays in the list and `rule_used` draws it not used."""
    from app.services import rule_toggles
    out = []
    from app.services import custom_rules
    for t in rule_toggles.effective(db, project_id):
        if custom_rules.is_custom(t["rule_id"]):
            crow = custom_rules.get(db, t["rule_id"], project_id)
            lib = custom_rules.library_rule(crow)
            if crow.state == "observing" and not lib.unmeasured_reason:
                # GRPH-1873 / P91 D5: observing is on and measured, never "not used": drawn
                # advisory (it holds nothing yet) and used.
                t = dict(t, on=dict(t["on"], value=True))
                lib = dataclasses.replace(lib, enforcement="advisory")
        else:
            lib = rule_toggles.LIBRARY[t["rule_id"]]
        out.append({
            "id": lib.id, "stage": lib.stage, "title": lib.title, "summary": lib.summary,
            "enforcement": lib.enforcement, "channel": None,
            "enforcer": _enforcer_out(lib.enforcer), "truth": "db", "scope": "project",
            "models": list(GITOPS_ALL_MODELS), "control": "toggle",
            "value": t["on"]["value"], "source": t["on"]["source"],
            "params": t["params"], "locked": t["locked"],
            **({"unmeasured_reason": lib.unmeasured_reason} if lib.unmeasured_reason else {}),
        })
    return out


# --- Flow model (GRPH-1156 / PRD-P61 §4) -------------------------------------------------
# The nodes are fixed in v1 and so are the edges: the flow is always drawn whole. The
# each rule carries its own stage id, so the registry and the map share one vocabulary.

STAGES = (
    ("spec", "Spec", "PRD, grill, approval"),
    ("plan", "Plan", "Decompose, allocate, seat"),
    ("build", "Build", "Claim, branch, naming"),
    ("review", "Review", "Authorship, diversity, reviewer bar, sign-off"),
    ("merge", "Merge", "Base branch, push rules, CI"),
    ("release", "Release", "Version source, release definition"),
    ("learn", "Learn", "Scans, lessons"),
)
STAGE_IDS = tuple(s[0] for s in STAGES)
EDGES = tuple((a, b) for a, b in zip(STAGE_IDS, STAGE_IDS[1:]))

#: strongest first; a stage takes the weakest of its used rules.
ENFORCEMENT_ORDER = ("enforced", "checked", "external", "advisory", "unmeasured")

NOT_USED_LABEL = "not used by this project's model"
#: A library rule whose toggle is off: drawn, never hidden (PRD-P63 D3).
TOGGLED_OFF_LABEL = "turned off for this project"

#: Rules that apply to a model only in part, beyond the registry's `models` field.
_PR_STEP_MODELS = ("push_to_base",)


#: Package data written by the build (`graphban_pack.py`): the skill names and the gban version
#: they ship at. Gitignored like the coverage file; a dev checkout reads the repo tree instead.
GBAN_SKILLS_FILE = Path(__file__).resolve().parents[1] / "data" / "gban_skills.json"
_CLI_ROOT = Path(__file__).resolve().parents[3] / "cli"


def shipped_skills(path: Path | None = None, cli_root: Path | None = None) -> dict | None:
    """The skills the `gban` package ships and its version: `{version, skills: [{name, url}]}`,
    each url at `cli-v<version>`. Read from package data, else from a repo checkout's
    `cli/` (pyproject.toml + src/gban/skills). None when neither exists: the server cannot read
    a project's `.claude/skills`, and a guessed list would read as a measured one."""
    import json
    import tomllib

    try:
        data = json.loads((path or GBAN_SKILLS_FILE).read_text())
        version, names = data["version"], data["skills"]
    except (FileNotFoundError, ValueError, KeyError):
        root = cli_root or _CLI_ROOT
        try:
            version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
            names = [p.name for p in (root / "src" / "gban" / "skills").iterdir() if p.is_dir()]
        except (FileNotFoundError, NotADirectoryError, KeyError, ValueError):
            return None
    base = f"{REPO_URL}/blob/cli-v{version}/cli/src/gban/skills"
    return {"version": version,
            "skills": [{"name": n, "url": f"{base}/{n}/SKILL.md"} for n in sorted(names)]}


def rule_used(rule: dict, model: str | None) -> bool:
    """Per rule, from the registry's `models`: an unknown model (unmeasured) uses everything."""
    if rule.get("control") == "toggle" and rule["value"] is not True:
        return False
    if rule.get("not_used_reason"):
        return False
    if model is None:
        return True
    if model not in rule["models"]:
        return False
    # The reviewer bar is a PR-step rule only when it asks the forge.
    if rule["id"] == "gitops.reviewer_bar" and model in _PR_STEP_MODELS:
        return rule["value"] != "forge"
    return True


def weakest(enforcements: list[str]) -> str:
    return max(enforcements, key=ENFORCEMENT_ORDER.index)


def _merged(item: Item) -> bool:
    """Done, with a PR that was linked: the work landed through a pull request."""
    if item.status != "done":
        return False
    return item.pr_linked_at is not None or any(
        isinstance(e, dict) and e.get("kind") == "url" and items.is_pr_url(e.get("url", ""))
        for e in item.evidence or [])


def ci_last_result(db: Session, project_id: str | None) -> dict | None:
    """The most recent `suite_green` attestation on a merged item of this project, or None.

    Read from stored receipts only — no live fetch. Receipts carry no clock of their own, so
    `at` is when the merged item last changed (its sign-off), the nearest date the server holds.
    A failing attestation is a result too: it reports `fail`, never silence."""
    if not project_id:
        return None
    best = None
    for it in db.query(Item).filter(Item.project_id == project_id, Item.status == "done"):
        if not _merged(it):
            continue
        runs = [a for a in items.attestation_receipts(it.evidence)
                if any(isinstance(q, dict) and q.get("name") == items.CI_PREDICATE
                       and q.get("compared") is not False for q in a.get("predicates") or [])]
        if not runs:
            continue
        last = runs[-1]
        passed = all(q.get("passed") is True for q in last["predicates"]
                     if q.get("name") == items.CI_PREDICATE)
        at = items._aware(it.updated_at)
        if best is None or at > best[0]:
            best = (at, {"outcome": "pass" if passed else "fail", "at": at.isoformat(),
                         "item": it.key, "commit": last.get("commit", "")})
    return best[1] if best else None


def flow(db: Session, project_id: str | None, user_id: str | None = None) -> dict:
    """The project's process as stages in fixed order. Unused rules stay on their stage,
    flagged; a stage is `not_used` only when every rule on it is, and a stage with no rules
    registered is `unmeasured` — nothing was looked at, which is not the same as clean."""
    view = gitops.resolve(db, project_id)
    if user_id is not None:
        gitops.fill_writable(view, db, user_id)
    rules = registry(db, project_id, view)
    model = view.model.value
    nodes = list(rules)
    for n in nodes:
        if n["enforcement"] == "checked":
            n["last_result"] = ci_last_result(db, project_id) if n["id"] == "merge.ci_green" else None
    shipped = shipped_skills()
    nodes.append({
        "id": "agents.skills_pack", "stage": "build",
        "title": "Agent instructions (Graphban pack)",
        "summary": "Skills the agents read, shipped in the gban package.",
        "enforcement": "advisory", "channel": "skill", "truth": "repo_file",
        "scope": "platform", "models": list(GITOPS_ALL_MODELS), "value": None,
        "source": None, "enforcer": {"kind": "skill", "ref": "gban skills", "url": ""},
        "skills": shipped["skills"] if shipped else None,
        "skills_version": shipped["version"] if shipped else None,
    })
    stages = []
    for sid, title, summary in STAGES:
        on = []
        for n in nodes:
            if n["stage"] != sid:
                continue
            used = rule_used(n, model)
            label = None if used else (
                n["not_used_reason"] if n.get("not_used_reason") else
                TOGGLED_OFF_LABEL if n.get("control") == "toggle" and n["value"] is not True
                else NOT_USED_LABEL)
            on.append(dict(n, used=used, label=label))
        used_rules = [n for n in on if n["used"]]
        if not on:
            state = "unmeasured"
        elif not used_rules:
            state = "not_used"
        else:
            state = weakest([n["enforcement"] for n in used_rules])
        stages.append({"id": sid, "title": title, "summary": summary, "state": state,
                       "rules": on})
    return {"model": model, "stages": stages, "edges": [list(e) for e in EDGES],
            "control": _control(db, view)}


def _control(db: Session, view) -> dict:
    """Which plane holds the git process, so the view needs no second gitops fetch."""
    from app.services import code_sync
    org = (code_sync.link_status(db).get("org") if view.control.state != "local" else "") \
        or view.org_id or ""
    return {"state": view.control.state, "writable": view.control.writable,
            "message": view.control.message, "org_name": org}
