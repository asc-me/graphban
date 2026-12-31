"""`gban stack map` — the deterministic app-topology producer (GRPH-P55 §3).

Reads compose files, Dockerfiles, dependency manifests and env templates, and
builds the record `POST /api/platform/stack/app` accepts. Stdlib only: the CLI
declares no dependencies, so compose is a YAML subset rather than PyYAML.

The subset is block mappings and lists, single-line flow, and `|` / `>` scalars.
Anchors and aliases are not expanded (`*name` stays text). A `<<` merge key is
ignored. A file the subset cannot read is skipped with a warning rather than
half-parsed into a map that looks complete.

What this refuses to do, on purpose:

- Source code is not scanned. This command has no source-HTTP pass. A URL that
  appears only in application code is absent, and the coverage line says so.
  Exit 0 means the record was built, not that the topology is complete.
- Env **values** never enter the record. A host is taken only from a literal
  URL in a template, and stored as the bare host (`api.stripe.com`). The posted
  shape rejects any string containing `://`, so a URL with a scheme would 422
  the whole post.
- `.env` is not a template. Only `.env.example` and compose `environment:` keys.
  In `.env.example`, a commented `KEY=` is read and the edge is `documented`
  rather than `set`. A passphrase (`AUTH_SECRET`, `ENCRYPTION_KEY`) is not an
  edge unless a table row names it.
- A `depends_on`, `external: true`, or `extends.file` that names something this
  file does not define becomes an `unresolved` node. It is not a failure and it
  is not dropped.
- An `image:` this table does not know becomes infrastructure named after the
  **compose service**, kind `unclassified image` — not after the image.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urlencode, urlparse

PRODUCER_ID = "gban"
_POST_PATH = "/api/platform/stack/app"
_EXPORT_PATH = "/api/platform/stack/export"
_SNAPSHOT_PATH = "/api/platform/stack/snapshot"

_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "dist", "build", "target",
    "__pycache__", ".tox", ".mypy_cache", ".pytest_cache", "site-packages",
    ".next", "coverage", "vendor", ".gbfleet", ".hg", ".svn",
    # Test fixtures are other repos' shapes (a Go fixture's go.mod, a Maven fixture's
    # pom.xml), never this repo's deployables or its unread configuration.
    "fixtures", "__fixtures__", "testdata",
})
_MAX_BYTES = 1_000_000
# bandit B104: hostnames to recognise in a URL, nothing binds to them.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"})  # nosec B104
#: Where a local host lands when no table row or single infra node of its kind claims it.
#: One node for "this machine", whatever spelling the URL used: `host.docker.internal` is
#: Docker's name for the same host `localhost` names, not a service the app calls.
LOCAL_NODE = "local"
_SCHEME = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "redis": "redis",
    "rediss": "redis",
    "amqp": "amqp",
    "amqps": "amqp",
    "mongodb": "mongodb",
    "mysql": "mysql",
    "http": "https",
    "https": "https",
    "smtp": "smtp",
}
# Same idea as the server's secret filter: a value that would 422 the post, or
# that is a credential. Matched on the record we are about to return. The match
# text is never included in the error — that would be the leak, printed.
_LEAK = re.compile(
    r"://"
    r"|(?<![A-Za-z0-9_])(?:password|secret|api_key|token)\s*=\s*\S"
    r"|(?:^|[^A-Za-z0-9])(?:"
    r"sk-[A-Za-z0-9]|sk_live_|sk_test_|ghp_[A-Za-z0-9]|github_pat_|"
    r"xox[baprs]-|AKIA[A-Z0-9]"
    r")",
    re.IGNORECASE,
)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INTERP = re.compile(r"\$\{([^}]*)\}")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'`<>]+")
_PKG_SPLIT = re.compile(r"[\s<>=~!;,\[]")
# Words that do not name a vendor. `DESKTOP_GITHUB_TOKEN` is GitHub; `NEXT_PUBLIC_GOOGLE_API_KEY` is Google.
_ENV_NOISE = frozenset({
    "API", "KEY", "TOKEN", "CLIENT", "SECRET", "ID", "URL", "BASE", "URI", "URIS",
    "NEXT", "PUBLIC", "DESKTOP", "MODEL", "ISSUER", "WEBHOOK", "APP",
})
_VENDOR_LABEL = {"github": "GitHub", "xai": "xAI", "openai": "OpenAI"}
# A filename that is the platform. The file body is not stored.
_DEPLOY = {
    "vercel.json": ("vercel", "Vercel"),
    "railway.json": ("railway", "Railway"),
    "railway.toml": ("railway", "Railway"),
    "fly.toml": ("fly", "Fly"),
    "netlify.toml": ("netlify", "Netlify"),
    "render.yaml": ("render", "Render"),
}
_ASSIGNMENTS = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)\s*=")
# A comment is an assignment only when it starts as one. `version=2024` later
# in a sentence is prose, and treating it as KEY= would drop the URL beside it.
_COMMENT_ASSIGNMENT = re.compile(r"^(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=")


class MapError(Exception):
    """The tree cannot be mapped. Nothing was posted."""


class Marked:
    """A parsed value and the 1-based line it was written on."""

    __slots__ = ("value", "line")

    def __init__(self, value: object, line: int) -> None:
        self.value = value
        self.line = line


# ── YAML subset ──────────────────────────────────────────────────────────────


def _indent_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 2
        else:
            break
    return width


def _strip_comment(line: str) -> str:
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                out.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#":
            break
        out.append(ch)
        i += 1
    return "".join(out).rstrip()


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        inner = text[1:-1]
        if text[0] == '"':
            return (
                inner.replace("\\n", "\n").replace("\\t", "\t")
                .replace('\\"', '"').replace("\\\\", "\\")
            )
        return inner.replace("''", "'")
    return text


def _strip_anchor(text: str) -> str:
    """Drop a leading `&name`. The alias is not recorded; the value still is."""
    if text.startswith("&"):
        parts = text.split(None, 1)
        return parts[1] if len(parts) > 1 else ""
    return text


def _scalar(text: str) -> object:
    text = _strip_anchor(text.strip())
    if text in ("", "null", "Null", "NULL", "~"):
        return None if text else ""
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return _unquote(text)
    return text


def _split_flow(inner: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    depth = 0
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch in "[{":
            depth += 1
            buf.append(ch)
            continue
        if ch in "]}":
            depth = max(0, depth - 1)
            buf.append(ch)
            continue
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_flow(text: str, line: int) -> object:
    text = text.strip()
    if text.startswith("[") and "]" in text:
        inner = text[1:text.rfind("]")]
        return [Marked(_scalar(part), line) for part in _split_flow(inner)]
    if text.startswith("{") and "}" in text:
        inner = text[1:text.rfind("}")]
        mapping: dict[str, Marked] = {}
        for part in _split_flow(inner):
            if ":" not in part:
                continue
            key, _, val = part.partition(":")
            mapping[key.strip().strip("\"'")] = Marked(_scalar(val.strip()), line)
        return mapping
    return _scalar(text)


def _split_key(content: str) -> tuple[str | None, str]:
    """`(key, value_text)`. `value_text` is empty when the line is `key:`."""
    if content.startswith(("'", '"')):
        quote = content[0]
        end = content.find(quote, 1)
        if end < 0:
            return None, ""
        key = content[1:end]
        rest = content[end + 1:].lstrip()
        if not rest.startswith(":"):
            return None, ""
        return key, rest[1:].strip()
    if ":" not in content:
        return None, ""
    key, _, val = content.partition(":")
    key = key.strip()
    if not key or key.startswith(("-", "*", "!", "%")):
        return None, ""
    return key, val.strip()


def parse_yaml_subset(text: str) -> Marked:
    """Parse the compose subset. Never raises on awkward input; it returns what it could."""
    entries: list[tuple[int, str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        entries.append((_indent_width(stripped), stripped.strip(), lineno))
    pos = 0

    def parse_node(min_indent: int) -> Marked | None:
        nonlocal pos
        if pos >= len(entries) or entries[pos][0] < min_indent:
            return None
        if entries[pos][1].startswith("- ") or entries[pos][1] == "-":
            return parse_list(entries[pos][0])
        return parse_map(entries[pos][0])

    def take_value(indent: int, line: int, value_src: str) -> Marked:
        nonlocal pos
        if value_src in ("|", ">", "|-", ">+", "|+", ">-"):
            blob: list[str] = []
            while pos < len(entries) and entries[pos][0] > indent:
                blob.append(entries[pos][1])
                pos += 1
            return Marked("\n".join(blob), line)
        if not value_src:
            child = parse_node(indent + 1)
            return child if child is not None else Marked(None, line)
        if value_src[0] in "[{":
            return Marked(_parse_flow(value_src, line), line)
        return Marked(_scalar(value_src), line)

    def parse_map(indent: int) -> Marked:
        nonlocal pos
        node: dict[str, Marked] = {}
        start = entries[pos][2]
        while pos < len(entries):
            ind, content, line = entries[pos]
            if ind < indent:
                break
            if ind > indent or content.startswith("- ") or content == "-":
                # A deeper line with no key above it, or a list the caller owns.
                if ind > indent and not content.startswith("-"):
                    pos += 1
                    continue
                break
            key, value_src = _split_key(content)
            pos += 1
            if key is None:
                continue
            if key == "<<":
                # Merge key. Not expanded; the nested value is consumed so the
                # next sibling is not read as its child.
                take_value(ind, line, value_src)
                continue
            node[key] = take_value(ind, line, value_src)
        return Marked(node, start)

    def parse_list(indent: int) -> Marked:
        nonlocal pos
        items: list[Marked] = []
        start = entries[pos][2]
        while pos < len(entries):
            ind, content, line = entries[pos]
            if ind != indent or not (content.startswith("- ") or content == "-"):
                break
            rest = "" if content == "-" else content[1:].strip()
            pos += 1
            if rest == "":
                child = parse_node(indent + 1)
                items.append(child if child is not None else Marked(None, line))
                continue
            key, value_src = _split_key(rest)
            # `- item` is a scalar, including `KEY=value` whose value contains a
            # colon (`- REDIS_URL=redis://cache:6379`). `- key: value` is a
            # one-entry mapping, and following keys indented under it belong to
            # that mapping. An `=` in the would-be key means this is not a key.
            if key is None or "=" in key or rest.startswith(("'", '"', "[", "{")):
                items.append(Marked(_scalar(rest), line))
                continue
            mapping: dict[str, Marked] = {}
            mapping[key] = take_value(ind, line, value_src)
            while pos < len(entries) and entries[pos][0] > indent and not (
                    entries[pos][1].startswith("- ") or entries[pos][1] == "-"):
                kind, kcontent, kline = entries[pos]
                k, vsrc = _split_key(kcontent)
                if k is None:
                    pos += 1
                    continue
                pos += 1
                if k == "<<":
                    take_value(kind, kline, vsrc)
                    continue
                mapping[k] = take_value(kind, kline, vsrc)
            items.append(Marked(mapping, line))
        return Marked(items, start)

    if not entries:
        return Marked(None, 1)
    root = parse_node(0)
    return root if root is not None else Marked(None, entries[0][2])


# ── table ────────────────────────────────────────────────────────────────────


def _shipped_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "stack_sdks.toml"


def producer_version() -> str:
    """The version of this package. Source tree wins over an older install."""
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        project = data.get("project") if isinstance(data, dict) else None
        if isinstance(project, dict) and project.get("name") == "graphban-cli":
            version = str(project.get("version") or "").strip()
            if version:
                return version
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("graphban-cli")
    except PackageNotFoundError:
        return "0"


def _read_table(path: Path, text: str | None = None) -> dict[str, list[dict]]:
    try:
        source = path.read_text(encoding="utf-8") if text is None else text
        data = tomllib.loads(source)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise MapError(f"{path.name} is not readable TOML ({exc.__class__.__name__})") from exc
    out: dict[str, list[dict]] = {"image": [], "sdk": [], "env": []}
    for group in out:
        rows = data.get(group) if isinstance(data, dict) else None
        if rows is None:
            continue
        if not isinstance(rows, list):
            raise MapError(f"{path.name}: [{group}] must be a list of tables")
        for row in rows:
            if isinstance(row, dict) and str(row.get("id") or "").strip():
                out[group].append(row)
    return out


_OVERLAY = ".graphban/stack-sdks.toml"


def load_table(repo: Path | None = None) -> dict[str, list[dict]]:
    """Shipped rows, with `.graphban/stack-sdks.toml` in front of them when present.

    Project rows are first so a package listed there wins over the shipped row.
    An empty shipped table is a broken package, not a repo that calls nothing.
    Inside `build_record` the overlay is read at the mapped commit, like every
    other file (GRPH-2176).
    """
    path = _shipped_path()
    if not path.is_file():
        raise MapError("known-SDK table is missing from the gban package")
    shipped = _read_table(path)
    if not shipped["sdk"] or not shipped["image"]:
        raise MapError("known-SDK table shipped with no rows")
    if repo is None:
        return shipped
    overlay = repo / _OVERLAY
    snapshot = _SNAPSHOT.get()
    if snapshot is not None:
        if not snapshot.has(_OVERLAY):
            return shipped
        text = snapshot.read(_OVERLAY)
        if text is None:
            raise MapError(f"{overlay.name} is not readable TOML (too large or not UTF-8)")
        extra = _read_table(overlay, text)
    else:
        if not overlay.is_file():
            return shipped
        extra = _read_table(overlay)
    return {group: extra[group] + shipped[group] for group in shipped}


def _norm_package(name: str) -> str:
    name = name.strip().strip("'\"")
    name = _PKG_SPLIT.split(name, maxsplit=1)[0]
    return name.strip().lower()


def match_sdk(package: str, rows: list[dict]) -> dict | None:
    """The row whose package list or prefix matches. Exact names win over prefixes."""
    pkg = _norm_package(package)
    if not pkg:
        return None
    for row in rows:
        names = [_norm_package(str(p)) for p in (row.get("packages") or [])]
        if pkg in names:
            return row
    for row in rows:
        prefix = str(row.get("prefix") or "").lower()
        if prefix and pkg.startswith(prefix):
            return row
    return None


def image_ref_name(ref: str) -> str:
    """Image name without tag or digest. `pgvector/pgvector:pg16` → `pgvector/pgvector`."""
    ref = ref.strip().strip("'\"")
    ref = ref.split("@", 1)[0]
    if "/" in ref:
        last = ref.rsplit("/", 1)[-1]
        if ":" in last:
            ref = ref[:ref.rfind(":")]
    elif ":" in ref:
        ref = ref.rsplit(":", 1)[0]
    return ref.lower()


def match_image(ref: str, rows: list[dict]) -> dict | None:
    name = image_ref_name(ref)
    if not name:
        return None
    last = name.rsplit("/", 1)[-1]
    for row in rows:
        names = [str(n).lower() for n in (row.get("names") or [])]
        if name in names:
            return row
    for row in rows:
        names = [str(n).lower() for n in (row.get("names") or [])]
        if last in names:
            return row
    return None


def match_domain(host: str, rows: list[dict]) -> dict | None:
    """The row whose `domains` holds `host` or a parent of it (`api.stripe.com` → stripe)."""
    host = host.lower().rstrip(".")
    for row in rows:
        for domain in row.get("domains") or []:
            domain = str(domain).lower().strip(".")
            if domain and (host == domain or host.endswith("." + domain)):
                return row
    return None


def match_env(name: str, rows: list[dict]) -> dict | None:
    for row in rows:
        if name in [str(n) for n in (row.get("names") or [])]:
            return row
    return None


# ── discovery ────────────────────────────────────────────────────────────────


def _rel(path: Path, repo: Path) -> str:
    try:
        rel = path.resolve().relative_to(repo.resolve())
    except ValueError:
        return path.name
    text = rel.as_posix()
    return "" if text == "." else text


class _Snapshot:
    """The files of one commit, read from git's object store (GRPH-2176).

    The record is stamped with a commit, so it reads that commit's tree: never the
    working directory. An uncommitted edit to a compose file, Dockerfile or
    manifest is not HEAD's topology, and an untracked file is in no commit. A walk
    of the working directory also read ignored build output: six packed releases
    under `dist-release/` each drew their `backend/` as a deployable of this repo.

    Only regular blobs are listed. A symlink or a submodule is not a file of this
    tree. Contents come through one `git cat-file --batch`, opened on first read.
    """

    def __init__(self, repo: Path, sha: str, entries: dict[str, tuple[str, int]]) -> None:
        self.repo = repo
        self.sha = sha
        #: repo-relative POSIX path -> (blob id, size in bytes)
        self.entries = entries
        self._proc: subprocess.Popen[bytes] | None = None

    @classmethod
    def at(cls, repo: Path, sha: str) -> _Snapshot | None:
        """The tree of `sha`, or None when git cannot list it."""
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "ls-tree", "-r", "-l", "-z", "--full-tree", sha],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        entries: dict[str, tuple[str, int]] = {}
        for raw in proc.stdout.split(b"\0"):
            if not raw or b"\t" not in raw:
                continue
            meta, name = raw.split(b"\t", 1)
            parts = meta.split()
            if len(parts) != 4 or parts[1] != b"blob" or parts[0] not in (b"100644", b"100755"):
                continue
            try:
                size = int(parts[3])
            except ValueError:
                continue
            entries[name.decode("utf-8", "replace")] = (parts[2].decode("ascii"), size)
        return cls(repo, sha, entries)

    def names(self) -> list[str]:
        return sorted(self.entries)

    def has(self, rel: str) -> bool:
        return rel in self.entries

    def read(self, rel: str) -> str | None:
        """The UTF-8 text of `rel` at this commit, or None: absent, too large, or not text."""
        entry = self.entries.get(rel)
        if entry is None:
            return None
        oid, size = entry
        if size > _MAX_BYTES:
            return None
        data = self._blob(oid)
        if data is None:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeError:
            return None

    def _blob(self, oid: str) -> bytes | None:
        try:
            if self._proc is None:
                self._proc = subprocess.Popen(
                    ["git", "-C", str(self.repo), "cat-file", "--batch"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            proc = self._proc
            if proc.stdin is None or proc.stdout is None:
                return None
            proc.stdin.write(oid.encode("ascii") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                return None
            size = int(header[2])
            data = proc.stdout.read(size)
            proc.stdout.read(1)  # the newline after each object
            return data if len(data) == size else None
        except (OSError, ValueError):
            self.close()
            return None

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
        finally:
            if proc.stdout is not None:
                proc.stdout.close()


#: The commit `build_record` is mapping; `_read_text` reads through it when set.
_SNAPSHOT: contextvars.ContextVar[_Snapshot | None] = contextvars.ContextVar(
    "stackmap_snapshot", default=None)


def _iter_files(repo: Path):
    """Files under `repo`, pruning dependency and VCS directories.

    The mapped commit's files when a snapshot is active (see `_Snapshot`), else a
    walk. Both are sorted so two runs read in the same order when the filesystem
    does not.
    """
    snapshot = _SNAPSHOT.get()
    if snapshot is not None:
        for name in snapshot.names():
            parts = name.split("/")
            if any(part in _SKIP_DIRS or part.endswith(".egg-info") for part in parts):
                continue
            yield repo / name
        return
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _SKIP_DIRS and not name.endswith(".egg-info"))
        base = Path(dirpath)
        for name in sorted(filenames):
            path = base / name
            if path.is_symlink():
                continue
            yield path


def _is_compose(path: Path) -> bool:
    name = path.name.lower()
    if name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        return True
    return (name.startswith(("docker-compose.", "compose."))
            and name.endswith((".yml", ".yaml")))


def _is_dockerfile(path: Path) -> bool:
    name = path.name.lower()
    return name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile")


def _is_manifest(path: Path) -> bool:
    name = path.name.lower()
    if name in ("package.json", "pyproject.toml", "go.mod", "cargo.toml", "gemfile",
                "composer.json"):
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _read_text(path: Path) -> str | None:
    """The file's text: at the mapped commit inside `build_record`, else from disk."""
    snapshot = _SNAPSHOT.get()
    if snapshot is not None:
        try:
            rel = path.relative_to(snapshot.repo).as_posix()
        except ValueError:
            rel = _rel(path, snapshot.repo)
        return snapshot.read(rel)
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _line_of(text: str, package: str) -> int:
    token = re.compile(
        rf"(?i)(^|[^A-Za-z0-9_.@/-]){re.escape(package)}([^A-Za-z0-9_.@/-]|$)")
    for lineno, line in enumerate(text.splitlines(), 1):
        if token.search(line):
            return lineno
    return 1


