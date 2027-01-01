"""Two-way sync between PRDs and markdown files (AL-01).

Backend-agnostic sync engine + a filesystem backend. Point the sync directory at a Google
Drive Desktop folder and PRDs reach Drive with no OAuth. Another store implements the same
port, `app.spec_store.SpecStore`.

Conflict-safe: a per-PRD last-synced hash (SyncState) lets us tell which side changed. If
both changed since the last sync, we flag a conflict rather than clobbering either.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from sqlalchemy.orm import Session

from app import tagging
from app.models import SyncState, utcnow
from app.services import prds as prd_svc
from app.spec_store import LocalFolderStore, SpecStore, StoreError, Unreadable, content_hash

PRDS_SUBDIR = "PRDs"


# ---- The storage port + the local-folder adapter ----
#
# `SpecStore` (app.spec_store) replaced `SyncBackend` (GRPH-3015): list / get / put / delete
# by path, and `list` never carries a body. The sync engine reads a folder through
# `read_folder`, which gets each body by path.

SyncBackend = SpecStore  # the old name, kept for imports; there is one port


class LocalFolderBackend(LocalFolderStore):
    """The local-folder adapter plus the box's blob directory.

    Content-addressed blobs (GRPH-1276): the key is the sha256 of the bytes, so a second put
    of the same bytes is the same object. The blob directory (GRPH-1320) is a second local
    store; unset keeps the historical `<root>/blobs`.
    """

    def __init__(self, root: str | os.PathLike, blob_root: str | os.PathLike | None = None):
        super().__init__(root)
        self.blob_root = Path(blob_root) if blob_root else self.root / "blobs"
        self._blobs = LocalFolderStore(self.blob_root)

    @staticmethod
    def _blob_path(key: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError(f"not a sha256 key: {key!r}")
        return f"{key[:2]}/{key}"

    def put_bytes(self, key: str, data: bytes) -> None:
        path = self._blob_path(key)
        if (self.blob_root / path).exists():
            return  # immutable: the same hash is the same bytes
        self._blobs.put(path, data)

    def get_bytes(self, key: str) -> bytes | None:
        """The bytes, `None` when the object is absent from this store; `Unreadable` raises."""
        return self._blobs.get(self._blob_path(key))


def read_folder(store: SpecStore, subdir: str, known: dict[str, str] | None = None) -> list[dict]:
    """`[{"name", "content", "hash"}]` for each `*.md` directly in `subdir`, through the port.

    `known` maps a path to the object hash recorded at the last sync (GRPH-3017). An object
    whose listed hash is that one is not read: it comes back `unchanged` with no `content`.
    Every other body is read with `get`.

    A file the store cannot read (permissions, a corrupt or non-UTF-8 file) is a read failure on
    that file, never an empty body: `content` None plus the reason. A file listed and gone by the
    time it is read is left out, as if listed a moment later.
    """
    known = known or {}
    out = []
    prefix = f"{subdir}/"
    for obj in store.list(prefix):
        name = obj["path"][len(prefix):]
        if "/" in name or not name.endswith(".md"):
            continue
        if obj.get("error"):
            out.append({"name": name, "content": None, "error": obj["error"], "hash": None})
            continue
        h = obj.get("hash")
        if h and known.get(obj["path"]) == h:
            out.append({"name": name, "content": None, "hash": h, "unchanged": True})
            continue
        try:
            data = store.get(obj["path"])
        except Unreadable as e:
            out.append({"name": name, "content": None, "error": str(e), "hash": h})
            continue
        if data is None:
            continue
        try:
            out.append({"name": name, "content": data.decode("utf-8"),
                        "hash": content_hash(data)})
        except UnicodeDecodeError as e:
            out.append({"name": name, "content": None, "error": _read_error(e), "hash": h})
    return out


def sync_states(db: Session, project_id: str) -> dict[str, SyncState]:
    """`{prd id: SyncState}` for this project. Never looked up by PRD id alone: another
    project on the box can hold the same id (GRPH-3149)."""
    return {s.prd_id: s for s in
            db.query(SyncState).filter(SyncState.project_id == project_id).all()}


def known_hashes(states) -> dict[str, str]:
    """`{path: object_hash}` from sync-state rows, for `read_folder(known=...)`."""
    return {f"{PRDS_SUBDIR}/{st.file_name}": st.object_hash
            for st in states if st.file_name and st.object_hash}


def split_files(files: list[dict], states: dict, prds) -> tuple[dict, list, dict]:
    """(by PRD id, unmatched, unreadable by name) for a `read_folder` result.

    An `unchanged` file belongs to the PRD whose sync state names it; a read file to the PRD
    its front matter names; a file with no id is unmatched. When a PRD has more than one file
    and one of them is named by a retired key, `_pick_file` says which one is the PRD's.
    """
    by_name = {st.file_name: pid for pid, st in states.items() if st.file_name}
    groups: dict[str, list[dict]] = {}
    unmatched: list[dict] = []
    unreadable: dict[str, dict] = {}
    for f in files:
        if f.get("unchanged"):
            pid = by_name.get(f["name"])
            if pid:
                groups.setdefault(pid, []).append(f)
            continue
        if f.get("content") is None:
            unreadable[f["name"]] = f
            continue
        fid = parse_front_matter_id(f["content"])
        (groups.setdefault(fid, []).append(f) if fid else unmatched.append(f))
    by_id = {pid: group[-1] for pid, group in groups.items()}
    for prd in prds:
        group = groups.get(prd.id, ())
        if len(group) > 1 and any(is_retired_name(prd, f["name"]) for f in group):
            by_id[prd.id] = _pick_file(prd, states.get(prd.id), group)
    return by_id, unmatched, unreadable


def _body_hash(f: dict, st) -> str:
    """The hash of a file's body. An `unchanged` object is the one recorded at the last sync,
    so its body hash is the recorded one too (GRPH-3017)."""
    return st.last_hash if f.get("unchanged") else _hash(strip_front_matter(f["content"]))


def _pick_file(prd, st, group: list[dict]) -> dict:
    """The one file of `group` that is this PRD's, when a file under a retired key is among
    them (GRPH-3153): a run that stopped between writing the new name and deleting the old one,
    or a folder where the old file came back.

    The file under the current key wins, then the one the last sync recorded. Every other file
    under a retired key is a `leftover`, to delete, when its body is the ledger's or the last
    synced one. A leftover that says anything else holds text nobody has taken in: it is
    returned instead, marked `rival`, and `classify` makes it a conflict.
    """
    recorded = st.file_name if st else ""
    main = max(group, key=lambda f: (_name_key(f["name"]) == prd.key, f["name"] == recorded))
    known = {_hash(prd.body)} | ({st.last_hash} if st else set())
    leftovers = []
    for f in group:
        if f is main or not is_retired_name(prd, f["name"]):
            continue
        if _body_hash(f, st) not in known:
            return {**f, "rival": True}
        leftovers.append(f)
    return {**main, "leftovers": leftovers}


def _read_error(e: Exception) -> str:
    if isinstance(e, UnicodeDecodeError):
        return "not valid UTF-8 text (corrupt or binary file)"
    return f"{type(e).__name__}: {getattr(e, 'strerror', None) or e}"


# ---- Front-matter helpers ----

_FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _hash(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


def parse_front_matter_id(content: str) -> str | None:
    m = _FM_RE.match(content)
    if not m:
        return None
    fm = m.group(1)
    # Quoted since GRPH-3152; a file written by the earlier format carries the id bare.
    idm = re.search(r"""^graphban_id:[ \t]*(?:"([^"\n]*)"|'([^'\n]*)'|(\S+))""", fm, re.MULTILINE)
    if not idm:
        return None
    return next(g for g in idm.groups() if g is not None) or None


