"""Code-structure graph service (feature: agent-described codebase map).

A queryable map of the code itself — `CodeNode`s (module/file/symbol, each with an
embedded summary) joined by typed `CodeEdge`s (imports/calls/owns/tested_by/references).

The producer is normally the *external coding agent* via the MCP `describe_code` tool:
it has the real repo in context, so it describes structure as ground truth. Graphban's
connected LLM is the *consumer* — `search_code` / `neighbors` / `get_code_map` are what it
(and the UI) read to reason about the codebase without holding a checkout.

Edges are keyed by path so they can point at a not-yet-described node. Item↔code links are
*not* stored here — items already carry `touchpoints`, so `neighbors` intersects those live
(one source of truth) rather than duplicating the relation.
"""
# area: knowledge
from __future__ import annotations

import fnmatch
import re
import uuid

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.embeddings import cosine_similarity, get_embedder, safe_embed
from app.errors import NotFound
from app import hashing
from app.models import CodeEdge, CodeNode, CodeRef, Item, Request
from app.services import items as items_svc
from app.services.clustering import _match, _symbol_parts

# What each kind MEANS (GRPH-382). The enum existed without definitions, so callers guessed —
# and the live graph guessed the same way 119 times out of 123, labelling every file a module
# and never once producing a symbol. A vocabulary nobody can look up is one nobody applies
# consistently.
#
#   module — a PACKAGE or DIRECTORY: `backend/app/services`, `web/src/lib`. A thing that
#            CONTAINS other things, and therefore has no file extension.
#   file   — ONE SOURCE FILE: `backend/app/services/items.py`.
#   symbol — a NAMED THING INSIDE a file, written `path::name`:
#            `backend/app/services/items.py::claim_next`.
#   doc    — PROSE a human wrote for a reader: `AGENTS.md`, `docs/mcp.md`, `README.md`.
#   config — a file that CONFIGURES something rather than executing: `docker-compose.yml`,
#            `web/nginx.conf`, `pyproject.toml`, `.cursor/rules/*`.
#
# The distinction is not cosmetic. PRD-20 D5 encodes kind in node fill and argues presence
# clouds are safe because they use a different channel; on a graph that is 97% one value, that
# argument defends something that is not there.
#
# `doc` and `config` exist because the graph could not represent them AT ALL (GRPH-381), and
# measured on the live instance that was 15 of 100 item touchpoints resolving to nothing —
# `docs/mcp.md` twice, `AGENTS.md`, `README.md`, `web/nginx.conf`, `.cursor/rules/*`. These are
# load-bearing files: the rules file every agent reads, the tool contract, the thing that primes
# editor agents. Work touching them is exactly the work whose blast radius a human wants to see.
NODE_KINDS = ["module", "file", "symbol", "doc", "config"]

# Suffix tables, deliberately not a filesystem probe: the server holds no checkout, and
# `describe_code`'s caller is the only thing that does — which is why the server can validate
# the SHAPE of a claim but never its truth.
#
# Split three ways rather than one, because that is the whole of GRPH-381. Order matters below:
# a path is tested against doc and config BEFORE code, since `.md` and `.yml` used to fall into
# the code table and would otherwise keep doing so.
_DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt", ".adoc")
_CONFIG_SUFFIXES = (
    ".toml", ".yaml", ".yml", ".json", ".ini", ".cfg", ".conf", ".env", ".properties",
    ".lock", ".mdc",  # .mdc — Cursor rule files
)
_CODE_SUFFIXES = (
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".rb", ".java",
    ".kt", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".php", ".sh", ".sql",
    ".css", ".scss", ".html", ".vue", ".svelte",
)
# Extensionless files that are nonetheless config, matched on the basename. Without this,
# `Dockerfile` and `Makefile` read as packages — the same shape a directory has.
_CONFIG_BASENAMES = frozenset({
    "dockerfile", "makefile", "procfile", "caddyfile", "justfile", "brewfile", ".gitignore",
    ".dockerignore", ".editorconfig", ".gitattributes", ".npmrc", ".nvmrc",
})

# Suffixes that describe how a file is USED rather than what it IS (GRPH-402). They wrap a real
# file: `nginx.conf.template` is a config file for the same reason `nginx.conf` is. Matching on
# the final suffix alone made it a `module` — the one kind meaning "this contains other things",
# i.e. the shape a directory has. Stripped and re-evaluated rather than added to the config
# table, because `settings.py.j2` is a template of CODE and belongs with code.
_WRAPPER_SUFFIXES = (".template", ".tmpl", ".j2", ".example", ".sample", ".dist", ".in")

# Kept as the union, because `area_matches` and anything else asking "is this a file at all"
# wants every suffix rather than the three tables separately.
_SOURCE_SUFFIXES = _CODE_SUFFIXES + _DOC_SUFFIXES + _CONFIG_SUFFIXES + _WRAPPER_SUFFIXES


def _strip_wrappers(low: str) -> tuple[str, bool]:
    """Peel trailing wrapper suffixes. Returns (stripped, whether anything came off).

    Loops, because `.env.example.template` is a real shape, and is bounded so a pathological
    name cannot spin. Only TRAILING wrappers matter: in `graphban-claim.example.json` the
    wrapper is already interior and `.json` decides correctly without help.
    """
    stripped = False
    for _ in range(4):
        for w in _WRAPPER_SUFFIXES:
            if low.endswith(w) and len(low) > len(w):
                low, stripped = low[: -len(w)], True
                break
        else:
            break
    return low, stripped


def kind_for_path(path: str) -> str:
    """The kind a path's SHAPE implies.

    `path::name` is a symbol; then doc, config and code by suffix; then a handful of
    extensionless config basenames; anything left is a package.

    Used to validate a caller's claim at write time, and to reclassify rows written before the
    vocabulary above existed.
    """
    p = (path or "").strip()
    if "::" in p:
        return "symbol"
    low = p.lower()
    low, wrapped = _strip_wrappers(low)
    # A bare wrapper (`deploy.template`) has nothing underneath to classify, and calling it a
    # package would repeat the bug one level down. A template of an unnamed thing is config.
    if wrapped and not low.endswith(_SOURCE_SUFFIXES):
        return "config"
    base = low.rsplit("/", 1)[-1]
    if low.endswith(_DOC_SUFFIXES):
        return "doc"
    if low.endswith(_CONFIG_SUFFIXES) or base in _CONFIG_BASENAMES:
        return "config"
    if low.endswith(_CODE_SUFFIXES):
        return "file"
    return "module"


EDGE_TYPES = ["imports", "calls", "owns", "tested_by", "references"]
REF_TYPES = ["item", "request"]
# How a piece of work relates to a code path (item/request → code node).
REF_RELATIONS = ["affects", "implements", "fixes", "tests", "references"]


def _embed_input(*, path: str, name: str, summary: str) -> str:
    """What we embed for semantic search: the human-meaningful text of the node."""
    return " ".join(p for p in (name, path, summary) if p)


def backfill_embeddings(db: Session) -> int:
    """Re-embed every code node with the current provider. Run after switching
    providers or changing the embedding dimension (AL-64)."""
    embedder = get_embedder()
    nodes = list(db.scalars(select(CodeNode)).all())
    for n in nodes:
        n.embedding = embedder.embed(_embed_input(path=n.path, name=n.name, summary=n.summary))
    db.commit()
    return len(nodes)


# ── describe (upsert) ─────────────────────────────────────────────────────────