def packages_in(path: Path, text: str) -> list[tuple[str, int]]:
    """`(package, line)` declared by this manifest. Names only — no versions."""
    name = path.name.lower()
    if name == "package.json":
        return _packages_json(text)
    if name == "pyproject.toml":
        return _packages_pyproject(text)
    if name == "cargo.toml":
        return _packages_cargo(text)
    if name == "go.mod":
        return _packages_gomod(text)
    if name == "gemfile":
        return _packages_gemfile(text)
    if name == "composer.json":
        return _packages_composer(text)
    if name.endswith(_DOTNET_PROJECTS):
        return _dotnet_refs(text, "PackageReference")
    if name.startswith("requirements") and name.endswith(".txt"):
        return _packages_requirements(text)
    return []


def _packages_requirements(text: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "http:", "https:", "git+")):
            continue
        pkg = _norm_package(line)
        if pkg:
            out.append((pkg, lineno))
    return out


def _packages_composer(text: str) -> list[tuple[str, int]]:
    """Composer `require` / `require-dev` package names; `php` and `ext-*` are not packages."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    names: list[str] = []
    for key in ("require", "require-dev"):
        block = data.get(key)
        if isinstance(block, dict):
            names.extend(str(n) for n in block
                         if str(n).lower() != "php"
                         and not str(n).lower().startswith(("ext-", "lib-")))
    return [(name, _line_of(text, name)) for name in names]


def _packages_json(text: str) -> list[tuple[str, int]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    names: list[str] = []
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        block = data.get(key)
        if isinstance(block, dict):
            names.extend(str(name) for name in block)
    return [(name, _line_of(text, name)) for name in names]


def _packages_pyproject(text: str) -> list[tuple[str, int]]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    names: list[str] = []
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    for dep in project.get("dependencies") or []:
        if isinstance(dep, str):
            names.append(_norm_package(dep))
    optional = project.get("optional-dependencies")
    if isinstance(optional, dict):
        for group in optional.values():
            if isinstance(group, list):
                names.extend(_norm_package(d) for d in group if isinstance(d, str))
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}
    for key in ("dependencies", "dev-dependencies"):
        block = poetry.get(key)
        if isinstance(block, dict):
            names.extend(str(name) for name in block if name != "python")
    return [(name, _line_of(text, name)) for name in names if name]


def _packages_cargo(text: str) -> list[tuple[str, int]]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    names: list[str] = []
    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
        block = data.get(key)
        if isinstance(block, dict):
            names.extend(str(name) for name in block)
    return [(name, _line_of(text, name)) for name in names]


def _packages_gomod(text: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    in_block = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line.startswith(")"):
            in_block = False
            continue
        if line.startswith("require "):
            parts = line.split()
            if len(parts) >= 2 and parts[1] != "(":
                out.append((parts[1], lineno))
            continue
        if in_block:
            parts = line.split()
            if parts and "/" in parts[0]:
                out.append((parts[0], lineno))
    return out


def _packages_gemfile(text: str) -> list[tuple[str, int]]:
    pattern = re.compile(r"""gem\s+['"]([^'"]+)['"]""")
    return [(match.group(1), lineno)
            for lineno, line in enumerate(text.splitlines(), 1)
            for match in pattern.finditer(line)]


def literal_hosts(value: str) -> list[tuple[str, str]]:
    """`(protocol, host)` from literal URLs in a template value.

    Interpolation is removed before the scan, and a default that is itself a
    URL (`${VAR:-https://api.example.com}`) is scanned on its own. Userinfo,
    path and query are discarded here. The original string is not returned.
    """
    extras: list[str] = []

    def repl(match: re.Match[str]) -> str:
        body = match.group(1)
        for sep in (":-", "-"):
            if sep in body:
                extras.append(body.split(sep, 1)[1])
                break
        return ""

    plain = _INTERP.sub(repl, value)
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for chunk in (plain, *extras):
        for match in _URL.finditer(chunk):
            raw = match.group(0).rstrip(".,);]")
            parsed = urlparse(raw)
            host = parsed.hostname
            if not host:
                continue
            scheme = (parsed.scheme or "").split("+", 1)[0].lower()
            protocol = _SCHEME.get(scheme, scheme or "tcp")
            pair = (protocol, host)
            if pair not in seen:
                seen.add(pair)
                found.append(pair)
    return found


def _interesting_env(name: str, raw: str = "") -> bool:
    """A variable name that is an integration, not a passphrase or a plain setting.

    `*_BASE` and `*_ISSUER` count only when the value is a URL. `AUTH_SECRET`
    and `CREEM_WEBHOOK_SECRET` do not. A table row can still name either one.
    """
    if not _IDENT.fullmatch(name):
        return False
    if name.endswith("_CLIENT_SECRET"):
        return True
    if name.endswith(("_API_KEY", "_URL", "_TOKEN", "_CLIENT_ID")):
        return True
    if name.endswith(("_BASE", "_ISSUER")) and literal_hosts(raw):
        return True
    return False


def _vendor_from_env(name: str) -> tuple[str, str]:
    parts = [part for part in name.split("_") if part and part not in _ENV_NOISE]
    token = parts[0] if parts else name
    node = token.lower()
    label = _VENDOR_LABEL.get(node)
    if label is None:
        label = token if token.isupper() and len(token) <= 4 else token.title()
    return node, label


def _is_named_manifest(path: Path) -> bool:
    """A package manifest is a component even when no dependency is known (GRPH-2178).

    package.json, Cargo.toml and a Gemfile always are (a Gemfile is named by the
    `*.gemspec` beside it, else by its directory — GRPH-2272). pyproject.toml is when it names a package
    (`[project]` or `[tool.poetry]` name) — a tool-config-only pyproject is not a package —
    and go.mod is when it declares a `module`. Neither needs a compose file or a Dockerfile.
    """
    name = path.name.lower()
    if name in ("package.json", "cargo.toml", "gemfile") or name.endswith(_DOTNET_PROJECTS):
        return True
    if name in ("pyproject.toml", "go.mod", "composer.json", "pom.xml"):
        text = _read_text(path)
        return text is not None and _manifest_name(path, text) is not None
    return False


#: .NET project files. Each is a component named by its file name (`Acme.Lib.csproj` is
#: `Acme.Lib`), the name MSBuild gives the assembly and the package when nothing overrides it.
_DOTNET_PROJECTS = (".csproj", ".fsproj", ".vbproj")
_SLN_PROJECT = re.compile(r'^Project\("\{[^}]*\}"\)\s*=\s*"[^"]*"\s*,\s*"([^"]+)"', re.MULTILINE)
_MSBUILD_REF = re.compile(
    r"<(PackageReference|ProjectReference)\b[^>]*?\bInclude\s*=\s*\"([^\"]+)\"", re.IGNORECASE)


def _dotnet_project_dir(include: str) -> str:
    """The directory of a project path MSBuild wrote with `\\` separators."""
    return include.strip().replace("\\", "/").rsplit("/", 1)[0] if "/" in include.replace(
        "\\", "/") else "."


def _dotnet_refs(text: str, tag: str) -> list[tuple[str, int]]:
    out = []
    for match in _MSBUILD_REF.finditer(text):
        if match.group(1).lower() == tag.lower():
            out.append((match.group(2), text.count("\n", 0, match.start()) + 1))
    return out


def _declare_sln(builder: _Builder, path: Path) -> None:
    """Each project a .sln lists is a component, named by its project file."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    for match in _SLN_PROJECT.finditer(text):
        target = match.group(1).replace("\\", "/")
        if not target.lower().endswith(_DOTNET_PROJECTS):
            continue
        directory = _inside(builder.repo, path, _dotnet_project_dir(target))
        if directory is None:
            continue
        if directory not in builder.by_dir:
            name = target.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            line = text.count("\n", 0, match.start()) + 1
            builder.add_component(name, directory, name, _provenance(
                _rel(path, builder.repo), "manifest", line))
        builder.produced.add(_rel(path, builder.repo))


