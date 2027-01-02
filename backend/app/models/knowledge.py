"""The models of the `knowledge` area: memory, lessons, code map, scans, app topology (GRPH-3604).

Re-exported from `app.models`, so `create_all` and every `from app.models import ...` see them
exactly as before.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.db import Base
from app.models import _key_of  # defined before `__init__` imports this module
from app.models.base import EmbeddingType, utcnow


class MemoryShard(Base):
    __tablename__ = "memory_shards"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    # The review judge's last verdict, and the exact question it answered (GRPH-P15
    # follow-up). Keyed on a digest of the CONTEXT the judge was shown — candidate text,
    # the published memory it was checked against, the linked item, the code match — plus
    # the model and the sample count, so anything the verdict actually depends on changing
    # invalidates it, and nothing else does.
    #
    # Only SUCCESSFUL verdicts are stored. A grader that was unreachable, split with
    # itself, or answered unparseably said something about that moment, not about this
    # candidate; caching it would turn a transient failure into a permanent property of
    # the shard, which is this codebase's oldest defect wearing a cache.
    review_judge_key: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    review_judge_verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The keep/quality judge's last verdict (GRPH-1242), so the stale queue can show a
    # recommendation without asking a model on page load. Carries `key` (judge identity +
    # text) and `text_sha` (the text alone) beside the verdict: a background pass re-asks on
    # a key mismatch, and a read refuses a verdict about words the shard no longer says.
    # Successful verdicts only, for the same reason as `review_judge_verdict`.
    keep_judge_verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    scope: Mapped[str] = mapped_column(String, default="global")  # global/item
    source: Mapped[str] = mapped_column(String, default="")
    # Lifecycle (AL-49): agent self-reports enter as `candidate` and only reach the
    # default retrieval path once a human `publish`es them. `rejected` is kept for
    # provenance but never surfaces in search. `origin` records who/what wrote it.
    status: Mapped[str] = mapped_column(String, default="published", index=True)  # candidate|published|rejected
    origin: Mapped[str] = mapped_column(String, default="")  # user:<handle> | agent:<key> | agent:auto-extract
    embedding = mapped_column(EmbeddingType(settings.embed_dim), nullable=True)
    fresh: Mapped[bool] = mapped_column(Boolean, default=False)
    # Auto-triage provenance (AL-227): set when the scorer published/rejected this
    # shard without a human. `scoring_source` ("" = human-only) marks an auto-action
    # and names the signal ("similarity" | "llm"); `auto_confidence` is the score it
    # acted on. Powers the "recent auto-actions" lane and keeps every auto-action undoable.
    scoring_source: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    auto_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Whether this row went through the redactor (GRPH-305). False on anything written
    # before it existed — which is NOT the same as clean, and the whole reason this is
    # recorded rather than inferred from the text looking fine.
    scrubbed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                           nullable=False)
    # Not `scope`. Promoting does not clear project_id.
    reach: Mapped[str] = mapped_column(
        String, default="project", server_default="project", nullable=False, index=True
    )
    # "" = unclassified. Empty is a state, not a missing value.
    lesson_class: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    # pitfall | convention | principle; "" = unclassified. Not `lesson_class` (a different
    # taxonomy on the Lessons catalog). Existing rows stay "" — no backfill guess.
    shard_class: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    # NULL is unmeasured. SET NULL so a deleted user does not stay a countable ghost.
    actor_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # NULL is unmeasured. Ingest leaves this NULL; do not backfill from project_id.
    attributed_project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Set when a human or an applied recommendation retires a published shard. NULL means
    # never retired. Restorable for `RETIRE_RECOVERY_DAYS` after this; finality is computed
    # from this timestamp, so there is no sweep to forget to run.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a person confirms a stale shard is still right (Keep). `age_state` measures
    # the staleness clock from the later of this and `created_at`.
    kept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # {path: content_hash} of the code-graph nodes behind the originating item's touchpoints,
    # taken at publish and again at Keep (GRPH-1213). `origin_path_state` reports `changed`
    # only when a current hash differs from this. NULL means no baseline was taken (a shard
    # published before this existed, or with nothing hashed to cite), which reads `unknown`.
    cited_code_hashes: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    @property
    def item_key(self) -> str | None:
        return _key_of(self, self.item_id, "item")


class LessonOutcome(Base):
    """One counted thing that happened to a published lesson.

    Not a score. Effectiveness reads this list; an empty list is unknown, not 1.0.
    """

    __tablename__ = "lesson_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shard_id: Mapped[str] = mapped_column(ForeignKey("memory_shards.id"), index=True)
    # caught | missed | applied | contradicted
    kind: Mapped[str] = mapped_column(String)
    # human | recurrence | evidence
    source: Mapped[str] = mapped_column(String)
    related_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    related_shard_id: Mapped[str | None] = mapped_column(String, nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CodeNode(Base):
    """A described unit of the codebase — module / file / symbol — with an agent- or
    LLM-written summary, embedded for semantic search over structure.

    The *producer* is normally the external coding agent (it has the repo in context);
    Graphban's connected LLM is the *consumer* that reasons over what's stored. Keyed
    by (project_id, path) so a re-describe upserts. `content_hash` + `fresh` are the
    staleness handle: when a file's hash changes, the agent re-describes and the node is
    marked fresh again; a `prune` pass marks nodes it no longer saw as stale (fresh=False).
    """

    __tablename__ = "code_nodes"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # cn_...
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    path: Mapped[str] = mapped_column(String)  # app/services/items.py  or  ...items.py::create_item
    kind: Mapped[str] = mapped_column(String, default="file")  # module | file | symbol
    name: Mapped[str] = mapped_column(String, default="")  # short label
    lang: Mapped[str] = mapped_column(String, default="")  # python | ts | ...
    summary: Mapped[str] = mapped_column(Text, default="")  # what it is / does / owns
    content_hash: Mapped[str] = mapped_column(String, default="")  # source hash for staleness
    fresh: Mapped[bool] = mapped_column(Boolean, default=True)  # verified this describe pass
    # The commit this node was described AT (GRPH-54). Supplied by the describing agent,
    # which is the only party holding the repo. "" means unknown — a node described before
    # this existed, or an agent that passed none — and unknown must stay distinguishable
    # from current, because a map that cannot say when it was taken reads like a fresh one.
    revision: Mapped[str] = mapped_column(String, default="", server_default="")
    # The code map producer (`gban-codemap/<version>`) that last stamped this node's revision
    # and content_hash (GRPH-1845). "" = never stamped by a producer. A describe without the
    # producer marker does not move the revision or hash of a stamped node.
    producer: Mapped[str] = mapped_column(String, default="", server_default="")
    embedding = mapped_column(EmbeddingType(settings.embed_dim), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (UniqueConstraint("project_id", "path", name="uq_code_node_path"),)


class TouchPrediction(Base):
    """The code paths inferred from the text of an item that has no touchpoints (GRPH-3219).

    In the database, not process memory, because the API runs several workers and each would
    pay the embedding requests again. `basis` digests everything the inference read: the item's
    text, the embedding model and the project's code graph. A row whose basis is not the current
    one is not used, and the next prediction replaces it.

    No foreign keys, on purpose. The row is written on a session of its own while the caller's
    transaction may hold the item or project row locked, and a key check would then wait on its
    own caller. `collision._remember` drops the rows of finished items, and deleting a project
    takes its rows (`projects._UNLINKED_PROJECT_REFS`).
    """

    __tablename__ = "touch_predictions"

    item_id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    basis: Mapped[str] = mapped_column(String)
    paths: Mapped[list] = mapped_column(JSON, default=list)


class CodeEdge(Base):
    """A directed, typed relation between two code paths — imports / calls / owns /
    tested_by / references. Stored by *path* (not node id) so an edge may point at a node
    that hasn't been described yet (a dangling target is still information)."""

    __tablename__ = "code_edges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    src: Mapped[str] = mapped_column(String)  # path
    dst: Mapped[str] = mapped_column(String)  # path
    type: Mapped[str] = mapped_column(String, default="imports")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "src", "dst", "type", name="uq_code_edge"),
    )