def _yaml_str(value) -> str:
    """A value as a YAML double-quoted scalar. A JSON string is one (YAML 1.2 is a superset of
    JSON), so a colon, quote, hash, leading dash or non-ASCII title reads back exactly."""
    return json.dumps("" if value is None else str(value), ensure_ascii=False)


def strip_front_matter(content: str) -> str:
    return _FM_RE.sub("", content, count=1).lstrip("\n")


def extract_title(body: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def render(prd) -> str:
    """PRD → file content with a Graphban front-matter block. `graphban_id` is the stored id,
    which a sync matches on; `key` is the key the app shows, and is never read back."""
    fm = (
        "---\n"
        f"graphban_id: {_yaml_str(prd.id)}\n"
        f"key: {_yaml_str(prd.key)}\n"
        f"title: {_yaml_str(prd.title)}\n"
        f"status: {_yaml_str(prd.status)}\n"
        f"version: {_yaml_str(prd.version)}\n"
        "---\n"
    )
    return fm + prd.body


def _safe_name(prd) -> str:
    """The name a sync gives a PRD's file: the key the app shows, then the title (GRPH-3153)."""
    safe = re.sub(r"[^\w \-]", "", prd.title).strip()[:60] or prd.key
    return f"{prd.key} — {safe}.md"


def _name_key(name: str) -> str:
    """What stands before the ` — ` in a file name a sync wrote; "" for any other name."""
    head, sep, _ = name.partition(" — ")
    return head if sep else ""


def is_retired_name(prd, name: str) -> bool:
    """Whether `name`, a file of `prd`, was given by a sync under a key the PRD no longer
    shows: its stored id, a key from before the project's tag changed, or a pre-tag `PRD-n`.
    A name a person chose is not one."""
    head = _name_key(name)
    if not head or head == prd.key:
        return False
    m = tagging.KEY_RE.match(head)
    return (head == prd.id or bool(m and m.group(2) == "P")
            or bool(re.fullmatch(r"PRD-\d+", head)))


def _unreadable_name(prd, st, unreadable_names) -> str | None:
    """The name of this PRD's own file when it is among the unreadable ones. Nothing but the
    name is known of such a file, so it is the recorded one, or one a sync gave this PRD."""
    recorded = st.file_name if st else ""
    if recorded and recorded in unreadable_names:
        return recorded
    for name in sorted(unreadable_names):
        head = _name_key(name)
        m = tagging.KEY_RE.match(head)
        if head in (prd.id, prd.key) or (m and m.group(2) == "P"
                                         and int(m.group(3)) == prd.number):
            return name
    return None


def _names(prd, st, f: dict | None, present: set[str]) -> tuple[str, str]:
    """(the name the PRD's file has, the name it is to have). They differ only when the first
    is a retired one and nothing else in the folder holds the second."""
    recorded = st.file_name if st else ""
    if f is None:
        here = recorded or _safe_name(prd)
    elif recorded in present and not is_retired_name(prd, recorded):
        here = recorded
    else:
        here = f["name"]  # also the file a person renamed since the last sync
    if is_retired_name(prd, here) and _safe_name(prd) not in present:
        return here, _safe_name(prd)
    return here, here


# ---- The sync engine ----

#: What a sync does with one PRD, decided from the ledger body, the last-synced hash and the
#: file. `sync` acts on it; `sync_storage.status` reads it without acting (GRPH-1320).
ACTIONS = ("read_failed", "export_new", "adopt", "converged", "conflict", "import_file",
           "export_ledger", "in_sync")


def classify(prd, st, f: dict | None, *, unreadable_names: set[str] = frozenset()
             ) -> tuple[str, str, str | None]:
    """(action, ledger_hash, file_hash) for one PRD. Pure: reads nothing, writes nothing."""
    db_hash = _hash(prd.body)
    if f is None:
        failed = _unreadable_name(prd, st, unreadable_names)
        return ("read_failed" if failed else "export_new"), db_hash, None
    file_hash = _body_hash(f, st)
    if f.get("rival"):
        return "conflict", db_hash, file_hash  # a second file with its own text (GRPH-3153)
    last = st.last_hash if st else None
    if last is None:
        # First time we see this file for this PRD: adopt if identical, else flag.
        return ("adopt" if file_hash == db_hash else "conflict"), db_hash, file_hash
    db_changed = db_hash != last
    file_changed = file_hash != last
    if db_changed and file_changed:
        # Both moved: never clobber either side.
        return ("converged" if file_hash == db_hash else "conflict"), db_hash, file_hash
    if file_changed:
        if prd.status not in ("draft", "review") or prd.pending_rebaseline:
            # Drive is an export and draft-import channel, not the baseline.
            return "conflict", db_hash, file_hash
        return "import_file", db_hash, file_hash
    if db_changed:
        return "export_ledger", db_hash, file_hash
    if f.get("hash") and f["hash"] != content_hash(render(prd).encode("utf-8")):
        # Neither body moved, but the file is not this PRD's rendering: its status, version or
        # title is an old one (GRPH-3151). The object hash says so without reading the file. The
        # front matter is the ledger's and is never imported, so the file is written again.
        return "export_ledger", db_hash, file_hash
    return "in_sync", db_hash, file_hash


MANIFEST = "manifest.json"
PREAMBLE_FILE = "preamble.md"
REFERENCES_SUBDIR = "references"
CONTRACTS_SUBDIR = "contracts"
SPECS_SUBDIR = "specs"
SPEC_STATES = ("approved", "live", "superseded")


def _file_title(title: str) -> str:
    """A title as one path segment: no separator, no leading dot, nothing a store refuses."""
    safe = re.sub(r"[^\w \-.,()&+]", "", title or "").strip().lstrip(".").strip()
    return safe[:120]


def documents_to_store(db: Session, project_id: str) -> list[tuple]:
    """(Document, path) for every non-PRD document this project keeps in its store.

    `preamble.md` is the governing preamble; `references/<title>.md` the newest version of each
    reference document; `contracts/<link id>.md` the governing contract of each live link this
    project owns (it is the link's `to` side). A contract on a link this project only reaches
    is the other project's, and is not written here.
    """
    from sqlalchemy import select

    from app.models import Document, ProjectLink
    from app.services import documents as doc_svc

    out: list[tuple] = []
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id,
        Document.kind.in_(("preamble", doc_svc.REFERENCE, doc_svc.CONTRACT,
                           doc_svc.SYSTEM_SPEC)),
    ).order_by(Document.version, Document.id)))
    preamble = [r for r in rows if r.kind == "preamble" and r.governing
                and r.set_id == "" and r.screen == ""]
    if preamble:
        out.append((preamble[-1], PREAMBLE_FILE))
    latest: dict = {}
    for r in rows:
        if r.kind == doc_svc.REFERENCE and r.set_id == "":
            latest[r.title] = r  # ordered by version: the last one is the newest
    used: set[str] = set()
    for title in sorted(latest):
        doc = latest[title]
        name = _file_title(title) or doc.id
        if name.lower() in used:
            name = f"{name} ({doc.id})"  # two titles that read the same on disk stay apart
        used.add(name.lower())
        out.append((doc, f"{REFERENCES_SUBDIR}/{name}.md"))
    owned = {link.id for link in db.scalars(select(ProjectLink).where(
        ProjectLink.to_project_id == project_id, ProjectLink.removed_at.is_(None), ProjectLink.consent == "live"))}
    for r in rows:
        if r.kind == doc_svc.CONTRACT and r.governing and r.set_id in owned:
            out.append((r, f"{CONTRACTS_SUBDIR}/{r.set_id}.md"))
    # Spec files (GRPH-3281, P156): every approved version, and the live one again as
    # `live.md`. A draft or an idea is never written.
    for r in rows:
        if r.kind == doc_svc.SYSTEM_SPEC and r.status == doc_svc.LOCKED and r.slug:
            out.append((r, f"{SPECS_SUBDIR}/{r.slug}/{doc_svc.spec_label(r)}.md"))
            if r.spec_state == "live":
                out.append((r, f"{SPECS_SUBDIR}/{r.slug}/live.md"))
    return out