def _gowork_uses(text: str) -> list[tuple[str, int]]:
    """`(directory, line)` for each `use` directive of a go.work, single or block form."""
    out: list[tuple[str, int]] = []
    in_block = False
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if in_block:
            if line == ")":
                in_block = False
                continue
            target = line
        elif line.startswith("use") and line[3:].strip() == "(":
            in_block = True
            continue
        elif line.startswith("use") and line[3:4] in (" ", "\t"):
            target = line[3:].strip()
        else:
            continue
        target = target.strip().strip('"').strip("`").strip()
        if target:
            out.append((target, number))
    return out


def _declare_gowork(builder: _Builder, path: Path) -> None:
    """Each module a go.work lists is a component, named by its go.mod module path."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    # A listed module whose go.mod already declared it (a named manifest) is still this
    # file's doing on the map: go.work produced something whenever a `use` lands on a
    # component, so coverage does not report a read workspace as producing nothing.
    for target, _line in _gowork_uses(text):
        directory = _inside(builder.repo, path, target)
        if directory is None:
            continue
        if directory not in builder.by_dir:
            gomod = builder.repo / directory / "go.mod" if directory else builder.repo / "go.mod"
            mod_text = _read_text(gomod)
            name = _gomod_module(mod_text) if mod_text is not None else None
            if name:
                builder.add_component(name, directory, name, _provenance(
                    _rel(gomod, builder.repo), "manifest", _line_of(mod_text, name)))
        if directory in builder.by_dir:
            builder.produced.add(_rel(path, builder.repo))


def _uv_workspace(text: str) -> tuple[list[str], list[str]] | None:
    """`(members, excludes)` globs of a pyproject's `[tool.uv.workspace]`, None when absent."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    tool = data.get("tool") if isinstance(data, dict) else None
    uv = tool.get("uv") if isinstance(tool, dict) else None
    ws = uv.get("workspace") if isinstance(uv, dict) else None
    if not isinstance(ws, dict):
        return None

    def strings(key: str) -> list[str]:
        value = ws.get(key)
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    return strings("members"), strings("exclude")


def _declare_uv_workspace(builder: _Builder, path: Path) -> set[str]:
    """Each member of a uv workspace is a component, named by its pyproject `name`.

    Runs before the generic manifest pass, so membership decides the map: a member
    cites the `uv.workspace` rule, and the directories `exclude` names are returned
    so that pass does not declare them. A pyproject under the root that the globs
    neither include nor exclude is a standalone project and stays a plain manifest.
    """
    text = _read_text(path)
    if text is None:
        return set()
    spec = _uv_workspace(text)
    if spec is None:
        return set()
    members, excludes = spec
    root = path.parent
    file = _rel(path, builder.repo)

    def expand(patterns: list[str]) -> set[Path]:
        found: set[Path] = set()
        for pattern in patterns:
            if not pattern or pattern.startswith("/") or ".." in Path(pattern).parts:
                continue
            found.update(p for p in root.glob(pattern) if p.is_dir())
        return found

    skipped = expand(excludes)
    excluded: set[str] = set()
    for folder in skipped:
        directory = _inside(builder.repo, path, _rel(folder, root))
        if directory is not None and directory != _rel(root, builder.repo):
            excluded.add(directory)
    # The workspace file is read for its membership either way: a workspace whose
    # every member is excluded still told the map what to leave out.
    if excluded:
        builder.produced.add(file)
    for member in sorted(expand(members) - skipped):
        directory = _inside(builder.repo, path, _rel(member, root))
        if directory is None:
            continue
        manifest = member / "pyproject.toml"
        mod_text = _read_text(manifest)
        name = _manifest_name(manifest, mod_text) if mod_text is not None else None
        if name is None:
            # uv refuses a member with no named pyproject; nothing here to name it by.
            continue
        comp = builder.add_component(name, directory, name, _provenance(
            _rel(manifest, builder.repo), "uv.workspace", _line_of(mod_text, name)))
        builder.by_package.setdefault(name, comp)
        builder.produced.add(_rel(manifest, builder.repo))
        builder.produced.add(file)
    return excluded


# Blocks whose <artifactId> / <packaging> are not the project's own: the parent, every
# dependency, plugin and repository. Dropped before the project's own fields are read.
_POM_FOREIGN = re.compile(
    r"<(parent|dependencies|dependencyManagement|build|profiles|reporting|repositories"
    r"|pluginRepositories|distributionManagement)\b[^>]*>.*?</\1>", re.S)
_POM_COMMENT = re.compile(r"<!--.*?-->", re.S)
_POM_ARTIFACT = re.compile(r"<artifactId>\s*([^<\s][^<]*?)\s*</artifactId>")
_POM_PACKAGING = re.compile(r"<packaging>\s*([^<\s][^<]*?)\s*</packaging>")
_POM_MODULES = re.compile(r"<modules>(.*?)</modules>", re.S)
_POM_MODULE = re.compile(r"<module>\s*([^<\s][^<]*?)\s*</module>")


def _pom_fields(text: str) -> tuple[str | None, str, list[tuple[str, int]]]:
    """`(artifactId, packaging, modules)` of a pom.xml, read as text, never built.

    The artifactId is the project's own (not its parent's or a dependency's); packaging
    defaults to `jar`; each module is `(directory, line)`.
    """
    own = _POM_FOREIGN.sub("", _POM_COMMENT.sub("", text))
    artifact = _POM_ARTIFACT.search(own)
    packaging = _POM_PACKAGING.search(own)
    modules: list[tuple[str, int]] = []
    block = _POM_MODULES.search(own)
    if block:
        for found in _POM_MODULE.findall(block.group(1)):
            modules.append((found, _line_of(text, found)))
    return (artifact.group(1) if artifact else None,
            packaging.group(1) if packaging else "jar", modules)


_GRADLE_BUILD = ("build.gradle", "build.gradle.kts")
_GRADLE_SETTINGS = ("settings.gradle", "settings.gradle.kts")
_GRADLE_ROOT_NAME = re.compile(r"rootProject\.name\s*=\s*[\"']([^\"']+)[\"']")
_GRADLE_INCLUDE = re.compile(r"\binclude(?![A-Za-z])\s*\(?([^\n]*(?:,\s*\n[^\n]*)*)")
_GRADLE_QUOTED = re.compile(r"[\"']([^\"']+)[\"']")


def _gradle_settings(text: str) -> tuple[str | None, list[tuple[str, int]]]:
    """`(rootProject.name, [(project path, line)])` of a settings.gradle[.kts]."""
    code = "\n".join(line.split("//", 1)[0] for line in text.splitlines())
    root = _GRADLE_ROOT_NAME.search(code)
    projects: list[tuple[str, int]] = []
    for match in _GRADLE_INCLUDE.finditer(code):
        line = code.count("\n", 0, match.start()) + 1
        for quoted in _GRADLE_QUOTED.findall(match.group(1)):
            projects.append((quoted, line))
    return (root.group(1) if root else None), projects


def _declare_pom_modules(builder: _Builder, path: Path) -> None:
    """Each `<module>` of a pom.xml that has no pom of its own is still a component."""
    text = _read_text(path)
    if text is None:
        return
    for module, line in _pom_fields(text)[2]:
        directory = _inside(builder.repo, path, module)
        if directory is None or directory in builder.by_dir:
            continue
        child = builder.repo / directory / "pom.xml"
        if _read_text(child) is not None and _pom_fields(_read_text(child) or "")[0]:
            continue  # its own pom names it
        name = module.rstrip("/").rsplit("/", 1)[-1]
        builder.add_component(name, directory, name, _provenance(
            _rel(path, builder.repo), "manifest.module", line))


def _declare_gradle_settings(builder: _Builder, path: Path) -> None:
    """The root project and every `include`d project of a settings file are components."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    base = _rel(path.parent, builder.repo)
    root, projects = _gradle_settings(text)
    fallback = base.rsplit("/", 1)[-1] if base else (builder.repo.name or ".")
    builder.add_component(root or fallback, base, root or fallback, _provenance(
        file, "manifest", _line_of(text, root) if root else 1))
    for project, line in projects:
        segments = [seg for seg in project.split(":") if seg]
        if not segments:
            continue
        directory = _inside(builder.repo, path, "/".join(segments))
        if directory is None:
            continue
        builder.add_component(segments[-1], directory, segments[-1], _provenance(
            file, "manifest.include", line))
    builder.produced.add(file)


def _declare_gradle_build(builder: _Builder, path: Path) -> None:
    """A build.gradle[.kts] makes its directory a component, named by the directory."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    fallback = directory.rsplit("/", 1)[-1] if directory else (builder.repo.name or ".")
    builder.add_component(fallback, directory, fallback, _provenance(file, "manifest", 1))
    builder.produced.add(file)


def _is_deploy(path: Path) -> bool:
    return path.name.lower() in _DEPLOY