def upsert_node(
    db: Session,
    *,
    project_id: str,
    path: str,
    kind: str = "file",
    name: str | None = None,
    lang: str = "",
    summary: str | None = None,
    content_hash: str = "",
    fresh: bool = True,
    revision: str = "",
    retained_unspecified: list | None = None,
    producer: str = "",
    kept_revision: list | None = None,
) -> CodeNode:
    """Create or update the node at (project_id, path). Re-embeds only when the embed
    input actually changed, so an unchanged re-describe is cheap."""
    path = path.strip()
    # Was: `if kind not in NODE_KINDS: kind = "file"`.
    #
    # Two different failures were being handled as one. An UNRECOGNISED kind is invalid input
    # and now refuses — silently rewriting it to `file` is why a caller passing junk got a
    # plausible node back and never learned. A kind that CONTRADICTS the path's shape is the
    # common case (119 of 123 live nodes are files labelled `module`), and refusing it would
    # break every agent currently describing code. So it is corrected to the shape the path
    # implies, and `describe_code` REPORTS the correction — the data gets right immediately and
    # the caller is told, which is the part silent coercion never did.
    if kind not in NODE_KINDS:
        raise ValueError(f"unknown kind {kind!r} for {path!r}; valid: {', '.join(NODE_KINDS)}")
    kind = kind_for_path(path)
    node = db.scalars(
        select(CodeNode).where(CodeNode.project_id == project_id, CodeNode.path == path)
    ).first()
    # None = "not supplied": an existing node keeps its stored value, a new node starts empty.
    # An explicit "" still clears (GRPH-1819).
    if node is not None:
        name = node.name if name is None else name
        summary = node.summary if summary is None else summary
    else:
        name = name or ""
        summary = summary or ""
    new_embed_input = _embed_input(path=path, name=name, summary=summary)

    if node is None:
        node = CodeNode(
            id="cn_" + uuid.uuid4().hex[:10],
            project_id=project_id,
            path=path,
            kind=kind,
            name=name,
            lang=lang,
            summary=summary,
            content_hash=content_hash,
            fresh=fresh,
            revision=revision,
            producer=producer,
            embedding=safe_embed(new_embed_input),
        )
        db.add(node)
    else:
        old_embed_input = _embed_input(path=node.path, name=node.name, summary=node.summary)
        node.kind = kind
        node.name = name
        node.lang = lang or node.lang
        node.summary = summary
        # GRPH-1845: a node the code map producer stamped keeps its revision and content_hash
        # against a describe that is not the producer's (a fleet child describing from its
        # branch). Summary, name and edges still update. A producer batch always wins.
        keep = bool(node.producer) and not producer and (
            (revision and revision != node.revision)
            or (content_hash and content_hash != node.content_hash)
        )
        if keep:
            if kept_revision is not None:
                kept_revision.append(path)
        else:
            # A hash whose rule is unknown never overwrites one whose rule is known
            # (GRPH-406). `upsert` used to take whatever arrived, so an agent that had not
            # adopted the spec destroyed the provenance an agent that had just established —
            # and `code_sync.compute_diff` then re-pushed every path it touched, which is the
            # churn this exists to stop. PRD-17 made several agents describing one project the
            # normal case, so that collision is the common one rather than a corner.
            #
            # Monotone on purpose: provenance can improve and never degrade. The server cannot
            # compute the hash — it never sees the file — so retaining the better of the two is
            # the whole of what it CAN do, and it needs no migration and breaks no caller.
            if content_hash and hashing.comparable(node.content_hash) and not hashing.comparable(content_hash):
                if retained_unspecified is not None:
                    retained_unspecified.append(path)
            else:
                node.content_hash = content_hash or node.content_hash
            # `or node.revision`, matching content_hash: a describe that omits the revision is
            # saying "I do not know", not "forget what you knew". Overwriting a recorded sha
            # with "" would let one legacy caller silently un-pin a whole map.
            node.revision = revision or node.revision
            if producer:
                node.producer = producer
        node.fresh = fresh
        if new_embed_input != old_embed_input:
            node.embedding = safe_embed(new_embed_input)
    return node


def delete_project_graph(db: Session, project_id: str) -> dict:
    """Purge a project's code graph — actually DELETE every node and edge (AL-137 D8: remove
    the synced graph from the cloud). Unlike prune/mark_paths_stale, this doesn't just flag
    stale; it removes. Returns the counts deleted."""
    nodes = db.scalars(select(CodeNode).where(CodeNode.project_id == project_id)).all()
    edges = db.scalars(select(CodeEdge).where(CodeEdge.project_id == project_id)).all()
    counts = {"deleted_nodes": len(nodes), "deleted_edges": len(edges)}
    for row in (*nodes, *edges):
        db.delete(row)
    return counts


def mark_paths_stale(db: Session, project_id: str, paths: list[str]) -> int:
    """Mark specific nodes stale (`fresh=False`) — the incremental-sync counterpart of
    describe_code's batch prune (AL-139). Used when a linked local instance reports paths it
    removed. Never deletes; a later describe re-freshens whatever is still real."""
    if not paths:
        return 0
    rows = db.scalars(
        select(CodeNode).where(CodeNode.project_id == project_id, CodeNode.path.in_(list(paths)))
    ).all()
    for node in rows:
        node.fresh = False
    drop_imports_from(db, project_id, paths)
    return len(rows)


def drop_imports_from(db: Session, project_id: str, srcs, keep: set[tuple[str, str]] | None = None,
                      producer: str = "") -> int:
    """Delete the outgoing `imports` edges of `srcs`, except the (src, dst) pairs in `keep`
    (GRPH-2173). Only `imports`, and the `owns` edges naming a file's own symbols
    (`file -> file::name`, GRPH-2514): those are derived from a file's content, so they are
    the producer's to replace. With `producer`, so are the symbol edges the code map derives
    (GRPH-3141): `calls` from `file::function` to `file::name`, and `references` from the file
    to `file::Class.field`. Every other edge is a hand-made claim and is never touched, a
    file-to-file `calls` or `references` included.

    Edges used to be add-only, so a removed import or a deleted file left its edge in the graph
    for good, and neighbour and impact queries reported dependencies that no longer existed.
    """
    srcs = sorted({str(p).strip() for p in srcs if str(p).strip()})
    if not srcs:
        return 0
    keep = keep or set()
    rows = db.scalars(
        select(CodeEdge).where(
            CodeEdge.project_id == project_id,
            CodeEdge.type == "imports",
            CodeEdge.src.in_(srcs),
        )
    ).all()
    n = 0
    # GRPH-2514. A file's symbol list, `owns` edges `file -> file::name`, is derived from its
    # content the same way, so a renamed or deleted function does not stay listed.
    rows = [*rows, *(e for e in db.scalars(
        select(CodeEdge).where(
            CodeEdge.project_id == project_id,
            CodeEdge.type == "owns",
            CodeEdge.src.in_(srcs),
        )
    ).all() if e.dst.startswith(f"{e.src}::"))]
    if producer:
        # The functions a file's `calls` start from are the names its `owns` edges list, so
        # they are found by key rather than by scanning every edge for a path prefix.
        owned = [e.dst for e in rows if e.type == "owns"]
        for type_, starts in (("references", srcs), ("calls", owned)):
            for i in range(0, len(starts), 1000):
                rows += [e for e in db.scalars(
                    select(CodeEdge).where(
                        CodeEdge.project_id == project_id,
                        CodeEdge.type == type_,
                        CodeEdge.src.in_(starts[i:i + 1000]),
                    )
                ).all() if "::" in e.dst]
    for edge in rows:
        if (edge.src, edge.dst) not in keep:
            db.delete(edge)
            n += 1
    return n


def upsert_edge(db: Session, *, project_id: str, src: str, dst: str, type_: str = "imports") -> CodeEdge | None:
    src, dst = src.strip(), dst.strip()
    if not src or not dst:
        return None
    if type_ not in EDGE_TYPES:
        type_ = "references"
    existing = db.scalars(
        select(CodeEdge).where(
            CodeEdge.project_id == project_id,
            CodeEdge.src == src,
            CodeEdge.dst == dst,
            CodeEdge.type == type_,
        )
    ).first()
    if existing is not None:
        return existing
    edge = CodeEdge(project_id=project_id, src=src, dst=dst, type=type_)
    db.add(edge)
    return edge