STORE_CHANGED = "changed in the store, not imported"


def render_document(doc, state: str | None = None) -> str:
    """An export-only document as a stored file: front matter naming its id, kind and version,
    then the body. Nothing in this block is ever read back into the ledger.

    A spec version starts with its slug, version, state, base and the PRD that produced it
    (GRPH-3281). `state` overrides the row's state, so an older file of the same version can
    be recognised after it went from approved to live or superseded."""
    from app.services import documents as doc_svc

    if doc.kind == doc_svc.SYSTEM_SPEC:
        return ("---\n"
                f"graphban_id: {doc.id}\n"
                f"kind: {doc.kind}\n"
                f"slug: {doc.slug}\n"
                f"version: {doc_svc.spec_label(doc)}\n"
                f"state: {state or doc.spec_state or 'approved'}\n"
                f"base: {_yaml_str(doc.spec_base or '')}\n"
                f"prd: {_yaml_str(doc.prd_id or '')}\n"
                "---\n") + doc_svc.body_text(doc)
    return ("---\n"
            f"graphban_id: {doc.id}\n"
            f"kind: {doc.kind}\n"
            f"version: {doc.version}\n"
            "---\n") + doc_svc.body_text(doc)


def _ours(db: Session, project_id: str, doc, text: str) -> bool:
    """Whether `text` is a file this box wrote for `doc`'s document: it hashes to the rendering
    of the row its front matter names, or of an earlier version of the same document. A file
    written before front matter (GRPH-3021) matches the bare body of one of those rows."""
    from sqlalchemy import select

    from app.models import Document
    from app.services import documents as doc_svc

    have = content_hash(text.encode("utf-8"))
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == doc.kind,
        Document.set_id == doc.set_id, Document.screen == doc.screen)))
    if doc.kind == doc_svc.SYSTEM_SPEC:
        rows = [r for r in rows if r.slug == doc.slug]
    if doc.kind == doc_svc.REFERENCE:
        rows = [r for r in rows if r.title == doc.title]
    named = parse_front_matter_id(text)
    if named:
        rows = [r for r in rows if r.id == named]
    for r in rows:
        states = SPEC_STATES if r.kind == doc_svc.SYSTEM_SPEC else (None,)
        if any(have == content_hash(render_document(r, st).encode("utf-8")) for st in states):
            return True
        if not named and have == content_hash(doc_svc.body_text(r).encode("utf-8")):
            return True
    return False