class CodeRef(Base):
    """A directed link from a tracker item OR request to a code path — the bridge between
    the *work* (ideas/bugs/features) and the *code graph*. Distinct from an item's free-text
    `touchpoints` (fuzzy, glob-matched live): a CodeRef is an explicit, typed, curated edge to
    a specific path. Stored by path so it can point at a not-yet-described node."""

    __tablename__ = "code_refs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    ref_type: Mapped[str] = mapped_column(String)  # item | request
    ref_id: Mapped[str] = mapped_column(String)  # AL-12 / R-31
    path: Mapped[str] = mapped_column(String)  # code node path (may be undescribed)
    relation: Mapped[str] = mapped_column(String, default="affects")  # affects|implements|fixes|tests|references
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "ref_type", "ref_id", "path", "relation", name="uq_code_ref"),
    )


class CodeScan(Base):
    """One scanner's report for a path at a commit (GRPH-1035 / PRD-P51 §3).

    The agent (or fleet skill) has the checkout and REPORTS findings — the server has no
    working tree, exactly like `describe_code`. Path-keyed and dangle-safe: a scan may name
    a path nobody has described yet.

    **Absence is not clean.** No row for (project, scanner, path) means never scanned.
    A row with zero findings at `scanned_sha` is clean-at-that-sha only; when head moves,
    that row becomes stale rather than quietly green.
    """

    __tablename__ = "code_scans"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # cs_...
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    # Category the overlay rolls up (security | refactor | stub | deadcode | coverage | tests | work).
    category: Mapped[str] = mapped_column(String, default="security", server_default="security")
    scanner_id: Mapped[str] = mapped_column(String)  # pip-audit | bandit | osv-scanner | ...
    scanner_version: Mapped[str] = mapped_column(String, default="", server_default="")
    path: Mapped[str] = mapped_column(String)  # repo-relative prefix, e.g. backend/
    scanned_sha: Mapped[str] = mapped_column(String, default="", server_default="")
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Who reported — untrusted agent input carries provenance so a weak scanner's "clean"
    # is distinguishable from a thorough one's.
    reported_by: Mapped[str] = mapped_column(String, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Producer outcome (GRPH-1125): complete | tool_missing | not_applicable | incomplete.
    result: Mapped[str] = mapped_column(String, default="complete", server_default="complete")
    # A `config` record's three sub-results (GRPH-3159, P152 S1), JSON
    # {settings|encryption|logging: complete|not_applicable|incomplete|tool_missing|not_read}.
    # Empty for every other category. `not_read` is never clean.
    sub_results: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A complete `secrets` row's scan state (GRPH-3185, P152 S2), JSON
    # {tool, version, rules_hash, last_commit}: what the next run compares to decide whether
    # it may read only the commits added since. Empty for every other row (= no state).
    scan_state: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A complete `inventory` row's two totals (GRPH-3186, P152 S2): unique components (package
    # type, name, version) and those with no licence recorded. Kept on the record after its
    # inventory file is replaced, so an older record still shows its counts. None elsewhere.
    inventory_components: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_no_licence: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        # Every report is a row; the newest per scanner+path is the cell (GRPH-1128).
        Index("ix_code_scans_project_scanner_path", "project_id", "scanner_id", "path"),
        Index("ix_code_scans_project_category_path", "project_id", "category", "path"),
    )