def describe_code(
    db: Session,
    *,
    project_id: str,
    nodes: list[dict] | None = None,
    edges: list[dict] | None = None,
    prune: bool = False,
    revision: str = "",
    stale: list[str] | None = None,
    producer: str = "",
    advance_from: str = "",
) -> dict:
    """Upsert a batch of nodes and edges the agent has described. Idempotent by
    (project_id, path) for nodes and (project_id, src, dst, type) for edges.

    `prune=True` marks any *existing* node in this project that wasn't in this batch as
    stale (`fresh=False`) — the invalidation half of the staleness handle. It never
    deletes; a later describe re-freshens whatever is still real.

    An ABSENT `summary`/`name` key on a node keeps the stored value; an explicit "" clears it.
    `stale` is a list of paths marked stale (never deleted), independent of `prune`.

    `revision` is the commit this batch was described at, stamped on every node it upserts
    (GRPH-54). One value per call rather than one per node: a describe pass runs against a
    single checkout, so a per-node revision would invite a caller to report a mixture that
    cannot physically have been observed in one pass. Omitting it leaves the nodes at the
    unknown revision, which `map_revision` refuses to treat as agreement.

    `producer` marks the batch as the code map producer's (`gban-codemap/<version>`). It stamps
    each node it upserts; a later batch WITHOUT it cannot change the revision or content_hash of
    a stamped node (GRPH-1845), and the paths kept are reported as `kept_revision`.

    Import edges are replaced, not only added (GRPH-2173). A node described at a `revision`
    whose `content_hash` changed has its outgoing `imports` edges replaced by the ones in this
    batch (none in the batch = none kept); a node marked stale, by `stale` or `prune`, loses
    its outgoing `imports`. A batch from the code map producer replaces that file's symbol
    `calls` and `references` the same way (GRPH-3141). No other edge is removed here.

    `advance_from` moves the map's pin in one statement (GRPH-2177): with `revision` and a
    `producer` marker, every live file node (fresh, hashed, not a `::` symbol) still at
    `advance_from` is re-stamped at `revision`. The incremental map posts only the files that
    changed and then advances the rest, rather than re-posting every node it did not touch. It
    runs after this batch's nodes, edges and stale paths, and is reported as `advanced`.
    """
    if advance_from and (not revision or not producer):
        # Checked before anything is written, so a refused call changes nothing.
        raise ValueError("advance_from needs `revision` and `producer`")
    # The collision index is a snapshot. A describe changes which symbols are placed,
    # and a caller that described and then clustered in one session must see the write
    # (GRPH-2609). Dropping it before the write means a failed describe reloads the
    # unchanged graph rather than serving the previous snapshot forever.
    _drop_symbol_index(db, project_id)
    nodes = nodes or []
    edges = edges or []
    seen_paths: set[str] = set()
    # The hash each described path had BEFORE this batch (GRPH-2173). A path whose content
    # changed at a revision has its import edges replaced by this batch's set; one whose
    # content did not (the incremental map's restamp of every unchanged file) keeps them, since
    # imports are a function of content and that batch carries none for it.
    batch_paths = [str(n.get("path", "")).strip() for n in nodes]
    batch_paths = [p for p in batch_paths if p]
    old_hash: dict[str, str] = {}
    if revision and batch_paths:
        old_hash = dict(db.execute(
            select(CodeNode.path, CodeNode.content_hash).where(
                CodeNode.project_id == project_id, CodeNode.path.in_(batch_paths))
        ).all())
    replace_imports: set[str] = set()

    n_up = 0
    corrected: list[dict] = []
    retained: list[str] = []
    kept_rev: list[str] = []
    for n in nodes:
        path = str(n.get("path", "")).strip()
        if not path:
            continue
        asked = str(n.get("kind", "file"))
        upsert_node(
            db,
            project_id=project_id,
            path=path,
            kind=asked,
            name=None if n.get("name") is None else str(n["name"]),
            lang=str(n.get("lang", "")),
            summary=None if n.get("summary") is None else str(n["summary"]),
            content_hash=str(n.get("content_hash", "")),
            revision=revision,
            retained_unspecified=retained,
            producer=producer,
            kept_revision=kept_rev,
        )
        # Reported, not silent (GRPH-382). Coercing without saying so is how the live graph
        # became 97% one value with nobody noticing; a caller that learns it mislabelled can
        # stop doing it, and one that is never told cannot.
        implied = kind_for_path(path)
        if asked in NODE_KINDS and asked != implied:
            corrected.append({"path": path, "asked": asked, "stored": implied})
        seen_paths.add(path)
        n_up += 1
        h = str(n.get("content_hash", "") or "")
        if (revision and h and h != old_hash.get(path)
                and path not in kept_rev and path not in retained):
            replace_imports.add(path)

    if replace_imports:
        new_imports = {
            (str(e.get("src", "")).strip(), str(e.get("dst", "")).strip())
            for e in edges if str(e.get("type", "imports")) in ("imports", "owns", "calls", "references")
        }
        drop_imports_from(db, project_id, replace_imports, keep=new_imports, producer=producer)

    e_up = 0
    for e in edges:
        edge = upsert_edge(
            db,
            project_id=project_id,
            src=str(e.get("src", "")),
            dst=str(e.get("dst", "")),
            type_=str(e.get("type", "imports")),
        )
        if edge is not None:
            e_up += 1

    stale_paths: list[str] = []
    if prune and seen_paths:
        # `pruned`, not `stale`: reusing the name overwrote the `stale` argument, so a batch
        # with both prune and stale paths fed CodeNode rows to the explicit-stale pass below.
        pruned = db.scalars(
            select(CodeNode).where(
                CodeNode.project_id == project_id,
                CodeNode.path.notin_(seen_paths),
                CodeNode.fresh.is_(True),
            )
        ).all()
        for node in pruned:
            node.fresh = False
            stale_paths.append(node.path)
        drop_imports_from(db, project_id, [n.path for n in pruned], producer=producer)

    if stale:
        explicit = [str(p).strip() for p in stale if str(p).strip()]
        rows = db.scalars(
            select(CodeNode).where(CodeNode.project_id == project_id, CodeNode.path.in_(explicit))
        ).all()
        for node in rows:
            if node.fresh:
                node.fresh = False
            if node.path not in stale_paths:
                stale_paths.append(node.path)
        # A vanished path imports nothing (GRPH-2173), whether or not it was ever described.
        drop_imports_from(db, project_id, explicit, producer=producer)

    advanced = None
    if advance_from:
        db.flush()  # the session does not autoflush: the select must see this batch's nodes
        advanced = advance_pin(db, project_id, advance_from, revision, producer)

    db.commit()
    # Echo the paths touched so the agent can verify the effect without a full
    # get_code_map round-trip (AL-47 — the describe_code verification edge).
    return {
        "nodes_upserted": n_up,
        "edges_upserted": e_up,
        "marked_stale": len(stale_paths),
        "upserted_paths": sorted(seen_paths),
        "stale_paths": sorted(stale_paths),
        # Empty when every kind agreed with its path. Non-empty means "these were stored as
        # something other than what you asked for, and here is which" — the signal the old
        # silent coercion never gave.
        "kind_corrections": sorted(corrected, key=lambda c: c["path"]),
        # Paths where a hash of unknown rule was NOT stored, because the one already there
        # had a known one (GRPH-406). Same contract as `kind_corrections`: empty means every
        # hash was accepted as sent; non-empty means "these were kept as they were, and here
        # is which" — the signal a silent retain would never give. An agent that learns its
        # hashes are being refused can adopt `sha256:<hex>` of rstripped contents; one that
        # is never told cannot.
        "hash_retained": sorted(set(retained)),
        # Paths whose revision/content_hash were kept because the code map producer stamped
        # them and this batch carried no producer marker (GRPH-1845).
        "kept_revision": sorted(set(kept_rev)),
        # Present only when `advance_from` was sent: how many unchanged nodes moved to
        # `revision`. Its absence tells a caller this server cannot advance (GRPH-2177).
        **({} if advanced is None else {"advanced": advanced}),
    }