def _list_prefix(path: str) -> str:
    """The prefix `document_plan` lists `path` under: its directory, or the path itself for a
    file at the store's root."""
    return path.rsplit("/", 1)[0] + "/" if "/" in path else path


def _listed(store: SpecStore, paths: list[str]) -> dict[str, dict[str, dict]]:
    """`{prefix: {path: object}}`, one listing per prefix the paths fall under. A prefix whose
    listing failed is left out, so its bodies are read with `get`."""
    out: dict[str, dict[str, dict]] = {}
    for prefix in sorted({_list_prefix(p) for p in paths}):
        try:
            out[prefix] = {o["path"]: o for o in store.list(prefix)}
        except (StoreError, OSError):
            continue
    return out


def document_plan(db: Session, project_id: str, store: SpecStore) -> list[dict]:
    """One entry per export-only document: `{doc, path, data, state, file_hash, error}`.

    `state` is `absent` (nothing at the path), `in_sync` (the file is this row's rendering),
    `behind` (the file is one this box wrote for an older row: safe to overwrite), or
    `changed` (the file no longer hashes to any ledger row: a person edited it in the store).
    A changed file is never imported, and is not overwritten unless a person exports it again.
    A file the store cannot read is `changed` too, with the reason: it is not written over.

    A body is read only for an object whose listed hash is not this row's rendering
    (GRPH-3154): an object listed with that hash is `in_sync` without a `get`. A path the
    listing does not hold is still asked for with `get`, because a listing can leave out a
    file that is there: one a person renamed to another case in a case-insensitive folder,
    or one in a directory the store cannot read. That costs one `get` for each unlisted path,
    normally a first export. When a listing fails, each body is read as well.
    """
    out = []
    docs = documents_to_store(db, project_id)
    listed = _listed(store, [path for _, path in docs])
    for doc, path in docs:
        data = render_document(doc).encode("utf-8")
        entry = {"doc": doc, "path": path, "data": data, "state": "absent",
                 "file_hash": None, "error": ""}
        prefix = _list_prefix(path)
        if prefix in listed:
            obj = listed[prefix].get(path)
            if obj and not obj.get("error") and obj.get("hash") == content_hash(data):
                entry.update(state="in_sync", file_hash=obj["hash"])
                out.append(entry)
                continue
        try:
            got = store.get(path)
        except Unreadable as e:
            entry.update(state="changed", error=str(e))
            out.append(entry)
            continue
        if got is not None:
            entry["file_hash"] = content_hash(got)
            try:
                text = got.decode("utf-8")
            except UnicodeDecodeError as e:
                entry.update(state="changed", error=_read_error(e))
                out.append(entry)
                continue
            if entry["file_hash"] == content_hash(data):
                entry["state"] = "in_sync"
            elif _ours(db, project_id, doc, text):
                entry["state"] = "behind"
            else:
                entry["state"] = "changed"
        out.append(entry)
    return out