class ScanInventory(Base):
    """The latest complete dependency inventory of a project (GRPH-3186, P152 S2).

    One row per project. A complete `inventory` record replaces it, and the replaced
    document is gone: an older record keeps its counts and reads "inventory no longer kept".
    A record that did not complete never touches it. Downloaded only through the
    authenticated route, by a caller who can read the project's scan results.
    """

    __tablename__ = "scan_inventories"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    scan_id: Mapped[str] = mapped_column(String)  # the complete code_scans row it came from
    scanned_sha: Mapped[str] = mapped_column(String)
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    components: Mapped[int] = mapped_column(Integer, default=0)
    no_licence: Mapped[int] = mapped_column(Integer, default=0)
    # JSON: {tool, tool_version, components: [{type, name, version, licences}]}.
    document: Mapped[str] = mapped_column(Text, default="", server_default="")


class ScanFinding(Base):
    """One finding inside a CodeScan. Summaries are untrusted agent data."""

    __tablename__ = "scan_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(ForeignKey("code_scans.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    path: Mapped[str] = mapped_column(String, default="", server_default="")  # more specific path
    severity: Mapped[str] = mapped_column(String, default="medium", server_default="medium")
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Optional link into tracker / code graph / PRD — empty means none.
    link_kind: Mapped[str] = mapped_column(String, default="", server_default="")  # item|code|prd|""
    link_ref: Mapped[str] = mapped_column(String, default="", server_default="")
    # Optional grain (GRPH-1127): npm audit identity, knip rollups, etc.
    advisory_id: Mapped[str] = mapped_column(String, default="", server_default="")
    dependency: Mapped[str] = mapped_column(String, default="", server_default="")  # direct|transitive
    fixed_version: Mapped[str] = mapped_column(String, default="", server_default="")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Which `config` sub-result the finding counts under (GRPH-3159); empty elsewhere.
    sub_result: Mapped[str] = mapped_column(String, default="", server_default="")

    __table_args__ = (
        Index("ix_scan_findings_scan_id", "scan_id"),
        Index("ix_scan_findings_project_id", "project_id"),
    )