def _live_nodes(project_id: str):
    """The nodes that say what the file map was built at: fresh, hashed, not a `::` symbol.
    A directory node carries no hash and a symbol is a hand-written annotation (GRPH-1820)."""
    return (CodeNode.project_id == project_id, CodeNode.fresh.is_(True),
            func.coalesce(CodeNode.content_hash, "") != "", ~CodeNode.path.contains("::"))


def advance_pin(db: Session, project_id: str, from_rev: str, to_rev: str, producer: str) -> int:
    """Re-stamp every live node at `from_rev` to `to_rev` (GRPH-2177). `describe_code` refuses
    it without both a target revision and the producer marker: only the code map producer
    moves a pin, and a move to the unknown revision would un-pin the map."""
    rows = db.scalars(select(CodeNode).where(*_live_nodes(project_id),
                                             CodeNode.revision == from_rev)).all()
    for node in rows:
        node.revision = to_rev
        node.producer = producer
    return len(rows)


PIN_PATHS_MAX = 2000


def map_pin(db: Session, project_id: str, paths: list[str] | None = None) -> dict:
    """The map's pinned revision without the map (GRPH-2177), plus the nodes at `paths`.

    `get_code_map limit:0` is the whole graph, about a megabyte for a repo of two thousand
    files, and the hourly refresh read it only to learn one sha and the few nodes its diff
    touches. This answers both: `revision` judged over the live nodes only (as
    `gban code map --since` judges it), `revisions` saying why when it is null, `live_nodes`
    so an empty map is distinguishable, and the nodes at `paths` (at most PIN_PATHS_MAX).
    """
    paths = [str(p).strip() for p in (paths or []) if str(p).strip()]
    if len(paths) > PIN_PATHS_MAX:
        raise ValueError(f"at most {PIN_PATHS_MAX} paths; read get_code_map for more")
    # Grouped on the raw column and folded here: grouping on `coalesce(revision, '')` binds
    # the '' twice, and Postgres then refuses the select list as ungrouped.
    counts: dict[str, int] = {}
    for rev, n in db.execute(
        select(CodeNode.revision, func.count())
        .where(*_live_nodes(project_id)).group_by(CodeNode.revision)
    ).all():
        counts[rev or ""] = counts.get(rev or "", 0) + int(n)
    known = sorted(r for r in counts if r)
    unknown = int(counts.get("", 0))
    nodes = []
    if paths:
        nodes = list(db.scalars(select(CodeNode).where(
            CodeNode.project_id == project_id, CodeNode.path.in_(sorted(set(paths))))
            .order_by(CodeNode.path)).all())
    return {
        "revision": known[0] if len(known) == 1 and not unknown else None,
        "revisions": {"distinct": len(known), "unknown_nodes": unknown,
                      "known": known[:10], "truncated": max(0, len(known) - 10)},
        "live_nodes": sum(int(c) for c in counts.values()),
        "nodes": [node_dict(n) for n in nodes],
    }


# ── read ──────────────────────────────────────────────────────────────────────

def node_dict(node: CodeNode) -> dict:
    return {
        "id": node.id,
        "project_id": node.project_id,
        "path": node.path,
        "kind": node.kind,
        "name": node.name,
        "lang": node.lang,
        "summary": node.summary,
        "content_hash": node.content_hash,
        "fresh": node.fresh,
        "revision": node.revision,
    }


def _edge_dict(edge: CodeEdge) -> dict:
    return {"src": edge.src, "dst": edge.dst, "type": edge.type}


#: Default cap on nodes for a BOUNDED read (GRPH-146, the deferred half of GRPH-55).
#:
#: Argued rather than picked. Measured against this repo's own graph, a described node
#: serialises to roughly 400 bytes — the summary dominates, running 150-450 characters — so
#: 200 nodes is about 20k tokens. That is already larger than the ENTIRE MCP tool manifest,
#: whose ceiling is 13,600. Going higher means one read costs an agent more context than every
#: tool description it holds, combined; going much lower starts hiding the shape of a small
#: project, which is the question this call exists to answer.
#:
#: It bounds the QUERY, not just the payload: GRPH-55's complaint is that the whole graph is
#: loaded, and returning fewer rows after fetching them all would fix the context cost and
#: leave the scan.
DEFAULT_MAP_NODES = 200


def count_nodes(db: Session, project_id: str, kind: str | None = None) -> int:
    """How many nodes the project has, independent of how many are being returned.

    Separate from `list_nodes` because a bounded read must still report the TOTAL. A page
    that reports its own size as the project's size is a small complete map as far as the
    reader can tell, which is worse than refusing to page at all.
    """
    stmt = select(func.count(CodeNode.id)).where(CodeNode.project_id == project_id)
    if kind:
        stmt = stmt.where(CodeNode.kind == kind)
    return db.scalar(stmt) or 0


def list_nodes(db: Session, project_id: str, kind: str | None = None,
               limit: int | None = None, offset: int = 0) -> list[CodeNode]:
    """Nodes, ordered by path. `limit=None` is unbounded — see `get_code_map`.

    Ordering is by `path` and was already, which is what makes paging coherent: an unordered
    LIMIT returns an arbitrary subset that changes between calls, so page 2 could repeat or
    skip rows from page 1 with nothing to indicate it.
    """
    return list(db.scalars(nodes_stmt(project_id, kind=kind, limit=limit, offset=offset)).all())


def node_facts(db: Session, project_id: str) -> list:
    """Every node as a plain row of the columns a verdict reads, in path order (GRPH-3196).

    `list_nodes` builds an ORM object per node with its summary and embedding. A reader that
    asks only which paths exist, how fresh they are and what pinned them needs neither."""
    return list(db.execute(
        select(CodeNode.path, CodeNode.kind, CodeNode.fresh, CodeNode.content_hash,
               CodeNode.revision, CodeNode.producer, CodeNode.updated_at)
        .where(CodeNode.project_id == project_id).order_by(CodeNode.path)
    ).all())


def nodes_stmt(project_id: str, kind: str | None = None,
               limit: int | None = None, offset: int = 0):
    """The node query, built separately so its ORDERING can be asserted.

    Extracted for a reason worth stating. `ORDER BY path` is a correctness guarantee that is
    **not observable through the feature**: `uq_code_node_path` is a unique index on
    (project_id, path), so both engines happen to return path order from an index scan even
    with the clause removed — measured, and the sabotage pass survived because of it.

    That does not make the clause decorative. SQL guarantees no ordering without it, and the
    planner is free to choose another shape as statistics change; the day it does, LIMIT/OFFSET
    starts slicing an unstable sequence and pages silently repeat and skip rows. A guarantee
    resting on today's query plan is not a guarantee. So the property is asserted here, where
    it is reachable, rather than through a walk that passes either way.
    """
    stmt = select(CodeNode).where(CodeNode.project_id == project_id)
    if kind:
        stmt = stmt.where(CodeNode.kind == kind)
    stmt = stmt.order_by(CodeNode.path)
    if offset:
        stmt = stmt.offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    return stmt


def count_edges(db: Session, project_id: str) -> int:
    """Total edges in the project — the denominator for a filtered or paged edge list."""
    return db.scalar(
        select(func.count(CodeEdge.id)).where(CodeEdge.project_id == project_id)
    ) or 0


def list_edges(db: Session, project_id: str, paths: set[str] | None = None) -> list[CodeEdge]:
    """Edges, optionally restricted to those wholly inside `paths`.

    Restricted in SQL rather than in Python once paging exists: filtering afterwards still
    loads every edge in the project, which is half of what GRPH-55 records.
    """
    stmt = select(CodeEdge).where(CodeEdge.project_id == project_id)
    if paths is not None:
        if not paths:
            return []
        stmt = stmt.where(CodeEdge.src.in_(paths), CodeEdge.dst.in_(paths))
    return list(db.scalars(stmt).all())