#: Files this producer recognises as dependency, build or deploy configuration but has no
#: parser for. Each is reported as `unread` in the coverage, never silently skipped: a map
#: built beside an unread pom.xml is a partial map, and the record has to say so (GRPH-2171).
_UNSUPPORTED_NAMES = {
    "pom.xml": "Maven manifest: no artifactId of its own",
    "setup.py": "setup.py: not parsed",
    "setup.cfg": "setup.cfg: not parsed",
    "pipfile": "Pipfile: not parsed",
    "app.yaml": "App Engine config: not parsed",
    "mix.exs": "Mix manifest: not parsed",
    "build.sbt": "sbt build file: not parsed",
}
_UNSUPPORTED_SUFFIXES = {
    ".tf.json": "Terraform: not parsed",
}
_K8S_KIND = re.compile(r"^kind:\s*[A-Za-z]", re.MULTILINE)
_K8S_API = re.compile(r"^apiVersion:\s*\S", re.MULTILINE)


def _is_env_example(path: Path) -> bool:
    """`.env.example` and its variants: `.env.staging.example`, `.env.example.local`."""
    name = path.name
    if name == ".env.example":
        return True
    return name.startswith(".env.") and (
        name.endswith(".example") or ".example." in name)


def _unsupported_reason(path: Path) -> str | None:
    """Why a recognised file is not read, or None when it is not one this names.

    Called only for files no parser claimed. `.env` itself is not a template and not
    a manifest (see the module docstring), so it is not listed; every other `.env.*`
    is a template this producer does not read — only `.env.example` is.
    """
    name = path.name.lower()
    if name in _UNSUPPORTED_NAMES:
        return _UNSUPPORTED_NAMES[name]
    for suffix, reason in _UNSUPPORTED_SUFFIXES.items():
        if name.endswith(suffix):
            return reason
    if path.name.startswith(".env.") and not _is_env_example(path):
        return "env template: only .env.example and its variants are read"
    return None


def _manifest_name(path: Path, text: str) -> str | None:
    name = path.name.lower()
    if name.endswith(_DOTNET_PROJECTS):
        return path.name.rsplit(".", 1)[0] or None
    if name == "gemfile":
        return _gemspec_name(path)
    try:
        if name == "go.mod":
            return _gomod_module(text)
        if name == "pyproject.toml":
            data = tomllib.loads(text)
            if not isinstance(data, dict):
                return None
            tool = data.get("tool")
            poetry = tool.get("poetry") if isinstance(tool, dict) else None
            for block in (data.get("project"), poetry):
                if isinstance(block, dict) and isinstance(block.get("name"), str):
                    got = block["name"].strip()
                    if got:
                        return got
            return None
        if name in ("package.json", "composer.json"):
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("name"), str):
                got = data["name"].strip()
                return got or None
        if name == "pom.xml":
            return _pom_fields(text)[0]
        if name == "cargo.toml":
            data = tomllib.loads(text)
            if isinstance(data, dict):
                package = data.get("package")
                if isinstance(package, dict) and isinstance(package.get("name"), str):
                    got = package["name"].strip()
                    if got:
                        return got
                workspace = data.get("workspace")
                if isinstance(workspace, dict):
                    meta = workspace.get("package")
                    if isinstance(meta, dict) and isinstance(meta.get("name"), str):
                        got = meta["name"].strip()
                        return got or None
    except (ValueError, tomllib.TOMLDecodeError):
        return None
    return None


_GEMSPEC_NAME = re.compile(r"""\.name\s*=\s*['"]([^'"]+)['"]""")
_GEMSPEC_NEW = re.compile(r"""Gem::Specification\.new\s*\(?\s*['"]([^'"]+)['"]""")


def _gemspec_name(gemfile: Path) -> str | None:
    """The gem name a `*.gemspec` beside this Gemfile declares, or None.

    `spec.name = "x"` or `Gem::Specification.new "x", ...`, read as text, never
    evaluated. Several gemspecs in one directory: the first, by file name, that names one.
    """
    directory = gemfile.parent
    snapshot = _SNAPSHOT.get()
    if snapshot is not None:
        prefix = _rel(directory, snapshot.repo)
        prefix = f"{prefix}/" if prefix else ""
        specs = [snapshot.repo / rel for rel in snapshot.names()
                 if rel.startswith(prefix) and "/" not in rel[len(prefix):]
                 and rel.lower().endswith(".gemspec")]
    else:
        try:
            specs = sorted(p for p in directory.iterdir()
                           if p.is_file() and p.name.lower().endswith(".gemspec"))
        except OSError:
            specs = []
    for spec in specs:
        text = _read_text(spec)
        if text is None:
            continue
        for pattern in (_GEMSPEC_NAME, _GEMSPEC_NEW):
            match = pattern.search(text)
            if match and match.group(1).strip():
                return match.group(1).strip()
    return None


def _gomod_module(text: str) -> str | None:
    """The module path a go.mod declares, or None."""
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if line.startswith("module") and line[6:7] in (" ", "\t"):
            got = line[6:].strip().strip('"').strip("`").strip()
            return got or None
    return None


def _internal_deps(path: Path, text: str) -> list[tuple[str, str, str, int]]:
    """`(dependency, kind, target, line)` for `file:` / path and workspace links.

    `kind` is `file` or `workspace`. `target` is a relative path or, for a
    workspace link with no path, the text after `workspace:` (`*` counts).
    Version ranges are not edges.
    """
    name = path.name.lower()
    if name == "package.json":
        return _json_internal(text)
    if name == "cargo.toml":
        return _cargo_internal(text)
    if name.endswith(_DOTNET_PROJECTS):
        return [(inc.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0], "file",
                 _dotnet_project_dir(inc), line)
                for inc, line in _dotnet_refs(text, "ProjectReference")]
    return []