class AppTopology(Base):
    """One current app-topology record per project (GRPH-1098 / PRD-P55 §2).

    The server never holds the repo, so a producer that does posts the map. One row
    per project; a valid post replaces it. `previous_mapped_sha` is the sha the
    replaced row was mapped at, kept for display — not a history of the map.
    No row means unmapped, which is not "this app calls nothing".
    """

    __tablename__ = "app_topologies"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    producer_id: Mapped[str] = mapped_column(String, default="")
    producer_version: Mapped[str] = mapped_column(String, default="")
    mapped_sha: Mapped[str] = mapped_column(String, default="")
    mapped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # The replaced record's mapped sha. "" on the first post — there was no previous.
    previous_mapped_sha: Mapped[str] = mapped_column(String, default="", server_default="")
    # The posting credential. Distinct from producer_id, which the producer declares
    # (gban's name and version). A caller-supplied producer is not who held the key.
    posted_by: Mapped[str] = mapped_column(String, default="", server_default="")
    components: Mapped[list] = mapped_column(JSON, default=list)
    infrastructure: Mapped[list] = mapped_column(JSON, default=list)
    external_services: Mapped[list] = mapped_column(JSON, default=list)
    unresolved: Mapped[list] = mapped_column(JSON, default=list)
    edges: Mapped[list] = mapped_column(JSON, default=list)
    # What the producer read and did not read (GRPH-2171). None = not reported, which
    # is not "complete": a consumer cannot tell a partial map from a full one without it.
    coverage: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)


class StackFirstSeen(Base):
    """The commit range in which a Stack map part or connection first appeared (GRPH-3732, P176).

    Written by `replace_app_topology` in the same transaction as the map it came with, for each
    part or connection the replaced map did not hold. `from_sha`/`to_sha` are the two maps'
    commits and `from_at`/`to_at` when they were posted. `files` are the provenance files the
    producer named for it, the files that prove it. First write wins. A part already mapped
    before this shipped has no row, which reads as an unknown range.
    """

    __tablename__ = "stack_first_seen"
    __table_args__ = (UniqueConstraint("project_id", "kind", "key", name="uq_stack_first_seen"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # part | connection
    key: Mapped[str] = mapped_column(String(400))
    from_sha: Mapped[str] = mapped_column(String, default="")
    to_sha: Mapped[str] = mapped_column(String, default="")
    from_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    to_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    files: Mapped[list] = mapped_column(JSON, default=list)


class SpecCauseDecision(Base):
    """A person's answer on one possible cause (GRPH-3736, P176).

    `decision` is `confirmed` or `rejected` ("That's not the cause"). `trail_hash` is the
    hash of the trail as the person saw it: a rejection hides the tag only while the trail
    still hashes the same, and a confirmation files nothing once the trail has moved.
    `filed_item_id` is the ticket a filed cause became; `reported_request_id` the report
    the person read and sent to Graphban. One row per gap; the last answer wins.
    """

    __tablename__ = "spec_cause_decisions"
    __table_args__ = (UniqueConstraint("project_id", "kind", "key", name="uq_spec_cause_decision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # part | connection
    key: Mapped[str] = mapped_column(String(400))
    cause: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(16))  # confirmed | rejected
    trail_hash: Mapped[str] = mapped_column(String(64))
    decided_by: Mapped[str] = mapped_column(String)  # user:<id>
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    filed_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    reported_request_id: Mapped[str | None] = mapped_column(String, nullable=True)