def get_code_map(db: Session, project_id: str, kind: str | None = None,
                 limit: int | None = None, offset: int = 0) -> dict:
    """The code graph, optionally a page of it (GRPH-146).

    **`limit=None` is unbounded and is the right answer for exactly one caller** — the graph
    view, which draws every node and every edge and cannot draw a page. Every other caller
    should bound, and the MCP tool does by default.

    GRPH-55 records this returning the whole graph as real scaling debt. The cost is not
    abstract: a described node serialises to roughly 400 bytes, so a few hundred of them is
    more context than an agent's entire tool manifest, spent before it has asked anything.

    **A truncated map must never read as a complete one.** `node_count` and `edge_count` stay
    PROJECT TOTALS whatever the page size, `returned_nodes`/`returned_edges` say what came
    back, and `truncated` is the flag a caller can branch on without comparing two numbers.
    Reporting the page size as the count is the version of this that looks like it works: an
    agent reading `node_count: 200` on a 4,000-node project concludes it has the whole shape
    of the codebase and reasons from a twentieth of it.

    `revision` describes THE RETURNED NODES, which is the honest scope for a page and is why
    `truncated` sits beside it — a page can be pinned to one commit while the map is not.
    """
    nodes = list_nodes(db, project_id, kind=kind, limit=limit, offset=offset)
    total_nodes = count_nodes(db, project_id, kind=kind)

    if kind or limit is not None or offset:
        # Edges wholly inside the returned nodes. Without this a page carries edges pointing
        # at nodes it did not include, which reads as a dangling graph rather than a page.
        edges = list_edges(db, project_id, paths={n.path for n in nodes})
    else:
        edges = list_edges(db, project_id)
    total_edges = count_edges(db, project_id)

    return {
        "nodes": [node_dict(n) for n in nodes],
        "edges": [_edge_dict(e) for e in edges],
        # TOTALS, not page sizes. See the docstring — this is the field a truncated map would
        # lie with.
        "node_count": total_nodes,
        "edge_count": total_edges,
        "returned_nodes": len(nodes),
        "returned_edges": len(edges),
        "offset": offset,
        "truncated": offset + len(nodes) < total_nodes,
        **map_revision(nodes),
    }


def map_revision(nodes: list[CodeNode]) -> dict:
    """What commit is this map *pinned* to — and null unless that question has one answer.

    **A map at two revisions has no revision.** The tempting implementation reports the
    newest one, and it is wrong in the one direction that matters: an agent reads
    `revision` to decide whether it may reason from this projection, so an optimistic
    answer defeats the field's entire purpose. Half the nodes described three commits ago
    would be presented as current, and the agent has no way to tell.

    So `revision` is set only when every described node agrees. Otherwise it is None, and
    `revisions` says why — how many distinct ones, and how many nodes never carried one at
    all. That is enough for a caller to decide "re-describe first" without guessing.

    An unknown revision ("") is NOT treated as agreeing with anything. A map of ten nodes
    where nine share a sha and one is unknown is not pinned to that sha: the tenth may have
    been described at any commit, which is exactly the case the field exists to expose.
    """
    seen = {n.revision for n in nodes}
    unknown = sum(1 for n in nodes if not n.revision)
    known = sorted(r for r in seen if r)
    return {
        "revision": known[0] if len(known) == 1 and not unknown else None,
        "revisions": {
            "distinct": len(known),
            "unknown_nodes": unknown,
            # Listed so a caller can act rather than only despair: with the shas in hand it
            # can re-describe the minority instead of the whole tree. Bounded because a
            # neglected map could accumulate one per commit.
            "known": known[:10],
            "truncated": max(0, len(known) - 10),
        },
    }


def _items_touching(db: Session, project_id: str, path: str) -> list[dict]:
    """Work items whose touchpoints relate to `path` — reuses the clustering matcher so
    'code the agent described' and 'work that touches it' agree on what 'related' means."""
    out = []
    for it in items_svc.list_items(db, project_id=project_id):
        if any(_match(path, tp) for tp in (it.touchpoints or [])):
            out.append({"id": it.id, "title": it.title, "status": it.status})
    return out


def neighbors(db: Session, project_id: str, path: str) -> dict:
    """The relations around `path`: outgoing/incoming edges grouped by type, the work items
    whose *touchpoints* touch it (fuzzy/derived), and the items/requests **explicitly linked**
    to it via CodeRef (curated/typed). Returns a structure even for an unknown path
    (node = null) so an agent can still see what points *at* an undescribed file."""
    path = path.strip()
    node = db.scalars(
        select(CodeNode).where(CodeNode.project_id == project_id, CodeNode.path == path)
    ).first()
    edges = list_edges(db, project_id)
    outgoing = [{"dst": e.dst, "type": e.type} for e in edges if e.src == path]
    incoming = [{"src": e.src, "type": e.type} for e in edges if e.dst == path]
    linked = linked_work_for_path(db, project_id, path)
    return {
        "path": path,
        "node": node_dict(node) if node else None,
        "outgoing": outgoing,
        "incoming": incoming,
        "items_touching": _items_touching(db, project_id, path),
        "linked_items": linked["items"],
        "linked_requests": linked["requests"],
    }


# ── item/request ↔ code bridge (CodeRef) ──────────────────────────────────────

def _resolve_ref(db: Session, project_id: str, ref_id: str, ref_type: str | None):
    """Resolve a tracker ref to (ref_type, object). Infers the type from whichever table
    holds the id when ref_type is omitted. Raises if it isn't in this project."""
    ref_id = str(ref_id).strip()
    if ref_type in (None, "item"):
        it = db.get(Item, ref_id)
        if it is not None and it.project_id == project_id:
            return "item", it
        if ref_type == "item":
            raise NotFound(f"unknown item in project: {ref_id}")
    if ref_type in (None, "request"):
        rq = db.get(Request, ref_id)
        if rq is not None and rq.project_id == project_id:
            return "request", rq
        if ref_type == "request":
            raise NotFound(f"unknown request in project: {ref_id}")
    raise NotFound(f"unknown item or request in project: {ref_id}")


def ref_dict(ref: CodeRef) -> dict:
    return {
        "id": ref.id,
        "ref_type": ref.ref_type,
        "ref_id": ref.ref_id,
        "path": ref.path,
        "relation": ref.relation,
    }


def link_code(
    db: Session,
    *,
    project_id: str,
    ref_id: str,
    path: str,
    relation: str = "affects",
    ref_type: str | None = None,
) -> CodeRef:
    """Link a tracker item/request to a code path. Idempotent by the natural key; validates
    the ref exists in the project. The path need not be a described node yet."""
    rtype, _obj = _resolve_ref(db, project_id, ref_id, ref_type)
    if relation not in REF_RELATIONS:
        relation = "references"
    path = path.strip()
    if not path:
        raise ValueError("path is required")
    existing = db.scalars(
        select(CodeRef).where(
            CodeRef.project_id == project_id,
            CodeRef.ref_type == rtype,
            CodeRef.ref_id == ref_id,
            CodeRef.path == path,
            CodeRef.relation == relation,
        )
    ).first()
    if existing is not None:
        return existing
    ref = CodeRef(project_id=project_id, ref_type=rtype, ref_id=ref_id, path=path, relation=relation)
    db.add(ref)
    db.commit()
    db.refresh(ref)
    return ref


def unlink_code(
    db: Session,
    *,
    project_id: str,
    ref_id: str,
    path: str,
    relation: str | None = None,
) -> int:
    """Remove links from a ref to a path. When `relation` is None, removes every relation for
    that (ref, path) pair. Returns the number removed."""
    stmt = select(CodeRef).where(
        CodeRef.project_id == project_id,
        CodeRef.ref_id == str(ref_id).strip(),
        CodeRef.path == path.strip(),
    )
    if relation:
        stmt = stmt.where(CodeRef.relation == relation)
    rows = db.scalars(stmt).all()
    for r in rows:
        db.delete(r)
    db.commit()
    return len(rows)