def _json_internal(text: str) -> list[tuple[str, str, str, int]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    out: list[tuple[str, str, str, int]] = []
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        block = data.get(key)
        if not isinstance(block, dict):
            continue
        for dep, spec in block.items():
            if not isinstance(spec, str):
                continue
            kind = ""
            target = ""
            if spec.startswith(("file:", "link:")):
                kind, target = "file", spec.split(":", 1)[1].strip()
            elif spec.startswith("workspace:"):
                kind, target = "workspace", spec.split(":", 1)[1].strip()
            if kind:
                out.append((str(dep), kind, target, _line_of(text, str(dep))))
    return out


def _cargo_internal(text: str) -> list[tuple[str, str, str, int]]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    out: list[tuple[str, str, str, int]] = []
    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
        block = data.get(key)
        if not isinstance(block, dict):
            continue
        for dep, spec in block.items():
            if not isinstance(spec, dict):
                continue
            path = spec.get("path")
            if isinstance(path, str) and path.strip():
                out.append((str(dep), "file", path.strip(), _line_of(text, str(dep))))
            elif spec.get("workspace") is True:
                # `renamed = { package = "crate-b", workspace = true }` resolves
                # to crate-b. The edge label stays the key the manifest wrote.
                renamed = spec.get("package")
                pkg = renamed.strip() if isinstance(renamed, str) else ""
                out.append((str(dep), "workspace", pkg, _line_of(text, str(dep))))
    return out


def _inside(repo: Path, manifest: Path, rel: str) -> str | None:
    raw = rel.strip().strip("'\"")
    if not raw or "://" in raw:
        return None
    try:
        target = (manifest.parent / raw).resolve()
        got = target.relative_to(repo.resolve())
    except (OSError, ValueError):
        return None
    text = got.as_posix()
    return "" if text == "." else text


# ── record ───────────────────────────────────────────────────────────────────


def _provenance(file: str, rule: str, line: int | None) -> dict:
    out: dict = {"file": file, "rule": rule}
    if isinstance(line, int) and line >= 1:
        out["line"] = line
    return out


def _truthy(value: object) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _as_names(node: Marked | None) -> list[tuple[str, int]]:
    if node is None or node.value is None:
        return []
    if isinstance(node.value, str) and node.value.strip():
        return [(node.value.strip(), node.line)]
    if isinstance(node.value, list):
        names: list[tuple[str, int]] = []
        for item in node.value:
            if not isinstance(item, Marked):
                continue
            if isinstance(item.value, str) and item.value.strip():
                names.append((item.value.strip(), item.line))
            elif isinstance(item.value, dict):
                for key in item.value:
                    names.append((str(key), item.line))
        return names
    if isinstance(node.value, dict):
        return [(str(key), child.line if isinstance(child, Marked) else node.line)
                for key, child in node.value.items()]
    return []


def _as_env(node: Marked | None) -> list[tuple[str, str, int]]:
    """`(name, raw_value, line)`. The raw value is for host extraction only."""
    if node is None or node.value is None:
        return []
    pairs: list[tuple[str, str, int]] = []
    if isinstance(node.value, dict):
        for key, child in node.value.items():
            if not isinstance(child, Marked):
                continue
            raw = child.value if isinstance(child.value, str) else ""
            pairs.append((str(key), raw or "", child.line))
        return pairs
    if isinstance(node.value, list):
        for item in node.value:
            if not isinstance(item, Marked) or not isinstance(item.value, str):
                continue
            text = item.value.strip()
            if not text:
                continue
            if "=" in text:
                name, _, raw = text.partition("=")
                pairs.append((name.strip(), raw, item.line))
            else:
                pairs.append((text, "", item.line))
    return pairs


def _context_dir(compose: Path, repo: Path, context: str) -> str:
    raw = context.strip().strip("'\"")
    if not raw:
        raw = "."
    try:
        target = (compose.parent / raw).resolve()
        rel = target.relative_to(repo.resolve())
    except ValueError:
        text = raw.replace("\\", "/").strip("/")
        return "" if text in ("", ".") else text
    text = rel.as_posix()
    return "" if text == "." else text


def _build_context(service: Marked, compose: Path, repo: Path) -> tuple[str, int] | None:
    if not isinstance(service.value, dict):
        return None
    build = service.value.get("build")
    if not isinstance(build, Marked):
        return None
    if isinstance(build.value, str):
        return _context_dir(compose, repo, build.value), build.line
    if isinstance(build.value, dict):
        ctx = build.value.get("context")
        if isinstance(ctx, Marked) and isinstance(ctx.value, str):
            return _context_dir(compose, repo, ctx.value), ctx.line
        return _context_dir(compose, repo, "."), build.line
    return None


def _string_field(service: Marked, key: str) -> tuple[str, int] | None:
    if not isinstance(service.value, dict):
        return None
    field = service.value.get(key)
    if isinstance(field, Marked) and isinstance(field.value, str) and field.value.strip():
        return field.value.strip(), field.line
    return None


class _Builder:
    def __init__(self, repo: Path, project_id: str, table: dict[str, list[dict]]) -> None:
        self.repo = repo
        self.project_id = project_id
        self.table = table
        self.components: dict[str, dict] = {}
        self.infra: dict[str, dict] = {}
        self.external: dict[str, dict] = {}
        self.unresolved: dict[str, dict] = {}
        self.edges: dict[tuple[str, str, str], dict] = {}
        self.by_dir: dict[str, str] = {}
        self.kind_of: dict[str, str] = {}
        self.warnings: list[str] = []
        self.files_read: list[str] = []
        self.produced: set[str] = set()
        #: Recognised files this run did not read, path → reason (GRPH-2171). A file a
        #: parser claimed but could not open lands here too, and leaves `files_read`.
        self.unread: dict[str, str] = {}
        self.commented_skipped = 0
        #: The raw-HTTP pass (GRPH-1464): source files it read, and edges it added.
        self.sources_scanned = 0
        self.raw_http_edges = 0
        # Manifest `name` → component id, for workspace: links that name a package.
        self.by_package: dict[str, str] = {}
        # Which compose services name an env variable, and which read a template
        # through `env_file:`. Every service counts, not only the ones that build a
        # component: a repo-root template is attributed from these.
        self.env_users: dict[str, set[str]] = {}
        self.env_file_users: dict[str, set[str]] = {}
        # Names each `.env.example` declares, keyed by its directory.
        self.template_names: dict[str, set[str]] = {}

    def _ids(self) -> set[str]:
        return set(self.components) | set(self.infra) | set(self.external) | set(self.unresolved)

    def _fresh(self, wanted: str) -> str:
        if wanted not in self._ids():
            return wanted
        base = f"unresolved-{wanted}"
        candidate = base
        n = 2
        while candidate in self._ids():
            candidate = f"{base}-{n}"
            n += 1
        return candidate

    def add_component(self, id_: str, directory: str, label: str, prov: dict, env: str = "") -> str:
        existing = self.by_dir.get(directory)
        if existing:
            self._note_env(self.components[existing], env)
            return existing
        id_ = id_ or (directory.rsplit("/", 1)[-1] if directory else ".")
        if id_ in self._ids():
            id_ = self._fresh(id_)
        node = {"id": id_, "dir": directory, "label": label or id_, "provenance": prov}
        if env and _IDENT.fullmatch(env):
            node["env"] = env
        self.components[id_] = node
        self.by_dir[directory] = id_
        self._produced(prov)
        return id_

    def add_infra(self, id_: str, label: str, kind: str, prov: dict, env: str = "") -> str:
        if id_ in self.components or id_ in self.external or id_ in self.unresolved:
            id_ = self._fresh(id_)
        node = self.infra.get(id_)
        if node is None:
            node = {"id": id_, "label": label or id_, "kind": kind, "provenance": prov}
            self.infra[id_] = node
            self._produced(prov)
        self.kind_of[id_] = node.get("kind") or kind
        self._note_env(node, env)
        return id_

    def add_external(self, id_: str, label: str, prov: dict, env: str = "") -> str:
        if id_ in self.components or id_ in self.infra or id_ in self.unresolved:
            id_ = self._fresh(id_)
        node = self.external.get(id_)
        if node is None:
            node = {"id": id_, "label": label or id_, "provenance": prov}
            self.external[id_] = node
            self._produced(prov)
        self._note_env(node, env)
        return id_

    def add_unresolved(self, name: str, prov: dict) -> str:
        # Reuse a node we already opened for this reference. A second file
        # naming the same missing service is one node, not two.
        for node in self.unresolved.values():
            if node["label"] == name:
                return node["id"]
        id_ = self._fresh(name)
        self.unresolved[id_] = {"id": id_, "label": name, "provenance": prov}
        self._produced(prov)
        return id_

    def add_edge(self, src: str, dst: str, protocol: str, label: str,
                 prov: dict, env: str = "", state: str = "set") -> None:
        if not src or not dst or src == dst or not protocol:
            return
        if state not in ("set", "documented"):
            state = "set"
        key = (src, dst, protocol)
        edge = self.edges.get(key)
        if edge is None:
            edge = {"from": src, "to": dst, "protocol": protocol, "label": label,
                    "provenance": prov, "provenances": [dict(prov)], "state": state}
            self.edges[key] = edge
        else:
            # The first label and provenance stay. A later rule is still in the record.
            self._remember(edge, prov)
            if state == "set":
                edge["state"] = "set"
        self._note_env(edge, env)
        self._produced(prov)

    def _remember(self, edge: dict, prov: dict) -> None:
        have = edge.setdefault("provenances", [dict(edge["provenance"])])
        if not any(
            item.get("file") == prov.get("file")
            and item.get("rule") == prov.get("rule")
            and item.get("line") == prov.get("line")
            for item in have
        ):
            have.append(dict(prov))

    def _produced(self, prov: dict) -> None:
        file = prov.get("file") if isinstance(prov, dict) else None
        if isinstance(file, str) and file:
            self.produced.add(file)

    def skip_unreadable(self, path: Path) -> None:
        """A file a parser claimed but could not open: a warning, and `unread`, not `read`."""
        rel = _rel(path, self.repo)
        self.warnings.append(f"skipped unreadable {rel}")
        if rel in self.files_read:
            self.files_read.remove(rel)
        self.unread[rel] = "unreadable: too large, not UTF-8, or could not be opened"

    def coverage(self) -> dict:
        """What was read, what produced nothing, and what was not read — posted with the
        record, so a consumer can tell a partial map from a complete one (GRPH-2171)."""
        read = sorted(set(self.files_read))
        return {
            "files_read": read,
            "produced_nothing": [name for name in read if name not in self.produced],
            "unread": [{"path": path, "reason": self.unread[path]}
                       for path in sorted(self.unread)],
            "commented_template_keys_skipped": self.commented_skipped,
            "sources_scanned": self.sources_scanned,
            "raw_http_calls_mapped": self.raw_http_edges,
        }

    def coverage_line(self) -> str:
        cov = self.coverage()
        line = (
            f"coverage: {len(cov['files_read'])} files read, "
            f"{len(cov['produced_nothing'])} produced nothing, "
            f"{len(cov['unread'])} unread, "
            f"{self.commented_skipped} commented template keys skipped; "
            f"{self.sources_scanned} source files scanned for raw HTTP calls, "
            f"{self.raw_http_edges} call(s) mapped"
        )
        for entry in cov["unread"]:
            line += f"\n  unread {entry['path']}: {entry['reason']}"
        return line

    def _note_env(self, node: dict, env: str) -> None:
        if not env or not _IDENT.fullmatch(env):
            return
        current = node.get("env") or ""
        if not current or env < current:
            node["env"] = env

    def owner(self, directory: str) -> str | None:
        best: str | None = None
        best_len = -1
        for folder, id_ in self.by_dir.items():
            if folder == directory or (folder and directory.startswith(folder + "/")) or folder == "":
                # `""` is a prefix of every directory. Prefer the longest real one,
                # and only fall back to the repo root when nothing else contains it.
                if folder == "" and directory != "":
                    length = 0
                else:
                    length = len(folder) + 1
                if length > best_len:
                    best, best_len = id_, length
        return best

    def unique_kind(self, kind: str) -> str | None:
        found = [id_ for id_, have in self.kind_of.items() if have == kind]
        if len(found) == 1:
            return found[0]
        return None

    def ensure_row_node(self, row: dict, prov: dict, env: str = "") -> str:
        """The table row's node, or the one infra of that kind when there is exactly one."""
        group = str(row.get("group") or "external")
        kind = str(row.get("kind") or "")
        node_id = str(row.get("node") or row.get("id") or "")
        label = str(row.get("label") or node_id)
        if group == "infrastructure":
            existing = self.unique_kind(kind) if kind else None
            if existing:
                self._note_env(self.infra[existing], env)
                return existing
            # A compose service already named this also counts.
            if node_id in self.infra:
                self._note_env(self.infra[node_id], env)
                return node_id
            return self.add_infra(node_id, label, kind or node_id, prov, env)
        if node_id in self.external:
            self._note_env(self.external[node_id], env)
            return node_id
        return self.add_external(node_id, label, prov, env)

    def node_for_host(self, host: str, protocol: str, prov: dict, env: str,
                      exact: dict | None) -> str:
        if host in self._ids() or host in self.kind_of:
            return host if host in self._ids() else host
        # A compose service is the thing a URL host usually names (`@db`).
        for pool in (self.components, self.infra, self.external, self.unresolved):
            if host in pool:
                self._note_env(pool[host], env)
                return host
        folded = {name.lower(): name for name in list(self.components) + list(self.infra)}
        if host.lower() in folded:
            return folded[host.lower()]
        if host in _LOCAL_HOSTS:
            if exact is not None:
                return self.ensure_row_node(exact, prov, env)
            kind = protocol if protocol in {str(r.get("kind") or "") for r in self.table["image"]} else ""
            found = self.unique_kind(kind) if kind else None
            if found:
                return found
            return self.add_infra(LOCAL_NODE, "this machine", "local", prov, env)
        row = match_domain(host, self.table["sdk"]) or match_domain(host, self.table["env"])
        if row is not None:
            return self.ensure_row_node(row, prov, env)
        if "." in host:
            return self.add_external(host, host, prov, env)
        return self.add_unresolved(host, prov)

    def apply_env_name(self, name: str, raw: str, line: int, file: str,
                       sources: list[str], rule: str, state: str = "set") -> bool:
        exact = match_env(name, self.table["env"])
        if not _interesting_env(name, raw) and exact is None:
            return False
        # `raw` is read for hosts and then dropped. It is not stored.
        # The node is opened even when no component can own the edge: a name
        # the template declares and compose never mentions is not "absent".
        hosts = literal_hosts(raw) if (
            name.endswith(("_URL", "_BASE", "_ISSUER")) or "://" in raw
        ) else []
        prov = _provenance(file, rule, line)
        targets: list[tuple[str, str]] = []
        if hosts:
            targets = [
                (protocol, self.node_for_host(host, protocol, prov, name, exact))
                for protocol, host in hosts
            ]
        elif exact is not None:
            targets = [(str(exact.get("protocol") or "tcp"),
                        self.ensure_row_node(exact, prov, name))]
        elif name.endswith(("_API_KEY", "_TOKEN", "_CLIENT_ID", "_CLIENT_SECRET")):
            targets = [("https", self._from_api_key(name, prov))]
        if not targets or not sources:
            return False
        for protocol, target in targets:
            for src in sources:
                self.add_edge(src, target, protocol, name, prov, name, state)
        return True

    def _from_api_key(self, name: str, prov: dict) -> str:
        tokens = [part for part in name.split("_") if part and part not in _ENV_NOISE]
        known: dict[str, dict] = {}
        for row in self.table["sdk"] + self.table["env"]:
            node = str(row.get("node") or "")
            if node:
                known.setdefault(node.lower(), row)
        for token in tokens:
            row = known.get(token.lower())
            if row is not None:
                return self.ensure_row_node(row, prov, name)
        node, label = _vendor_from_env(name)
        return self.add_external(node, label, prov, name)

    def resolve_internal(self, manifest: Path, dep: str, kind: str, target: str,
                         prov: dict) -> str | None:
        if kind == "file" or (kind == "workspace" and target.startswith(".")):
            directory = _inside(self.repo, manifest, target)
            if directory is None:
                # Outside the repo is not an in-repo crate that failed to resolve.
                self.warnings.append(f"{prov.get('file')}: {dep} points outside the repo")
                return None
            found = self.by_dir.get(directory)
            if found:
                return found
            return self.add_unresolved(dep, prov)
        if kind == "workspace":
            key = target if target and target not in {"*"} else dep
            found = self.by_package.get(key)
            if found:
                return found
        return self.add_unresolved(dep, prov)

    def finish(self, sha: str) -> dict:
        def nodes(pool: dict[str, dict]) -> list[dict]:
            return sorted(pool.values(), key=lambda n: (n["id"], n.get("dir", "")))

        edges = sorted(self.edges.values(),
                       key=lambda e: (e["from"], e["to"], e["protocol"], e["label"],
                                      e["provenance"].get("file", ""),
                                      e["provenance"].get("line") or 0))
        record: dict = {
            "producer_id": PRODUCER_ID,
            "producer_version": producer_version(),
            "mapped_sha": sha,
            "components": nodes(self.components),
            "infrastructure": nodes(self.infra),
            "external": nodes(self.external),
            "unresolved": nodes(self.unresolved),
            "edges": edges,
            "coverage": self.coverage(),
        }
        if self.project_id:
            record["project_id"] = self.project_id
        _refuse_leaks(record)
        return record


def _refuse_leaks(record: dict) -> None:
    def walk(value: object) -> None:
        if isinstance(value, str):
            if _LEAK.search(value):
                raise MapError("refusing to build a record that would store a URL or an env value")
        elif isinstance(value, dict):
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(record)


def _service_map(root: Marked) -> dict[str, Marked] | None:
    if not isinstance(root.value, dict):
        return None
    services = root.value.get("services")
    if not isinstance(services, Marked) or not isinstance(services.value, dict):
        return None
    return {str(name): node for name, node in services.value.items() if isinstance(node, Marked)}


def _extends(service: Marked) -> tuple[str, str, int] | None:
    if not isinstance(service.value, dict):
        return None
    ext = service.value.get("extends")
    if not isinstance(ext, Marked):
        return None
    if isinstance(ext.value, str) and ext.value.strip():
        return "", ext.value.strip(), ext.line
    if isinstance(ext.value, dict):
        file_node = ext.value.get("file")
        svc = ext.value.get("service")
        file_s = file_node.value if isinstance(file_node, Marked) and isinstance(file_node.value, str) else ""
        svc_s = svc.value if isinstance(svc, Marked) and isinstance(svc.value, str) else ""
        line = file_node.line if isinstance(file_node, Marked) else ext.line
        if file_s or svc_s:
            return file_s, svc_s, line
    return None


def _env_files(service: Marked, compose: Path, repo: Path) -> list[str]:
    """Repo-relative paths a service's `env_file:` names."""
    if not isinstance(service.value, dict):
        return []
    node = service.value.get("env_file")
    if not isinstance(node, Marked):
        return []
    items = node.value if isinstance(node.value, list) else [node]
    out: list[str] = []
    for item in items:
        if not isinstance(item, Marked):
            continue
        raw = item.value
        if isinstance(raw, dict):
            # The long form: `- path: ./x.env`.
            raw = raw.get("path").value if isinstance(raw.get("path"), Marked) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            target = (compose.parent / raw.strip().strip("'\"")).resolve()
            out.append(target.relative_to(repo.resolve()).as_posix())
        except ValueError:
            continue
    return out


def _walk_compose(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    services = _service_map(parse_yaml_subset(text))
    if services is None:
        builder.warnings.append(f"skipped {file}: no services mapping")
        return
    defined = set(services)
    for name, service in services.items():
        if not isinstance(service.value, dict):
            continue
        external = _truthy(service.value.get("external").value) if isinstance(
            service.value.get("external"), Marked) else False
        extended = _extends(service)
        prov_line = service.line
        if external or (extended is not None and extended[0]):
            # `external: true` or `extends.file` names a service this file does
            # not define. Unresolved, even when an image is also written here.
            label = (extended[1] if extended and extended[1] else name)
            line = extended[2] if extended and extended[0] else prov_line
            rule = "compose.extends" if extended and extended[0] else "compose.external"
            builder.add_unresolved(label, _provenance(file, rule, line))
            continue
        build = _build_context(service, path, builder.repo)
        image = _string_field(service, "image")
        if build is not None:
            directory, line = build
            builder.add_component(
                name, directory, name, _provenance(file, "compose.build", line))
        elif image is not None:
            ref, line = image
            row = match_image(ref, builder.table["image"])
            if row is None:
                # Named after the service, never the image. The image string is
                # not stored: an unknown registry path is not a label.
                builder.add_infra(
                    name, name, "unclassified image",
                    _provenance(file, "compose.unclassified-image", line))
            else:
                builder.add_infra(
                    name, str(row.get("label") or name), str(row.get("kind") or name),
                    _provenance(file, "compose.image", line))
        else:
            # A service with neither build nor image is still a name other
            # services can depend on. Leaving it out would make those edges dangle.
            builder.add_unresolved(name, _provenance(file, "compose.service", prov_line))

    for name, service in services.items():
        if not isinstance(service.value, dict):
            continue
        src = name if name in builder._ids() else None
        if src is None:
            # Two services can build one directory. The component keeps the
            # first service's id; this service's edges still start there.
            built = _build_context(service, path, builder.repo)
            if built is not None:
                src = builder.by_dir.get(built[0])
        if src is None:
            continue
        depends = service.value.get("depends_on")
        for dep, line in _as_names(depends if isinstance(depends, Marked) else None):
            prov = _provenance(file, "compose.depends_on", line)
            if dep not in defined:
                target = builder.add_unresolved(dep, prov)
            elif dep in builder._ids():
                target = dep
            else:
                target = builder.add_unresolved(dep, prov)
            kind = builder.kind_of.get(target, "")
            protocol = kind if kind and kind != "unclassified image" else "depends_on"
            builder.add_edge(src, target, protocol, "depends_on", prov)
        env_node = service.value.get("environment")
        for ename, raw, line in _as_env(env_node if isinstance(env_node, Marked) else None):
            for mentioned in [ename] + _INTERP.findall(raw):
                mentioned = re.split(r"[:?+-]", mentioned, maxsplit=1)[0].strip()
                if mentioned:
                    builder.env_users.setdefault(mentioned, set()).add(src)
            builder.apply_env_name(ename, raw, line, file, [src], "compose.env")
        for template in _env_files(service, path, builder.repo):
            builder.env_file_users.setdefault(template, set()).add(src)


def _walk_dockerfile(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    comp = builder.by_dir.get(directory)
    if comp is None:
        owner = builder.owner(directory)
        # The root component is a prefix of every path. A Dockerfile in its own
        # directory is that directory's deployable, not another edge of the root app.
        root_only = bool(directory) and builder.by_dir.get("") == owner
        if owner and not root_only:
            comp = owner
    if comp is None:
        label = directory.rsplit("/", 1)[-1] if directory else "."
        comp = builder.add_component(
            label, directory, label, _provenance(file, "dockerfile", 1))
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.upper().startswith("FROM "):
            parts = line.split()
            if len(parts) >= 2 and parts[1].lower() not in ("scratch",):
                row = match_image(parts[1], builder.table["image"])
                if row is not None:
                    prov = _provenance(file, "dockerfile.image", lineno)
                    target = builder.ensure_row_node(row, prov)
                    builder.add_edge(comp, target, str(row.get("protocol") or "tcp"),
                                     str(row.get("label") or ""), prov)


def _walk_manifest(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    found = packages_in(path, text)
    if not found:
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    # Exact directory first. owner() would hand a nested crate to the app that contains it.
    comp = builder.by_dir.get(directory)
    if comp is None:
        comp = builder.owner(directory)
    matched: list[tuple[dict, int]] = []
    for package, line in found:
        # A go module path (`github.com/foo/stripe`) matches on the full path
        # and on its last element, so a project row can name either.
        row = match_sdk(package, builder.table["sdk"])
        if row is None and "/" in package:
            row = match_sdk(package.rsplit("/", 1)[-1], builder.table["sdk"])
        if row is not None:
            matched.append((row, line))
    if not matched:
        return
    if comp is None:
        label = directory.rsplit("/", 1)[-1] if directory else "."
        comp = builder.add_component(
            label, directory, label, _provenance(file, "manifest", matched[0][1]))
    for row, line in matched:
        prov = _provenance(file, f"sdk.{row.get('id')}", line)
        target = builder.ensure_row_node(row, prov)
        builder.add_edge(comp, target, str(row.get("protocol") or "tcp"),
                         str(row.get("label") or ""), prov)


def _unquote_value(raw_value: str) -> str:
    raw_value = raw_value.strip()
    if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in ("'", '"'):
        return raw_value[1:-1]
    return raw_value


def _assignments_in(body: str) -> list[tuple[str, str]]:
    found = list(_ASSIGNMENTS.finditer(body))
    if not found:
        return []
    out: list[tuple[str, str]] = []
    for index, match in enumerate(found):
        start = match.end()
        end = found[index + 1].start() if index + 1 < len(found) else len(body)
        out.append((match.group(1), _unquote_value(body[start:end])))
    return out


def _template_entries(text: str) -> tuple[
        list[tuple[str, str, int, bool]], list[tuple[str, str, int]]]:
    """Assignments and, from comments only, hosts written in prose.

    Each assignment is `(name, raw_value, line, documented)`. A `# KEY=` line
    is documented. A comment that is not an assignment contributes
    `(protocol, host, line)` and nothing else — the value is not returned.
    """
    entries: list[tuple[str, str, int, bool]] = []
    prose: list[tuple[str, str, int]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            body = line[1:].strip()
            if _COMMENT_ASSIGNMENT.match(body):
                body = body[len("export "):].strip() if body.startswith("export ") else body
                for name, raw_value in _assignments_in(body):
                    entries.append((name, raw_value, lineno, True))
                continue
            for protocol, host in literal_hosts(body):
                prose.append((protocol, host, lineno))
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        assigned = _assignments_in(line)
        if not assigned and "=" in line:
            name, _, raw_value = line.partition("=")
            assigned = [(name.strip(), _unquote_value(raw_value))]
        for name, raw_value in assigned[:1]:
            if name:
                entries.append((name, raw_value, lineno, False))
    return entries, prose


def _note_template(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        return
    entries, _prose = _template_entries(text)
    names = {name for name, _raw, _line, _documented in entries}
    builder.template_names.setdefault(_rel(path.parent, builder.repo), set()).update(names)


def _root_consumers(builder: _Builder, file: str,
                    entries: list[tuple[str, str, int, bool]]) -> dict[str, list[str]] | None:
    """Per name, the compose services a repo-root template's variable belongs to.

    Any compose service counts, a plain `image:` one too. None only when no
    service names any of the template's variables or reads it: the caller then
    falls back to every component and says so. A name compose does not mention goes to
    the components whose own directory template declares it, else to the
    component at the repo root, else to nobody. The node is still drawn.
    """
    readers = builder.env_file_users.get(file, set())
    names = [name for name, raw, _line, _documented in entries
             if _interesting_env(name, raw) or match_env(name, builder.table["env"])]
    if not readers and not any(name in builder.env_users for name in names):
        return None
    root = builder.by_dir.get("")
    out: dict[str, list[str]] = {}
    for name in names:
        users = readers | builder.env_users.get(name, set())
        if not users:
            users = {builder.by_dir[folder]
                     for folder, declared in builder.template_names.items()
                     if folder and name in declared and folder in builder.by_dir}
        if not users and root:
            users = {root}
        out[name] = sorted(users)
    return out


def _walk_env_template(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    entries, prose = _template_entries(text)
    consumers: dict[str, list[str]] | None = None
    if directory == "":
        consumers = _root_consumers(builder, file, entries)
        sources = sorted(builder.components)
        if consumers is None and len(sources) > 1:
            root = builder.by_dir.get("")
            if root:
                # A monorepo's root template documents the root package. Spreading
                # it onto every crate makes one env file look like thirteen apps.
                sources = [root]
                builder.warnings.append(
                    f"{file}: no compose service names its variables or reads it; "
                    f"its names are attributed to the root component")
            else:
                builder.warnings.append(
                    f"{file}: no compose service names its variables or reads it; "
                    f"its names are attributed to every component")
    else:
        owner = builder.owner(directory)
        sources = [owner] if owner else []
    if not sources and builder.components:
        sources = sorted(builder.components)
    if not sources:
        # A template and no deployable yet: the repo root is the deployable
        # the names belong to, so the edges have somewhere to start.
        sources = [builder.add_component(
            ".", "", ".", _provenance(file, "env.template", 1))]
    for name, raw_value, lineno, documented in entries:
        named = consumers.get(name, sources) if consumers is not None else sources
        drew = builder.apply_env_name(
            name, raw_value, lineno, file, named, "env.template",
            "documented" if documented else "set")
        if documented and not drew:
            builder.commented_skipped += 1
    if directory == "":
        if consumers is not None:
            # The services that read the template own a host written in a comment.
            # The root package is the fallback when none of them do.
            prose_sources = sorted({cid for ids in consumers.values() for cid in ids})
            if not prose_sources and "" in builder.by_dir:
                prose_sources = [builder.by_dir[""]]
        elif "" in builder.by_dir:
            prose_sources = [builder.by_dir[""]]
        else:
            prose_sources = sources
    else:
        prose_sources = sources
    for protocol, host, lineno in prose:
        prov = _provenance(file, "env.comment", lineno)
        target = builder.node_for_host(host, protocol, prov, "", None)
        for src in prose_sources:
            builder.add_edge(src, target, protocol, host, prov, state="documented")


def _declare_manifest_component(builder: _Builder, path: Path) -> None:
    """Every named package manifest is a component, named from its manifest."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    name = _manifest_name(path, text)
    fallback = directory.rsplit("/", 1)[-1] if directory else "."
    if not directory and path.name.lower() == "gemfile":
        # A root Gemfile with no gemspec is the repository's own app (GRPH-2272).
        fallback = builder.repo.name or "."
    label = name or fallback
    # A Gemfile's name comes from the gemspec beside it, so no Gemfile line declares it.
    line = _line_of(text, name) if name and path.name.lower() != "gemfile" else 1
    existing = builder.by_dir.get(directory)
    if existing:
        # Compose already named this directory. The manifest still counts as read.
        builder.produced.add(file)
    else:
        existing = builder.add_component(
            label, directory, label, _provenance(file, "manifest", line))
    if name:
        builder.by_package.setdefault(name, existing)


def _walk_internal(builder: _Builder, path: Path) -> None:
    text = _read_text(path)
    if text is None:
        return
    directory = _rel(path.parent, builder.repo)
    comp = builder.by_dir.get(directory)
    if comp is None:
        return
    file = _rel(path, builder.repo)
    for dep, kind, target, line in _internal_deps(path, text):
        prov = _provenance(file, f"manifest.{kind}", line)
        dest = builder.resolve_internal(path, dep, kind, target, prov)
        if dest:
            builder.add_edge(comp, dest, "internal", dep, prov)


def _walk_deploy(builder: _Builder, path: Path) -> None:
    spec = _DEPLOY.get(path.name.lower())
    if spec is None:
        return
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    node_id, label = spec
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    prov = _provenance(file, f"deploy.{node_id}", 1)
    target = builder.add_external(node_id, label, prov)
    comp = builder.by_dir.get(directory)
    if comp is None:
        comp = builder.owner(directory)
    if comp is None:
        fallback = directory.rsplit("/", 1)[-1] if directory else "."
        comp = builder.add_component(fallback, directory, fallback, prov)
    builder.add_edge(comp, target, "https", label, prov)


def _is_k8s_manifest(path: Path) -> bool:
    """A YAML file with `apiVersion` and `kind` that is not an unrendered Helm template."""
    if not path.name.lower().endswith((".yml", ".yaml")) or path.name.lower() == "chart.yaml":
        return False
    text = _read_text(path)
    return (text is not None and "{{" not in text
            and bool(_K8S_KIND.search(text)) and bool(_K8S_API.search(text)))


def _yaml_documents(text: str) -> list[Marked]:
    """One parsed value per `---` document. Other documents are blanked, not removed, so
    every line number is the line in the file."""
    lines = text.splitlines()
    bounds = [i for i, raw in enumerate(lines) if raw.rstrip() == "---"]
    edges = [-1, *bounds, len(lines)]
    out = []
    for start, end in zip(edges, edges[1:]):
        kept = [raw if start < i < end else "" for i, raw in enumerate(lines)]
        out.append(parse_yaml_subset("\n".join(kept)))
    return out


def _field(node: Marked | None, *path: str) -> Marked | None:
    for key in path:
        if node is None or not isinstance(node.value, dict):
            return None
        node = node.value.get(key)
        if not isinstance(node, Marked):
            return None
    return node


def _text_of(node: Marked | None) -> tuple[str, int] | None:
    if node is not None and isinstance(node.value, str) and node.value.strip():
        return node.value.strip(), node.line
    return None


def _backend_services(node: Marked | None) -> list[tuple[str, int]]:
    """Every `service: {name: x}` (or `serviceName: x`) an Ingress spec names."""
    found: list[tuple[str, int]] = []
    if node is None:
        return found
    if isinstance(node.value, dict):
        for key, child in node.value.items():
            if not isinstance(child, Marked):
                continue
            if key == "service":
                name = _text_of(_field(child, "name"))
                if name:
                    found.append(name)
            elif key == "serviceName":
                name = _text_of(child)
                if name:
                    found.append(name)
            found.extend(_backend_services(child))
    elif isinstance(node.value, list):
        for item in node.value:
            found.extend(_backend_services(item))
    return found


def _container_images(node: Marked | None) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    if node is None:
        return found
    if isinstance(node.value, dict):
        for key, child in node.value.items():
            if not isinstance(child, Marked):
                continue
            if key == "image":
                image = _text_of(child)
                if image:
                    found.append(image)
            else:
                found.extend(_container_images(child))
    elif isinstance(node.value, list):
        for item in node.value:
            found.extend(_container_images(item))
    return found


_K8S_KINDS = ("Deployment", "Service", "Ingress")


def _walk_k8s(builder: _Builder, path: Path) -> None:
    """Deployment, Service and Ingress objects are infra nodes citing their file and line.

    An Ingress points at the Services it routes to; a Deployment points at what its
    container images are. Nothing is rendered or applied.
    """
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    pending: list[tuple[str, str, int, Marked]] = []
    for doc in _yaml_documents(text):
        kind = _text_of(_field(doc, "kind"))
        name = _text_of(_field(doc, "metadata", "name"))
        if kind is None or name is None or kind[0] not in _K8S_KINDS:
            continue
        pending.append((kind[0], name[0], kind[1], doc))
    for kind, name, line, _doc in pending:
        builder.add_infra(f"{kind.lower()}-{name}", name, kind.lower(),
                          _provenance(file, f"k8s.{kind.lower()}", line))
    for kind, name, line, doc in pending:
        src = f"{kind.lower()}-{name}"
        if kind == "Ingress":
            for service, sline in _backend_services(_field(doc, "spec")):
                dst = f"service-{service}"
                if dst in builder.infra:
                    builder.add_edge(src, dst, "http", service,
                                     _provenance(file, "k8s.ingress", sline))
        elif kind == "Deployment":
            for image, iline in _container_images(_field(doc, "spec")):
                row = match_image(image, builder.table["image"])
                if row is not None:
                    prov = _provenance(file, "k8s.image", iline)
                    target = builder.ensure_row_node(row, prov)
                    builder.add_edge(src, target, str(row.get("protocol") or "tcp"),
                                     str(row.get("label") or ""), prov)


def _walk_helm(builder: _Builder, path: Path) -> None:
    """A chart is a component named by Chart.yaml; its default values.yaml image is read.

    Templates are never rendered: only `name` and the values file's `image.repository`
    (or a plain `image:` string) are read.
    """
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    name = _text_of(_field(parse_yaml_subset(text), "name"))
    if name is None:
        builder.warnings.append(f"skipped {file}: no chart name")
        return
    comp = builder.by_dir.get(directory)
    if comp is None:
        comp = builder.add_component(
            name[0], directory, name[0], _provenance(file, "helm.chart", name[1]))
    builder.produced.add(file)
    values_path = path.parent / "values.yaml"
    values = _read_text(values_path)
    if values is None:
        return
    vfile = _rel(values_path, builder.repo)
    if vfile not in builder.files_read:
        builder.files_read.append(vfile)
    builder.produced.add(vfile)
    root = parse_yaml_subset(values)
    image = _field(root, "image")
    ref = _text_of(image) or _text_of(_field(image, "repository"))
    if ref is None:
        return
    row = match_image(ref[0], builder.table["image"])
    if row is not None:
        prov = _provenance(vfile, "helm.values.image", ref[1])
        target = builder.ensure_row_node(row, prov)
        builder.add_edge(comp, target, str(row.get("protocol") or "tcp"),
                         str(row.get("label") or ""), prov)


_TF_RESOURCE = re.compile(r'^[ \t]*resource\s+"([A-Za-z0-9_]+)"\s+"([^"]+)"', re.MULTILINE)
_TF_KINDS = {
    "database": (
        "aws_db_instance", "aws_rds_cluster", "aws_dynamodb_table", "aws_elasticache_cluster",
        "aws_elasticache_replication_group", "google_sql_database_instance",
        "google_spanner_instance", "google_bigtable_instance", "google_redis_instance",
        "azurerm_postgresql_server", "azurerm_postgresql_flexible_server",
        "azurerm_mysql_flexible_server", "azurerm_mssql_database", "azurerm_cosmosdb_account",
        "azurerm_redis_cache",
    ),
    "queue": (
        "aws_sqs_queue", "aws_sns_topic", "aws_kinesis_stream", "aws_mq_broker",
        "google_pubsub_topic", "azurerm_servicebus_queue", "azurerm_servicebus_topic",
        "azurerm_eventhub",
    ),
    "bucket": (
        "aws_s3_bucket", "google_storage_bucket", "azurerm_storage_container",
        "azurerm_storage_account",
    ),
}
_TF_TYPE_KIND = {rtype: kind for kind, types in _TF_KINDS.items() for rtype in types}


def _walk_terraform(builder: _Builder, path: Path) -> None:
    """Databases, queues and buckets a `.tf` file declares are infra nodes citing the line.

    The directory holding them is a component. The file is read, never planned or applied;
    resource types outside the table are not nodes.
    """
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    found = []
    for match in _TF_RESOURCE.finditer(text):
        kind = _TF_TYPE_KIND.get(match.group(1))
        if kind is not None:
            found.append((match.group(1), match.group(2), kind,
                          text.count("\n", 0, match.start()) + 1))
    if not found:
        return
    if directory not in builder.by_dir:
        label = directory.rsplit("/", 1)[-1] if directory not in ("", ".") else builder.repo.name
        builder.add_component(
            label, directory, label, _provenance(file, "terraform.module", found[0][3]))
    builder.produced.add(file)
    for rtype, name, kind, line in found:
        builder.add_infra(f"{rtype}-{name}", name, kind,
                          _provenance(file, f"terraform.{rtype}", line))


def _add_unit(builder: _Builder, id_: str, directory: str, label: str, prov: dict) -> str:
    """A component that shares its directory with siblings (one Procfile, many processes)."""
    if id_ in builder._ids():
        id_ = builder._fresh(id_)
    builder.components[id_] = {"id": id_, "dir": directory, "label": label, "provenance": prov}
    builder._produced(prov)
    return id_


_PROCFILE_LINE = re.compile(r"^([A-Za-z0-9_-]+):\s+\S")


def _walk_procfile(builder: _Builder, path: Path) -> None:
    """Each process type in a Procfile is a component citing its line."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    for number, raw in enumerate(text.splitlines(), 1):
        match = _PROCFILE_LINE.match(raw)
        if match:
            _add_unit(builder, match.group(1), directory, match.group(1),
                      _provenance(file, "procfile.process", number))
    builder.produced.add(file)


def _walk_serverless(builder: _Builder, path: Path) -> None:
    """Each function in serverless.yml is a component; the provider is an infra node."""
    text = _read_text(path)
    if text is None:
        builder.skip_unreadable(path)
        return
    file = _rel(path, builder.repo)
    directory = _rel(path.parent, builder.repo)
    root = parse_yaml_subset(text)
    provider = _text_of(_field(root, "provider", "name"))
    if provider is not None:
        builder.add_infra(f"provider-{provider[0]}", provider[0], "platform",
                          _provenance(file, "serverless.provider", provider[1]))
    functions = _field(root, "functions")
    if functions is not None and isinstance(functions.value, dict):
        for name, node in functions.value.items():
            if isinstance(node, Marked):
                _add_unit(builder, name, directory, name,
                          _provenance(file, "serverless.function", node.line))
    builder.produced.add(file)


def _sha(repo: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MapError(f"could not read HEAD ({exc.__class__.__name__})") from exc
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not sha or sha == "unknown":
        raise MapError("no commit to map; a mapped_sha of unknown is refused")
    return sha


def find_root(start: Path) -> Path:
    start = start.expanduser().resolve()
    if not start.is_dir():
        raise MapError(f"{start} is not a directory")
    try:
        proc = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return start
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return Path(proc.stdout.strip())
    return start


# ── raw HTTP calls in source (GRPH-1464, P55 §7 S4) ─────────────────────────


#: Source the raw-HTTP pass reads. Manifests, compose and templates are the parser's.
_SOURCE_SUFFIXES = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".go", ".rb",
})
#: A call into an HTTP client on the line. The URL literal must be on the same line: a
#: URL in a constant or a docstring is not a call, and guessing which variable reaches
#: which call is the agent's job, not a parser's.
_HTTP_CALL = re.compile(
    r"(?:\b(?:requests|httpx|aiohttp|urllib3?|session|client|axios|got|ky|superagent|"
    r"needle|HTTParty|Faraday|RestClient)\b[\w.]*\s*\("
    r"|\b(?:urlopen|fetch|ClientSession|AsyncClient|Request)\s*\("
    r"|\bhttp\.(?:Get|Post|PostForm|Head|NewRequest(?:WithContext)?)\s*\("
    r"|\bNet::HTTP\b|\bURI(?:\.parse)?\s*\()"
)
_URL_LITERAL = re.compile(r"[\"'`](https?)://([^/\"'`\s:?#]+)")
#: Hosts that are documentation or tests, never a service the app calls.
_EXAMPLE_HOSTS = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|invalid|test|localhost|local)$", re.IGNORECASE)
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|e2e|fixtures?|testdata)/"
    r"|(?:^|/)test_[^/]*$|_test\.(?:py|go|rb)$|\.(?:test|spec)\.[cm]?[jt]sx?$")
#: Directories that hold tests and their fixtures: nothing under them is mapped.
_TEST_DIR = re.compile(r"(?:^|/)(?:tests?|__tests__|e2e|fixtures?|testdata)/")
_SOURCE_COMMENT = re.compile(r"^\s*(?:#|//|/\*|\*)")
RAW_HTTP_RULE = "source.http-call"
RAW_HTTP_LABEL = "HTTP call"


def _is_source(path: Path, rel: str) -> bool:
    return path.suffix.lower() in _SOURCE_SUFFIXES and not _TEST_PATH.search(rel)


def raw_http_calls(text: str) -> list[tuple[int, str, str]]:
    """`(line, protocol, host)` for each URL literal on a line that calls an HTTP client.

    Only the host is kept: path, query and userinfo are dropped here, so nothing in a URL
    beyond the service it names can reach the record. Interpolated hosts (`${base}`,
    `{host}`) are not hosts and are skipped.
    """
    found: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if _SOURCE_COMMENT.match(line) or not _HTTP_CALL.search(line):
            continue
        for match in _URL_LITERAL.finditer(line):
            host = match.group(2).lower().rstrip(".")
            if not host or any(ch in host for ch in "${}<>%"):
                continue
            if host in _LOCAL_HOSTS or _EXAMPLE_HOSTS.search(host) or "." not in host:
                continue
            found.append((lineno, _SCHEME.get(match.group(1).lower(), "https"), host))
    return found


def _walk_source(builder: _Builder, path: Path, mapped: set[str]) -> int:
    """Edges for raw HTTP calls the parser could not see. Returns how many it added.

    A host the known-SDK table matches is left to the table, and a host the parser
    already put on the map (compose, a manifest, an env template) is left as the parser
    drew it: this pass adds what was missing and changes nothing that was there.
    """
    text = _read_text(path)
    if text is None:
        return 0
    file = _rel(path, builder.repo)
    calls = raw_http_calls(text)
    if not calls:
        return 0
    directory = file.rsplit("/", 1)[0] if "/" in file else ""
    owner = builder.owner(directory)
    added = 0
    for lineno, protocol, host in calls:
        if host in mapped or match_domain(host, builder.table["sdk"]) \
                or match_domain(host, builder.table["env"]):
            continue
        if owner is None:
            builder.warnings.append(
                f"{file}:{lineno}: calls {host}, and no deployable owns this file")
            continue
        prov = _provenance(file, RAW_HTTP_RULE, lineno)
        target = builder.add_external(host, host, prov)
        builder.add_edge(owner, target, protocol, RAW_HTTP_LABEL, prov)
        added += 1
    return added


def build_record(start: Path, *, project_id: str = "") -> tuple[dict, list[str], str]:
    """The record, warnings, and a coverage line.

    Two calls on the same tree return equal records. The record carries no
    timestamp and no env value. The record carries `coverage` (GRPH-2171): what
    was read, what produced nothing, and every recognised file that was not read,
    with a reason. Exit 0 with a short map is not a complete topology; a non-empty
    `unread` says the map is partial. The returned line is the same coverage for
    stderr. Source files are not in the read count.
    """
    repo = find_root(start)
    # HEAD first: the files read are HEAD's blobs, so a repo with no commit has
    # nothing to map for a reason worth naming.
    sha = _sha(repo)
    snapshot = _Snapshot.at(repo, sha)
    if snapshot is None:
        raise MapError(f"could not list the files of {sha[:12]}")
    token = _SNAPSHOT.set(snapshot)
    try:
        table = load_table(repo)
        builder = _Builder(repo, project_id.strip(), table)
        files = sorted(_iter_files(repo), key=lambda path: _rel(path, repo))
        compose: list[Path] = []
        dockerfiles: list[Path] = []
        named: list[Path] = []
        manifests: list[Path] = []
        goworks: list[Path] = []
        gradle_settings: list[Path] = []
        gradle_builds: list[Path] = []
        slns: list[Path] = []
        templates: list[Path] = []
        deploys: list[Path] = []
        charts: list[Path] = []
        k8s: list[Path] = []
        tfs: list[Path] = []
        procfiles: list[Path] = []
        serverless: list[Path] = []
        sources: list[Path] = []
        for path in files:
            rel = _rel(path, repo)
            if _is_source(path, rel):
                sources.append(path)
            if _TEST_DIR.search(rel):
                # A test fixture's package.json, Dockerfile or pom.xml is a repo shaped
                # like a project for a test to read, not a deployable of this one.
                continue
            if _is_compose(path):
                builder.files_read.append(rel)
                compose.append(path)
            elif _is_dockerfile(path):
                builder.files_read.append(rel)
                dockerfiles.append(path)
            elif _is_named_manifest(path):
                builder.files_read.append(rel)
                named.append(path)
                manifests.append(path)
            elif _is_manifest(path):
                builder.files_read.append(rel)
                manifests.append(path)
            elif path.name.lower().endswith(".sln"):
                builder.files_read.append(rel)
                slns.append(path)
            elif path.name.lower() == "go.work":
                builder.files_read.append(rel)
                goworks.append(path)
            elif path.name.lower() in _GRADLE_SETTINGS:
                builder.files_read.append(rel)
                gradle_settings.append(path)
            elif path.name.lower() in _GRADLE_BUILD:
                builder.files_read.append(rel)
                gradle_builds.append(path)
            elif _is_env_example(path):
                builder.files_read.append(rel)
                templates.append(path)
            elif _is_deploy(path):
                builder.files_read.append(rel)
                deploys.append(path)
            elif path.name.lower() == "chart.yaml":
                builder.files_read.append(rel)
                charts.append(path)
            elif path.name.lower() == "procfile":
                builder.files_read.append(rel)
                procfiles.append(path)
            elif path.name.lower() in ("serverless.yml", "serverless.yaml"):
                builder.files_read.append(rel)
                serverless.append(path)
            elif _is_k8s_manifest(path):
                builder.files_read.append(rel)
                k8s.append(path)
            elif path.name.lower().endswith(".tf"):
                builder.files_read.append(rel)
                tfs.append(path)
            else:
                reason = _unsupported_reason(path)
                if reason is not None:
                    builder.unread[rel] = reason
        # Compose first, so a service keeps the id it was given. Named manifests
        # next, so a Dockerfile in that directory attaches to the package instead
        # of naming the directory and blocking the manifest. A Dockerfile with no
        # package still becomes its own component.
        for path in compose:
            _walk_compose(builder, path)
        # uv workspaces before the generic manifest pass: a member is declared by
        # its workspace, and a directory the workspace excludes is not declared.
        uv_excluded: set[str] = set()
        for path in manifests:
            if path.name.lower() == "pyproject.toml":
                uv_excluded |= _declare_uv_workspace(builder, path)
        for path in named:
            if _rel(path.parent, repo) in uv_excluded:
                continue
            _declare_manifest_component(builder, path)
        for path in goworks:
            _declare_gowork(builder, path)
        for path in named:
            if path.name.lower() == "pom.xml":
                _declare_pom_modules(builder, path)
        for path in gradle_settings:
            _declare_gradle_settings(builder, path)
        for path in gradle_builds:
            _declare_gradle_build(builder, path)
        for path in slns:
            _declare_sln(builder, path)
        for path in charts:
            _walk_helm(builder, path)
        for path in k8s:
            _walk_k8s(builder, path)
        for path in tfs:
            _walk_terraform(builder, path)
        for path in procfiles:
            _walk_procfile(builder, path)
        for path in serverless:
            _walk_serverless(builder, path)
        for path in dockerfiles:
            _walk_dockerfile(builder, path)
        for path in manifests:
            _walk_manifest(builder, path)
        for path in named:
            _walk_internal(builder, path)
        for path in templates:
            _note_template(builder, path)
        for path in templates:
            _walk_env_template(builder, path)
        for path in deploys:
            _walk_deploy(builder, path)
        # LAST, and against a snapshot: a host any parser rule already drew stays as it drew
        # it (GRPH-1464). Hosts this pass opens are not in the snapshot, so two files calling
        # one new host are one node with two provenances, the same as the parser's edges.
        mapped = builder._ids()
        builder.sources_scanned = len(sources)
        for path in sources:
            builder.raw_http_edges += _walk_source(builder, path, mapped)
        if not (builder.components or builder.infra or builder.external or builder.unresolved):
            raise MapError(
                "nothing to map: no compose service, Dockerfile, package, or known dependency")
        return builder.finish(sha), builder.warnings, builder.coverage_line()
    finally:
        _SNAPSHOT.reset(token)
        snapshot.close()


def canonical(record: dict) -> str:
    """Byte-stable JSON. Key order is sorted; lists were sorted before this."""
    return json.dumps(record, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def _refused_coverage(exc: Exception) -> bool:
    """A server that predates GRPH-2171 refuses `coverage` as an unknown field."""
    detail = getattr(exc, "detail", "")
    if getattr(exc, "status", None) != 422 or not isinstance(detail, str):
        return False
    try:
        reasons = json.loads(detail)
    except ValueError:
        return False
    return (isinstance(reasons, list) and bool(reasons)
            and all(isinstance(r, dict) and r.get("path") == "coverage" for r in reasons))


def post_record(url: str, api_key: str, record: dict) -> dict:
    """One POST. The login session is not a project-write key, so it is not sent.

    A server older than the `coverage` field refuses the record for that field alone;
    the post is retried once without it, and the receipt says the coverage did not
    reach the server (`coverage_posted: false`) rather than passing for a full post.
    """
    from gban.client import Client, Refused

    client = Client(url, api_key=api_key)
    try:
        return client.call("POST", _POST_PATH, record)
    except Refused as exc:
        if "coverage" not in record or not _refused_coverage(exc):
            raise
    bare = {key: value for key, value in record.items() if key != "coverage"}
    receipt = client.call("POST", _POST_PATH, bare)
    if isinstance(receipt, dict):
        receipt = {**receipt, "coverage_posted": False}
    return receipt


def fetch_export(url: str, api_key: str, project_id: str, fmt: str) -> str:
    """GET the current Stack map export. Markdown is text; JSON is the body as text.

    The login session is not sent. `fmt` is `markdown` or `json`.
    """
    import urllib.error
    import urllib.request
    from urllib.parse import urlencode

    from gban.client import Refused, Unreachable

    if fmt not in ("markdown", "json"):
        raise ValueError("format must be markdown or json")
    if not url.startswith(("http://", "https://")):
        raise Unreachable(f"could not reach {url}: not an http(s) URL")
    query = urlencode({"project_id": project_id, "format": fmt})
    request = urllib.request.Request(
        url.rstrip("/") + _EXPORT_PATH + "?" + query,
        method="GET",
        headers={"X-API-Key": api_key, "Accept": "text/markdown, application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
            return response.read().decode()
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode() or ""
        detail = raw[:400]
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {}
        if isinstance(payload, dict) and payload.get("detail"):
            detail = payload["detail"] if isinstance(payload["detail"], str) else json.dumps(payload["detail"])
        raise Refused(exc.code, str(detail), "") from None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unreachable(f"could not reach {url}: {exc}") from exc


def post_snapshot(url: str, api_key: str, project_id: str) -> dict:
    """POST the current Stack map as the next snapshot. Needs a project-write key.

    The login session is not sent. An unchanged map returns the newest snapshot.
    """
    from urllib.parse import urlencode

    from gban.client import Client

    query = urlencode({"project_id": project_id})
    return Client(url, api_key=api_key).call("POST", _SNAPSHOT_PATH + "?" + query)


_EVIDENCE_PATH = "/api/specs/evidence"
_COMMIT_CHECK_PATH = "/api/specs/commit-check"


def default_branch_ref(repo: Path) -> str:
    """The remote default branch: origin/HEAD's target, else origin/main or origin/master.
    "" when none exists, so the caller can say so rather than call every commit missing."""
    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # nosec B603 B607 — fixed git argv, no shell
            ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)

    done = run("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if done.returncode == 0 and done.stdout.strip():
        return done.stdout.strip()
    for cand in ("origin/main", "origin/master"):
        if run("rev-parse", "--verify", "--quiet", cand).returncode == 0:
            return cand
    return ""


def check_commit(repo: Path, commit: str, default_ref: str) -> tuple[str, str]:
    """`(result, reason)` for one commit: `verified` when it exists and is on the default
    branch, `not_found` when the repository has no such commit, `not_on_default` otherwise.
    A commit is never passed to git as an option, so a made-up value cannot become a flag."""
    sha = (commit or "").strip()
    if not sha or sha.startswith("-"):
        return "not_found", "the commit does not exist in the repository"

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # nosec B603 B607 — fixed git argv, no shell
            ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)

    if run("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        return "not_found", "the commit does not exist in the repository"
    if run("merge-base", "--is-ancestor", sha, default_ref).returncode != 0:
        return "not_on_default", f"the commit is not on {default_ref}"
    return "verified", ""


def verify_spec_commits(url: str, api_key: str, project_id: str, repo: Path) -> list[dict]:
    """Check each live spec's recorded commit in `repo` and post what was found. Returns
    one `{slug, spec_version, commit, result, reason}` per spec that carries a commit; a
    spec with none is left as the box reports it. Raises `MapError` when the repository
    has no default branch to check against: that is not a verdict on any commit."""
    from gban.client import Client

    client = Client(url, api_key=api_key)
    got = client.call("GET", _EVIDENCE_PATH + "?" + urlencode({"project_id": project_id}))
    specs = (got or {}).get("specs") or []
    pending = [s for s in specs if (s.get("commit") or "").strip()]
    if not pending:
        return []
    ref = default_branch_ref(repo)
    if not ref:
        raise MapError("no default branch (origin/HEAD, origin/main or origin/master) "
                       "to check the commits against; fetch origin first")
    out = []
    for s in pending:
        result, reason = check_commit(repo, s["commit"], ref)
        client.call("POST", _COMMIT_CHECK_PATH, {
            "project_id": project_id, "slug": s["slug"], "spec_version": s["spec_version"],
            "commit": s["commit"], "result": result, "reason": reason})
        out.append({"slug": s["slug"], "spec_version": s["spec_version"],
                    "commit": s["commit"], "result": result, "reason": reason})
    return out
