"""Two-way sync between PRDs and markdown files (AL-01).

Backend-agnostic sync engine + a filesystem backend. Point the sync directory at a Google
Drive Desktop folder and PRDs reach Drive with no OAuth. Another store implements the same
port, `app.spec_store.SpecStore`.

Conflict-safe: a per-PRD last-synced hash (SyncState) lets us tell which side changed. If
both changed since the last sync, we flag a conflict rather than clobbering either.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import SyncState, utcnow
from app.services import prds as prd_svc
from app.spec_store import LocalFolderStore, SpecStore, Unreadable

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


def read_folder(store: SpecStore, subdir: str) -> list[dict]:
    """`[{"name", "content"}]` for each `*.md` directly in `subdir`, through the port.

    A file the store cannot read (permissions, a corrupt or non-UTF-8 file) is a read failure on
    that file, never an empty body: `content` None plus the reason. A file listed and gone by the
    time it is read is left out, as if listed a moment later.
    """
    out = []
    prefix = f"{subdir}/"
    for obj in store.list(prefix):
        name = obj["path"][len(prefix):]
        if "/" in name or not name.endswith(".md"):
            continue
        if obj.get("error"):
            out.append({"name": name, "content": None, "error": obj["error"]})
            continue
        try:
            data = store.get(obj["path"])
        except Unreadable as e:
            out.append({"name": name, "content": None, "error": str(e)})
            continue
        if data is None:
            continue
        try:
            out.append({"name": name, "content": data.decode("utf-8")})
        except UnicodeDecodeError as e:
            out.append({"name": name, "content": None, "error": _read_error(e)})
    return out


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
    idm = re.search(r"graphban_id:\s*(\S+)", fm)
    return idm.group(1) if idm else None


def strip_front_matter(content: str) -> str:
    return _FM_RE.sub("", content, count=1).lstrip("\n")


def extract_title(body: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def render(prd) -> str:
    """PRD → file content with a Graphban front-matter block."""
    fm = (
        "---\n"
        f"graphban_id: {prd.id}\n"
        f"title: {prd.title}\n"
        f"status: {prd.status}\n"
        f"version: {prd.version}\n"
        "---\n"
    )
    return fm + prd.body


def _safe_name(prd) -> str:
    safe = re.sub(r"[^\w \-]", "", prd.title).strip()[:60] or prd.id
    return f"{prd.id} — {safe}.md"


# ---- The sync engine ----

#: What a sync does with one PRD, decided from the ledger body, the last-synced hash and the
#: file. `sync` acts on it; `sync_storage.status` reads it without acting (GRPH-1320).
ACTIONS = ("read_failed", "export_new", "adopt", "converged", "conflict", "import_file",
           "export_ledger", "in_sync")


def classify(prd, st, f: dict | None, *, unreadable_names: set[str] = frozenset()
             ) -> tuple[str, str, str | None]:
    """(action, ledger_hash, file_hash) for one PRD. Pure: reads nothing, writes nothing."""
    db_hash = _hash(prd.body)
    name = st.file_name if st and st.file_name else _safe_name(prd)
    if f is None:
        return ("read_failed" if name in unreadable_names else "export_new"), db_hash, None
    file_hash = _hash(strip_front_matter(f["content"]))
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
    return "in_sync", db_hash, file_hash



def sync(db: Session, project_id: str, root_dir: str | os.PathLike, backend: SpecStore | None = None) -> dict:
    backend = backend or LocalFolderBackend(root_dir)
    report = {"exported": [], "imported": [], "updated_db": [], "updated_file": [], "conflicts": [], "in_sync": 0,
              "conflict_details": [], "export_status": "ok", "read_failures": []}

    prds = prd_svc.list_prds(db, project_id=project_id)
    files = read_folder(backend, PRDS_SUBDIR)
    files_by_id: dict[str, dict] = {}
    unmatched = []
    unreadable: dict[str, dict] = {}
    for f in files:
        if f.get("content") is None:
            # Not a conflict and not an import: nothing is known about the file but its name.
            unreadable[f["name"]] = f
            report["read_failures"].append({
                "file_name": f["name"], "path": f"{PRDS_SUBDIR}/{f['name']}",
                "error": f.get("error") or "unreadable", "prd_id": None})
            continue
        fid = parse_front_matter_id(f["content"])
        (files_by_id.__setitem__(fid, f) if fid else unmatched.append(f))

    states = {s.prd_id: s for s in db.query(SyncState).filter(SyncState.prd_id.in_([p.id for p in prds])).all()}

    def save_state(prd_id: str, name: str, h: str) -> None:
        st = states.get(prd_id) or SyncState(prd_id=prd_id)
        st.file_name, st.last_hash, st.updated_at = name, h, utcnow()
        db.add(st)
        states[prd_id] = st

    def safe_write(name: str, content: str) -> bool:
        """Export is best-effort: a failed write leaves the ledger row intact (never rolls back)."""
        try:
            backend.put(f"{PRDS_SUBDIR}/{name}", content.encode("utf-8"))
            return True
        except Exception:
            report["export_status"] = "failed"
            return False

    def conflict(prd, f: dict, db_hash: str, file_hash: str) -> None:
        # `conflicts` stays the PRD id list the web reads; the detail carries hashes, name,
        # size and path only: the file is already at that path and the ledger body is
        # get_prd, so neither body is carried.
        report["conflicts"].append(prd.id)
        report["conflict_details"].append({
            "prd_id": prd.id, "status": prd.status, "ledger_hash": db_hash, "file_hash": file_hash,
            "file_name": f["name"], "byte_length": len(f["content"].encode("utf-8")),
            "path": f"{PRDS_SUBDIR}/{f['name']}"})

    # 1. Reconcile each existing PRD with its file.
    for prd in prds:
        st = states.get(prd.id)
        f = files_by_id.get(prd.id)
        name = st.file_name if st and st.file_name else _safe_name(prd)
        action, db_hash, file_hash = classify(prd, st, f, unreadable_names=set(unreadable))

        if action == "read_failed":
            # This PRD's own file is there but unreadable: do not export over it, and do not
            # read it as a blank body. The ledger row is untouched.
            for rf in report["read_failures"]:
                if rf["file_name"] == name:
                    rf["prd_id"] = prd.id
        elif action == "export_new":
            if safe_write(name, render(prd)):
                save_state(prd.id, name, db_hash)
                report["exported"].append(prd.id)
        elif action in ("adopt", "converged"):
            save_state(prd.id, f["name"], db_hash)
            report["in_sync"] += 1
        elif action == "conflict":
            conflict(prd, f, db_hash, file_hash)
        elif action == "import_file":
            # A person edited the Drive file: that mirrors a source held elsewhere, so on an
            # approved PRD it lands as measured drift, not as a refused edit (GRPH-2010).
            prd_svc.update_prd(db, prd.id, body=strip_front_matter(f["content"]),
                               outside_baseline=True)
            prd_svc.create_version(db, prd.id, note="Body came from the Drive folder (file edit).")
            save_state(prd.id, f["name"], file_hash)
            report["updated_db"].append(prd.id)
        elif action == "export_ledger":
            if safe_write(name, render(prd)):
                save_state(prd.id, name, db_hash)
                report["updated_file"].append(prd.id)
        else:
            report["in_sync"] += 1

    # 2. Unmatched files → new PRDs (import). Write the id back into the same file.
    for f in unmatched:
        body = strip_front_matter(f["content"])
        title = extract_title(body) or f["name"].rsplit(".", 1)[0]
        prd = prd_svc.create_prd(db, title=title, project_id=project_id, body=body)
        safe_write(f["name"], render(prd))
        save_state(prd.id, f["name"], _hash(body))
        report["imported"].append(prd.id)

    db.commit()
    return report