def linked_work_for_path(db: Session, project_id: str, path: str) -> dict:
    """Items and requests explicitly linked to `path` (both directions of the bridge, code
    side). Titles/status resolved live so the caller gets display-ready rows."""
    refs = db.scalars(
        select(CodeRef).where(CodeRef.project_id == project_id, CodeRef.path == path.strip())
    ).all()
    items, requests = [], []
    for r in refs:
        if r.ref_type == "item":
            it = db.get(Item, r.ref_id)
            if it is not None:
                items.append({"id": it.id, "title": it.title, "status": it.status, "relation": r.relation})
        else:
            rq = db.get(Request, r.ref_id)
            if rq is not None:
                requests.append(
                    {"id": rq.id, "title": rq.title, "type": rq.type, "status": rq.status, "relation": r.relation}
                )
    return {"items": items, "requests": requests}


def code_for_ref(db: Session, project_id: str, ref_id: str, ref_type: str | None = None) -> list[dict]:
    """The code paths an item/request is linked to (the work side of the bridge). Each row
    carries the described node when it exists, else node=null (dangling link)."""
    rtype, _obj = _resolve_ref(db, project_id, ref_id, ref_type)
    refs = db.scalars(
        select(CodeRef).where(
            CodeRef.project_id == project_id,
            CodeRef.ref_type == rtype,
            CodeRef.ref_id == str(ref_id).strip(),
        )
    ).all()
    out = []
    for r in refs:
        node = db.scalars(
            select(CodeNode).where(CodeNode.project_id == project_id, CodeNode.path == r.path)
        ).first()
        out.append({"path": r.path, "relation": r.relation, "node": node_dict(node) if node else None})
    return out


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


def search_code(
    db: Session, query: str, project_id: str, top_k: int = 5
) -> list[tuple[CodeNode, float]]:
    """Semantic search over node summaries, ranked by cosine similarity (best first).
    pgvector `<=>` in prod; Python cosine fallback on SQLite — mirrors search_memory."""
    qvec = get_embedder().embed(query)

    if not settings.is_sqlite:
        sql = text(
            """
            SELECT id, (embedding <=> (:qv)::vector) AS distance
            FROM code_nodes
            WHERE embedding IS NOT NULL AND project_id = :pid
            ORDER BY distance ASC
            LIMIT :k
            """
        )
        rows = db.execute(sql, {"qv": _vector_literal(qvec), "k": top_k, "pid": project_id}).all()
        out: list[tuple[CodeNode, float]] = []
        for row in rows:
            node = db.get(CodeNode, row.id)
            if node is not None:
                out.append((node, 1.0 - float(row.distance)))
        return out

    scored = [
        (n, cosine_similarity(qvec, n.embedding))
        for n in list_nodes(db, project_id)
        if n.embedding is not None
    ]
    scored.sort(key=lambda t: t[1], reverse=True)
    return scored[:top_k]


def search_basis(db: Session, project_id: str) -> str:
    """What a `search_code` answer depends on besides the query (GRPH-3219): the embedding model
    and the project's nodes. Equal strings mean the same query gives the same answer.

    One aggregate statement. Every write that can move an answer moves it: a new, removed,
    re-described or re-embedded node. The sum of the write times is there with the latest one
    because `updated_at` is stamped before the commit: a slow writer can commit a time older
    than a maximum already read, and the maximum alone would not show it.
    """
    embedder = get_embedder()
    kind = type(embedder)
    seconds = (func.extract("epoch", CodeNode.updated_at) if not settings.is_sqlite
               else func.julianday(CodeNode.updated_at) * 86400.0)
    nodes = db.execute(
        select(func.count(), func.count(CodeNode.embedding), func.max(CodeNode.updated_at),
               func.sum(seconds)).where(CodeNode.project_id == project_id)
    ).one()
    return repr((kind.__module__, kind.__qualname__, getattr(embedder, "base_url", ""),
                 getattr(embedder, "model", ""), getattr(embedder, "dim", 0),
                 *(str(v) for v in nodes)))


def export_graph(db: Session, project_id: str) -> dict:
    """Portable dump of the project's code graph (for backup / migration parity)."""
    return get_code_map(db, project_id)


_SYMBOL_INDEX = "graphban_symbol_index"


def _drop_symbol_index(db: Session, project_id: str | None) -> None:
    cache = db.info.get(_SYMBOL_INDEX)
    if cache and project_id:
        cache.pop(project_id, None)


def symbol_index(db: Session, project_id: str | None) -> dict:
    """Which symbol names the code map places, for one project (GRPH-2609).

    Reads `path` and `fresh` only — never the embedding column — plus `owns` edges
    (`file -> file::name`). Cached on the session so one `clusters_for_project` does not
    re-query per item. `describe_code` drops the cache.

    A name is placed only when its file is not stale and the name is in that file's set.
    The set comes from owns edges of a fresh file, and from fresh symbol nodes. A fresh
    symbol node whose file is stale is dropped: the file failed to parse or the map gave
    up on it, and a leftover symbol must not read as a placement. A fresh file with no
    names places nothing — any `file::name` is unplaced. No file node but a fresh symbol
    node does place that name. No graph at all places nothing.
    """
    cache = db.info.setdefault(_SYMBOL_INDEX, {})
    if project_id in cache:
        return cache[project_id]
    fresh_files: set[str] = set()
    stale_files: set[str] = set()
    symbols: dict[str, set[str]] = {}
    symbol_nodes: list[tuple[str, bool]] = []
    if project_id:
        rows = db.execute(
            select(CodeNode.path, CodeNode.fresh).where(CodeNode.project_id == project_id)
        ).all()
        for path, fresh in rows:
            path = (path or "").strip()
            if not path:
                continue
            if "::" in path:
                symbol_nodes.append((path, bool(fresh)))
                continue
            (fresh_files if fresh else stale_files).add(path)
        for path in fresh_files:
            symbols.setdefault(path, set())
        owns = db.execute(
            select(CodeEdge.src, CodeEdge.dst).where(
                CodeEdge.project_id == project_id,
                CodeEdge.type == "owns",
            )
        ).all()
        for src, dst in owns:
            src, dst = (src or "").strip(), (dst or "").strip()
            if src not in fresh_files or src in stale_files:
                continue
            prefix = src + "::"
            if not dst.startswith(prefix):
                continue
            name = dst[len(prefix):]
            if name and "/" not in name and "::" not in name:
                symbols[src].add(name)
        for path, fresh in symbol_nodes:
            if not fresh:
                continue
            file, _, name = path.partition("::")
            file, name = file.strip(), name.strip()
            if not file or not name or "/" in name or "::" in name:
                continue
            if file in stale_files:
                continue
            symbols.setdefault(file, set()).add(name)
    index = {"fresh_files": fresh_files, "stale_files": stale_files, "symbols": symbols}
    if project_id:
        cache[project_id] = index
    return index


def symbol_placed(index: dict | None, file: str, name: str) -> bool:
    """True when the code map places `name` on a file that is not stale."""
    if not index or not file or not name:
        return False
    # Case-fold the lookup too: a stale-cased node and a touchpoint must agree, and a
    # file that is stale under a different case is still that file.
    stale = {p.casefold() for p in index.get("stale_files") or set()}
    if file.casefold() in stale:
        return False
    names = None
    for path, held in (index.get("symbols") or {}).items():
        if path.casefold() == file.casefold():
            names = held
            break
    if names is None:
        return False
    folded = name.casefold()
    return any(n.casefold() == folded for n in names)