def store_changed_entry(e: dict) -> dict:
    doc = e["doc"]
    return {"path": e["path"], "id": doc.id, "kind": doc.kind, "title": doc.title,
            "version": doc.version, "ledger_hash": content_hash(e["data"]),
            "file_hash": e["file_hash"], "error": e["error"], "state": STORE_CHANGED}


class _StoreFailed(Exception):
    """A `put` or `delete` the store refused. It ends the run."""


def render_manifest(entries: list[dict]) -> bytes:
    """The manifest, rendered from the ledger only: one entry per document in the store."""
    import json

    docs = sorted(entries, key=lambda e: e["path"])
    return (json.dumps({"documents": docs}, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sync(db: Session, project_id: str, root_dir: str | os.PathLike | None = None,
         backend: SpecStore | None = None, export: set[str] | frozenset = frozenset()) -> dict:
    """One sync run against `backend` (the configured adapter, rooted at the project; a local
    folder at `root_dir` when none is passed).

    A body is read only for an object whose hash differs from the one recorded at the last
    sync. A PRD file whose body matches but whose front matter is behind the ledger (status,
    version, title) is written again, and is in `updated_file` (GRPH-3151).

    Writes come first and each object is written on its own: when a `put` fails the run stops,
    keeps what it wrote, writes no manifest, changes no ledger row, and is reported
    `export_status: failed` with `written` (GRPH-3017). The manifest is rendered from the
    ledger and written whole, last; an existing one is never read.

    Everything outside `PRDs/` is export-only (GRPH-3022). A file there that no longer hashes
    to a ledger row is reported in `store_changed` and left as it is: it is not imported, and
    it is written over only when its path is in `export` (a person chose to export again).

    A file named by a key the PRD no longer shows is moved to the current one (GRPH-3153): its
    edit is taken in first, the new file is written and recorded, then the old one is deleted.
    A PRD in conflict keeps its file, name included, until the conflict is settled.
    """
    if backend is None:
        if root_dir is None:
            raise ValueError("sync needs a backend or a root_dir")
        backend = LocalFolderBackend(root_dir)
    report = {"exported": [], "imported": [], "updated_db": [], "updated_file": [], "conflicts": [], "in_sync": 0,
              "conflict_details": [], "export_status": "ok", "read_failures": [], "written": 0,
              "error": "", "store_changed": []}

    prds = prd_svc.list_prds(db, project_id=project_id)
    states = sync_states(db, project_id)
    files = read_folder(backend, PRDS_SUBDIR, known=known_hashes(states.values()))
    present = {f"{PRDS_SUBDIR}/{f['name']}" for f in files}
    names = {f["name"] for f in files}
    files_by_id, unmatched, unreadable = split_files(files, states, prds)
    for f in unreadable.values():
        # Not a conflict and not an import: nothing is known about the file but its name.
        report["read_failures"].append({
            "file_name": f["name"], "path": f"{PRDS_SUBDIR}/{f['name']}",
            "error": f.get("error") or "unreadable", "prd_id": None})

    def save_state(prd_id: str, name: str, h: str, object_hash: str | None) -> None:
        st = states.get(prd_id) or SyncState(project_id=project_id, prd_id=prd_id)
        st.file_name, st.last_hash, st.updated_at = name, h, utcnow()
        st.object_hash = object_hash or ""
        db.add(st)
        states[prd_id] = st

    def put(path: str, data: bytes) -> str:
        try:
            h = backend.put(path, data)
        except Exception as e:  # noqa: BLE001 — any store failure stops the run
            report["export_status"] = "failed"
            report["error"] = f"put {path}: {type(e).__name__}: {e}"[:400]
            raise _StoreFailed() from e
        report["written"] += 1
        present.add(path)
        return h

    def remove(f: dict) -> None:
        """Delete the file at a retired name, unless it changed since this run read it: then
        it stays, and the next run reads what it says."""
        path = f"{PRDS_SUBDIR}/{f['name']}"
        try:
            data = backend.get(path)
            if data is not None and content_hash(data) != f["hash"]:
                return
            backend.delete(path)
        except Exception as e:  # noqa: BLE001 — any store failure stops the run
            report["export_status"] = "failed"
            report["error"] = f"delete {path}: {type(e).__name__}: {e}"[:400]
            raise _StoreFailed() from e
        present.discard(path)

    def conflict(prd, f: dict, db_hash: str, file_hash: str) -> None:
        # `conflicts` stays the PRD id list the web reads; the detail carries hashes, name,
        # size and path only: the file is already at that path and the ledger body is
        # get_prd, so neither body is carried.
        report["conflicts"].append(prd.id)
        report["conflict_details"].append({
            "prd_id": prd.id, "status": prd.status, "ledger_hash": db_hash, "file_hash": file_hash,
            "file_name": f["name"], "byte_length": len(f["content"].encode("utf-8")),
            "path": f"{PRDS_SUBDIR}/{f['name']}"})

    plan = []
    for prd in prds:
        st = states.get(prd.id)
        f = files_by_id.get(prd.id)
        here, name = _names(prd, st, f, names)
        action, db_hash, file_hash = classify(prd, st, f, unreadable_names=set(unreadable))
        plan.append((prd, f, here, name, action, db_hash, file_hash))

    # 1. Writes: export each PRD whose file is missing or behind the ledger. A failed put
    #    stops the run before any ledger row changes.
    try:
        for prd, f, here, name, action, db_hash, file_hash in plan:
            if action in ("export_new", "export_ledger"):
                h = put(f"{PRDS_SUBDIR}/{name}", render(prd).encode("utf-8"))
                save_state(prd.id, name, db_hash, h)
                report["exported" if action == "export_new" else "updated_file"].append(prd.id)
    except _StoreFailed:
        db.rollback()
        return report

    # 2. Reconcile the rest: nothing here writes to the store.
    for prd, f, here, name, action, db_hash, file_hash in plan:
        if action == "read_failed":
            # This PRD's own file is there but unreadable: do not export over it, and do not
            # read it as a blank body. The ledger row is untouched.
            failed = _unreadable_name(prd, states.get(prd.id), unreadable)
            for rf in report["read_failures"]:
                if rf["file_name"] == failed:
                    rf["prd_id"] = prd.id
        elif action in ("adopt", "converged"):
            save_state(prd.id, f["name"], db_hash, f.get("hash"))
            report["in_sync"] += 1
        elif action == "conflict":
            conflict(prd, f, db_hash, file_hash)
        elif action == "import_file":
            # A person edited the Drive file: that mirrors a source held elsewhere, so on an
            # approved PRD it lands as measured drift, not as a refused edit (GRPH-2010).
            # `row`: the id alone names no PRD when another project holds it too (GRPH-3149).
            prd_svc.update_prd(db, prd.id, row=prd, body=strip_front_matter(f["content"]),
                               outside_baseline=True)
            prd_svc.create_version(db, prd.id, row=prd,
                                   note="Body came from the Drive folder (file edit).")
            save_state(prd.id, f["name"], file_hash, f.get("hash"))
            report["updated_db"].append(prd.id)
        elif action == "in_sync":
            st = states[prd.id]
            if f.get("hash") and (st.object_hash != f["hash"] or st.file_name != here):
                # Read this run (no recorded hash yet): record it so the next run does not.
                save_state(prd.id, here, st.last_hash, f["hash"])
            report["in_sync"] += 1

    entries = {prd.id: prd for prd in prds}
    try:
        # 3. Move each file off a retired name. The new file is written and its state is
        #    committed before any old one is deleted, so a run that stops in between leaves
        #    two files and `_pick_file` settles them on the next run.
        old_files = []
        for prd, f, here, name, action, _db_hash, _file_hash in plan:
            if f is None:
                continue
            old_files.extend(f.get("leftovers", ()))
            if name == here or action == "conflict":
                continue
            if action != "export_ledger":  # step 1 wrote that one under its new name
                h = put(f"{PRDS_SUBDIR}/{name}", render(prd).encode("utf-8"))
                save_state(prd.id, name, _hash(prd.body), h)
                report["updated_file"].append(prd.id)
            old_files.append(f)
        if old_files:
            db.commit()
            for f in old_files:
                remove(f)

        # 4. Unmatched files -> new PRDs (import). Write the id back into the same file.
        for f in unmatched:
            body = strip_front_matter(f["content"])
            title = extract_title(body) or f["name"].rsplit(".", 1)[0]
            prd = prd_svc.create_prd(db, title=title, project_id=project_id, body=body)
            entries[prd.id] = prd
            report["imported"].append(prd.id)
            h = put(f"{PRDS_SUBDIR}/{f['name']}", render(prd).encode("utf-8"))
            save_state(prd.id, f["name"], _hash(body), h)

        # 5. The other document kinds, export-only (GRPH-3021): the governing preamble, the
        #    newest version of each reference document, and each contract this project owns.
        #    A file a person edited in the store is reported, not imported and not written
        #    over, until a person exports that path again (GRPH-3022).
        exported_docs = []
        for e in document_plan(db, project_id, backend):
            doc, path = e["doc"], e["path"]
            if e["state"] == "changed" and path not in export:
                report["store_changed"].append(store_changed_entry(e))
            elif e["state"] != "in_sync":  # an object that is already this rendering is not rewritten
                put(path, e["data"])
            exported_docs.append({"id": doc.id, "kind": doc.kind, "title": doc.title,
                                  "version": doc.version, "content_hash": doc.content_hash,
                                  "path": path})

        # 6. The manifest, last, so it never lists an object the store does not hold.
        listed = list(exported_docs)
        for pid, prd in entries.items():
            st = states.get(pid)
            path = f"{PRDS_SUBDIR}/{st.file_name}" if st and st.file_name else None
            if path not in present:
                f = files_by_id.get(pid)
                path = f"{PRDS_SUBDIR}/{f['name']}" if f else None
            if path and path in present:
                listed.append({"id": prd.id, "key": prd.key, "kind": "prd", "title": prd.title,
                               "version": prd.version, "content_hash": _hash(prd.body),
                               "path": path})
        put(MANIFEST, render_manifest(listed))
    except _StoreFailed:
        pass  # reported failed; what was written is kept and recorded

    db.commit()
    return report