def resolve_symbol_areas(areas: list[str] | None, index: dict | None) -> list[str]:
    """Rewrite each unplaceable `file::name` to `file`. Other areas pass through.

    Deduped, order kept. A symbol with no index — no project, no graph — is unplaceable,
    which is the whole file: an unknown must never read as no collision (GRPH-2609).
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in areas or []:
        area = raw
        parts = _symbol_parts(raw or "")
        if parts and not symbol_placed(index, parts[0], parts[1]):
            area = parts[0]
        if area and area not in seen:
            seen.add(area)
            out.append(area)
    return out


def area_matches(area: str, path: str) -> bool:
    """Does a reservation `area` cover the code node at `path`? (PRD-20 D4)

    **Deliberately NOT `clustering._match`, and that is the point.** The divvy and the graph
    want the same vocabulary and the OPPOSITE failure preference. Over-matching is *safe* for
    collision avoidance — you over-block, you never collide — and is a *lie* for presence,
    because it claims an agent is somewhere it is not. `_match`'s third rule treats any two
    paths sharing a parent directory as related, which measured against the live graph turns
    one file area into 25 nodes and `web/src/features/*` into 41. PRD-20 section 5.1 originally
    claimed reusing `_match` meant the two "cannot drift"; that was backwards, and this
    function is the correction.

    Three rules, in order:
      1. exact
      2. glob — the AREA is the pattern (`web/src/features/*`), never the path
      3. directory prefix — an area naming a directory covers everything beneath it

    `::`-aware throughout: a symbol node `items.py::claim_next` is covered by anything that
    covers `items.py`. There are zero symbol nodes on the live graph today (GRPH-382), so this
    is written now rather than discovered as a gap the day the first one appears.
    """
    area = (area or "").strip()
    path = (path or "").strip()
    if not area or not path:
        return False
    if area == path:
        return True

    # A symbol is covered by whatever covers the file it lives in.
    #
    # This deliberately does NOT also require `"::" not in area`. That guard was here first and
    # a sabotage pass proved it guards nothing: an area carrying `::` cannot match the stripped
    # file path under any of the three rules below, so the recursion is already a no-op for it
    # and `a.py::x` still does not cover `a.py::y`. A condition that cannot change an outcome
    # reads as protection and provides none, which is worse than its absence.
    if "::" in path and area_matches(area, path.split("::", 1)[0]):
        return True

    if fnmatch.fnmatch(path, area):
        return True
    return path.startswith(area.rstrip("/") + "/")


class AreaIndex:
    """`area_matches` answered for many areas over one set of paths (GRPH-3196).

    `matching(area)` is exactly `{p for p in paths if area_matches(area, p)}`. The exact and
    directory rules are lookups; only an area that carries a glob is compared with every path.
    """

    def __init__(self, paths) -> None:
        #: What each path is matched as: itself, and for a symbol the file it lives in.
        self._forms: list[tuple[str, str]] = []
        self._exact: dict[str, set[str]] = {}
        self._under: dict[str, set[str]] = {}
        self._answers: dict[str, frozenset[str]] = {}
        for raw in paths:
            path = (raw or "").strip()
            forms = {path}
            if "::" in path:
                forms.add(path.split("::", 1)[0].strip())
            for form in forms - {""}:
                self._forms.append((form, raw))
                self._exact.setdefault(form, set()).add(raw)
                for i, ch in enumerate(form):
                    if ch == "/":
                        self._under.setdefault(form[:i], set()).add(raw)

    def matching(self, area: str) -> frozenset[str]:
        area = (area or "").strip()
        if not area:
            return frozenset()
        if area not in self._answers:
            hit = self._exact.get(area, set()) | self._under.get(area.rstrip("/"), set())
            if any(c in area for c in "*?["):
                glob = re.compile(fnmatch.translate(area)).match
                hit = hit | {raw for form, raw in self._forms if glob(form)}
            self._answers[area] = frozenset(hit)
        return self._answers[area]


def normalise_rule_path(raw: str) -> str:
    """A rule path read the way the rules read it: trimmed, a trailing glob or slash ignored.

    `db/migrations/**` and `db/migrations/` both mean the directory `db/migrations`, as in
    `fleet._hard_paths`. Case is kept: graph paths are case-sensitive, so a count must be too."""
    n = (raw or "").strip().rstrip("/")
    while n.endswith("*") or n.endswith("/"):
        n = n.rstrip("*").rstrip("/")
    return n


def path_counts(db: Session, project_id: str, paths: list[str]) -> dict:
    """How many indexed files each prefix or glob matches (GRPH-1597).

    `indexed` is False when the project has no file nodes at all; every `files` is then None —
    "not indexed" is a distinct answer, never 0, because 0 would say "this path matches nothing"
    about a project whose graph simply was never built. An entry that normalises to nothing
    (`**`) is also None: it names no prefix, so there is no count to give."""
    files = [n.path for n in list_nodes(db, project_id, kind="file")]
    indexed = bool(files)
    out = []
    for raw in paths:
        norm = normalise_rule_path(raw)
        if not indexed or not norm:
            count = None
        else:
            count = sum(1 for f in files if area_matches(norm, f))
        out.append({"path": raw, "normalised": norm, "files": count})
    return {"indexed": indexed, "paths": out}


# ── structural queries (PRD-20 D8) ────────────────────────────────────────────
#
# The three questions a graph exists to answer — which node is load-bearing, which things move
# together, and what connects these two — over data we already hold. Reads only: no new table,
# no background job, no write path.
#
# **Every one of these is deterministic**, and that is a requirement rather than a nicety. The
# layout is hand-written precisely because stability across renders is what lets a person keep
# their place, and a structural overlay that reshuffled underneath it would give that away for
# nothing. So: candidate sets are sorted, ties break on the id, and traversal visits neighbours
# in sorted order. Nothing here consults a random seed or dict insertion order.


def _graph_paths(db: Session, project_id: str, edge_types: list[str] | None):
    """(sorted node ids, filtered edges). Ids include edge endpoints that were never described,
    because an undescribed file that many modules import is exactly the load-bearing node this
    is meant to surface — dropping it would hide the answer."""
    nodes = list_nodes(db, project_id)
    edges = list_edges(db, project_id)
    if edge_types:
        wanted = set(edge_types)
        edges = [e for e in edges if e.type in wanted]
    ids = {n.path for n in nodes}
    for e in edges:
        ids.add(e.src)
        ids.add(e.dst)
    return sorted(ids), edges


def hubs(
    db: Session,
    project_id: str,
    *,
    edge_types: list[str] | None = None,
    limit: int = 10,
) -> list[dict]:
    """Nodes ranked by INBOUND degree — "what would break the most if this changed".

    Inbound rather than total: a file importing forty things is complicated, while a file that
    forty things import is load-bearing, and only the second is the single point of failure the
    question is really asking about. Both counts are returned so a caller can see the
    difference rather than take our word for it.
    """
    ids, edges = _graph_paths(db, project_id, edge_types)
    incoming: dict[str, int] = {p: 0 for p in ids}
    outgoing: dict[str, int] = {p: 0 for p in ids}
    for e in edges:
        if e.dst in incoming:
            incoming[e.dst] += 1
        if e.src in outgoing:
            outgoing[e.src] += 1
    described = {n.path: n for n in list_nodes(db, project_id)}
    ranked = sorted(ids, key=lambda p: (-incoming[p], -outgoing[p], p))
    return [
        {
            "path": p,
            "inbound": incoming[p],
            "outbound": outgoing[p],
            "kind": described[p].kind if p in described else None,
            "described": p in described,
        }
        for p in ranked[: max(0, limit)]
    ]


def components(
    db: Session,
    project_id: str,
    *,
    edge_types: list[str] | None = None,
) -> list[dict]:
    """Connected components — "which things move together".

    **Connected components only. Modularity is deliberately out.** Every practical community
    method (Louvain, Leiden) is stochastic and order-dependent, which contradicts the reason
    this project hand-writes its layout instead of adopting d3-force. Components are O(V+E),
    exactly reproducible, and answer the question adequately at this graph size. If modularity
    is ever wanted it has to arrive with a named algorithm, a fixed seed, and a documented node
    ordering — not as an unqualified "cluster the big one".

    Ordered largest-first with ties broken by the first member, and members sorted. `anchor` is
    the highest-inbound member: the label a collapsed component wears in the galaxy view (D9).
    """
    ids, edges = _graph_paths(db, project_id, edge_types)
    adj: dict[str, list[str]] = {p: [] for p in ids}
    for e in edges:
        if e.src in adj and e.dst in adj and e.src != e.dst:
            adj[e.src].append(e.dst)
            adj[e.dst].append(e.src)
    for p in adj:
        adj[p].sort()

    inbound: dict[str, int] = {p: 0 for p in ids}
    for e in edges:
        if e.dst in inbound:
            inbound[e.dst] += 1

    seen: set[str] = set()
    found: list[list[str]] = []
    for start in ids:  # already sorted, so the walk order is fixed
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        member: list[str] = []
        while stack:
            cur = stack.pop()
            member.append(cur)
            for nb in adj[cur]:
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        found.append(sorted(member))

    found.sort(key=lambda m: (-len(m), m[0]))
    # Anchor ties break on the id so a component's label cannot change between identical reads.
    return [
        {"anchor": sorted(m, key=lambda p: (-inbound[p], p))[0], "size": len(m), "members": m}
        for m in found
    ]


def path(
    db: Session,
    project_id: str,
    a: str,
    b: str,
    *,
    edge_types: list[str] | None = None,
) -> dict:
    """Shortest path between two code paths — "what connects these two".

    **Traversed UNDIRECTED, reported with direction.** Asking what connects two files is a
    reachability question, and answering it directionally would report "not connected" for two
    modules that plainly are, merely because the arrows between them point the wrong way. Each
    hop carries `forward`, so a reader still sees which way the real edge runs.

    Returns `found: False` rather than raising, and distinguishes no-route from an endpoint
    that is not in the graph at all (`missing`). "Nothing connects these" and "you named a file
    I have never heard of" are different answers, and a caller acts differently on each.
    """
    a, b = a.strip(), b.strip()
    ids, edges = _graph_paths(db, project_id, edge_types)
    id_set = set(ids)
    missing = [p for p in (a, b) if p not in id_set]
    if missing:
        return {"a": a, "b": b, "found": False, "missing": missing, "hops": []}
    if a == b:
        return {"a": a, "b": b, "found": True, "missing": [], "hops": []}

    adj: dict[str, list[tuple[str, str, bool]]] = {p: [] for p in ids}
    for e in edges:
        if e.src in adj and e.dst in adj:
            adj[e.src].append((e.dst, e.type, True))
            adj[e.dst].append((e.src, e.type, False))
    for p in adj:
        adj[p].sort()  # deterministic tie-break between equally short routes

    prev: dict[str, tuple[str, str, bool]] = {}
    seen = {a}
    frontier = [a]
    while frontier and b not in seen:
        nxt: list[str] = []
        for cur in frontier:
            for dst, etype, forward in adj[cur]:
                if dst in seen:
                    continue
                seen.add(dst)
                prev[dst] = (cur, etype, forward)
                nxt.append(dst)
        frontier = nxt

    if b not in prev:
        return {"a": a, "b": b, "found": False, "missing": [], "hops": []}

    hops = []
    cur = b
    while cur != a:
        src, etype, forward = prev[cur]
        hops.append({"src": src, "dst": cur, "type": etype, "forward": forward})
        cur = src
    hops.reverse()
    return {"a": a, "b": b, "found": True, "missing": [], "hops": hops}


def touchpoint_health(nodes: list, open_items: list) -> dict:
    """What open work claims, held against the described nodes: the half of `health` that
    needs no edges. `nodes` carry `path` and `fresh`; items carry `key` and `touchpoints`."""
    fresh = {n.path: n.fresh for n in nodes}
    index = AreaIndex(fresh)
    stale_but_claimed: list[dict] = []
    unresolvable: dict[str, dict] = {}
    touched: set[str] = set()
    for it in open_items:
        for tp in (it.touchpoints or []):
            touched.add(tp)
            matched = index.matching(tp)
            if not matched:
                row = unresolvable.setdefault(tp, {
                    "area": tp,
                    "items": [],
                    # The ONLY classification the server can make with certainty. Everything
                    # else — is `vercel env` a missing file or not a path at all? — needs a
                    # checkout, and guessing here would contradict the same decision D4 made.
                    "outside_repo": tp.startswith("../"),
                })
                row["items"].append(it.key)
                continue
            stale = sorted(p for p in matched if not fresh[p])
            if stale:
                stale_but_claimed.append({"area": tp, "item": it.key, "paths": stale})
    return {
        "touched_paths": len(touched),
        "touched_resolved": sum(1 for tp in touched if index.matching(tp)),
        "stale_but_claimed": stale_but_claimed,
        "unresolvable": list(unresolvable.values()),
    }


def health(db: Session, project_id: str, *, limit: int = 40) -> dict:
    """Is the code graph still TRUE? (GRPH-404)

    A read, not a sweep, and deliberately so: the live graph currently has zero stale nodes, so
    a periodic job would report nothing on a schedule. What was actually missing is that none of
    this was visible without running a script by hand — coverage moved 30% -> 48% during the
    PRD-20 walk and only because someone measured it, and one item had pointed at a file that
    does not exist for an unknown length of time.

    **Bounded by what the server can KNOW.** There is no checkout here, so it cannot tell a
    deleted file from one nobody described — which is exactly why `describe_code`'s caller is
    the source of truth and why `mark_paths_stale` exists as the caller-driven signal (AL-139,
    PRD-5). This reports internal inconsistency only, and never infers that a file is gone.

    **Retires nothing.** Output is a prompt for a human, the rule GRPH-343 settled for rules and
    which transfers unchanged: deleting a node because a heuristic thinks a file vanished costs
    more than the mess it tidies.

    **`described == 0` is its own answer.** "Nothing is stale" and "no describe pass has ever
    run, so nothing COULD be stale" must not print the same — the absence rule AGENTS.md names
    and that PRD-20 D4's `off_map` already implements for presence.
    """
    nodes = node_facts(db, project_id)
    edges = db.execute(
        select(CodeEdge.src, CodeEdge.dst).where(CodeEdge.project_id == project_id)).all()

    degree: dict[str, int] = {n.path: 0 for n in nodes}
    for e in edges:
        if e.src in degree:
            degree[e.src] += 1
        if e.dst in degree:
            degree[e.dst] += 1

    open_items = items_svc.list_items(db, project_id=project_id, open_only=True)
    claims = touchpoint_health(nodes, open_items)
    stale_but_claimed = claims["stale_but_claimed"]
    unresolvable = claims["unresolvable"]

    orphans = sorted(p for p, d in degree.items() if d == 0)

    return {
        "described": len(nodes),
        "edges": len(edges),
        # The distinguishing field. False means nothing below is evidence of anything.
        "ever_described": len(nodes) > 0,
        "kinds": {k: sum(1 for n in nodes if n.kind == k) for k in NODE_KINDS},
        "touched_paths": claims["touched_paths"],
        "touched_resolved": claims["touched_resolved"],
        "open_items": len(open_items),
        "stale_but_claimed": stale_but_claimed[:limit],
        "unresolvable": unresolvable[:limit],
        "orphans": orphans[:limit],
        "truncated": max(
            len(stale_but_claimed), len(unresolvable), len(orphans)
        ) > limit,
    }


def analysis(
    db: Session,
    project_id: str,
    *,
    edge_types: list[str] | None = None,
    limit: int = 10,
    a: str | None = None,
    b: str | None = None,
) -> dict:
    """The three structural answers in one read, for the graph view's overlay panel."""
    return {
        "hubs": hubs(db, project_id, edge_types=edge_types, limit=limit),
        "components": components(db, project_id, edge_types=edge_types),
        "path": path(db, project_id, a, b, edge_types=edge_types) if a and b else None,
    }
