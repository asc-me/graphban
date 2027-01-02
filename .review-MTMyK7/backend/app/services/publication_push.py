"""The publication push (GRPH-1764 / GRPH-P90 "The push").

One push of the earned set this deployment can already render. The ledger stays
the writer: a failure here changes no earned row. The committer is the
deployment id. The subject is ``Publish <manifest-hash>``. Only the named
branch is written, and only as a fast-forward. A file this deployment cannot
reproduce is left where it is.

Checks that stop the push run before any fetch, in this order: an empty earned
set (``nothing_earned``), a render that failed closed (``render_failed``), an
unreadable credential file (``no_credential``), a rule pull that is unknown
(``rules_unknown``). No fetch runs after any of those.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import os
import subprocess  # nosec B404 — argv lists only, never shell=True
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session


_RULES_PATH = "rules/decisions.json"
# A branch the admin typed. Refused here rather than handed to git, because a
# name that is also a revision expression would read a different ref than the
# one they named. A slash is a real branch. Nothing fills in ``main``.
_BRANCH_BAD = set(" ~^:?*[\\\n\t")


def push(db: Session) -> dict:
    """Push the current earned set to the configured branch.

    Returns ``{result, reason, commit?, branch?, remote?}``. ``reason`` never
    carries the credential path or its bytes. Does not record the fact — the
    caller does, so a push that was not asked for cannot look finished.
    """
    from app.services import sync_storage
    from app.services.publication_tree import (
        NOTHING_EARNED,
        RENDERED,
        RULES_UNKNOWN,
        render_deployment,
    )

    row = sync_storage._row(db)
    if row is None or not row.publish_enabled:
        return {"result": "not_run", "reason": "publishing is off"}
    target = sync_storage.publish_target(db)
    if target is None:
        return _clean(db, {"result": "unknown", "reason": "no destination"})

    rules = _rules_override(row)
    rendered = render_deployment(db, rules=rules)
    if rendered.result == NOTHING_EARNED:
        return _clean(db, {"result": "nothing_earned", "reason": ""})
    if rendered.result != RENDERED and rendered.result != RULES_UNKNOWN:
        return _clean(db, {
            "result": "render_failed",
            "reason": rendered.reason or "the render failed",
        })

    cred_problem, user, secret = _read_credential(row)
    file_mode = _file_mode(row)
    if cred_problem:
        # The path and the bytes stay out of the fact. The file was not readable,
        # so there are no bytes to leak; the path is still not named.
        return _clean(db, {"result": "no_credential", "reason": "the credential file cannot be read"})
    if rendered.result == RULES_UNKNOWN:
        return _clean(db, {
            "result": "rules_unknown",
            "reason": rendered.reason or "unspecified",
        })

    branch = str(target.get("branch") or "")
    remote = str(target.get("url") or target.get("path") or "")
    if not _branch_ok(branch) or not remote:
        return _clean(db, {"result": "unknown", "reason": "the destination is not usable"})
    if target.get("kind") == "path":
        problem = _ensure_repo(remote)
        if problem:
            return _clean(db, {"result": "unknown", "reason": problem})

    dep = _deployment_id(db)
    try:
        outcome = _publish_tree(
            remote=remote, branch=branch, files=rendered.files,
            manifest_hash=rendered.manifest_hash or "", deployment_id=dep,
            user=user, secret=secret, file_mode=file_mode,
        )
    except OSError:
        outcome = {"result": "unknown", "reason": "git is not available"}
    return _clean(db, outcome)


def _rules_override(row):
    """The pull outcome the ledger does not store. Empty means use the ledger."""
    from app.services.publication_tree import RulesPull

    state = row.rule_pull_state or ""
    if state == "unknown":
        return RulesPull(state="unknown", reason=row.rule_pull_reason or "unspecified")
    if state == "not_published":
        return RulesPull(state="not_published")
    return None


def _file_mode(row) -> bool:
    """Only a credential file blanks git's own helper and askpass.

    Mode ``git`` (and no credential set) means the credential this box's git
    already has for the remote, so an inherited helper or askpass is left in
    place for the fetch and the push.
    """
    from app.services.sync_storage import CREDENTIAL_FILE

    return (row.credential_mode or "") == CREDENTIAL_FILE


def _read_credential(row) -> tuple[str, str, str]:
    """Read a configured credential file. Git mode has no file to read.

    Returns ``(problem, username, secret)``. ``problem`` is ``no_credential``
    when the file cannot be read, else ``""``. The secret is for the git
    askpass only and is never put on a result.
    """
    from app.services.sync_storage import CREDENTIAL_FILE

    if (row.credential_mode or "") != CREDENTIAL_FILE:
        return "", "", ""
    path = row.credential_path or ""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(1_000_000)
    except OSError:
        return "no_credential", "", ""
    text = raw.decode("utf-8", "replace").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 2:
        return "", lines[0], lines[1]
    return "", "git", text


def _deployment_id(db: Session) -> str:
    from app.services.registration import deployment_id

    return deployment_id(db)


def _branch_ok(branch: str) -> bool:
    if not branch or branch.startswith(("-", "/", ".")) or branch.endswith(("/", ".", ".lock")):
        return False
    if any(ch in branch for ch in _BRANCH_BAD):
        return False
    if ".." in branch or "//" in branch or "@{" in branch:
        return False
    return True


def _ensure_repo(path: str) -> str | None:
    """A local destination that does not exist yet becomes an empty bare repo.

    A directory that already holds something else is not initialised over.
    """
    dest = Path(path)
    if (dest / "HEAD").is_file() or (dest / ".git").exists():
        return None
    if dest.exists() and any(dest.iterdir()):
        return "destination is not a git repository"
    dest.mkdir(parents=True, exist_ok=True)
    proc = _run(None, _base_env("", ""), "init", "--bare", "-q", str(dest))
    if proc.returncode != 0:
        return "destination is not a git repository"
    return None


def _publish_tree(*, remote: str, branch: str, files: dict, manifest_hash: str,
                  deployment_id: str, user: str, secret: str,
                  file_mode: bool = True) -> dict:
    base = {"branch": branch, "remote": remote}
    with tempfile.TemporaryDirectory(prefix="gb-publish-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        env = _base_env(deployment_id, "", blank_credentials=file_mode)
        ask: Path | None = None
        if user or secret:
            ask = Path(tmp) / "askpass"
            # The secret stays in the environment, not in the script.
            ask.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "*sername*) printf '%s\\n' \"$GB_GIT_USER\" ;;\n"
                "*) printf '%s\\n' \"$GB_GIT_PASS\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            ask.chmod(0o700)
            env["GIT_ASKPASS"] = str(ask)
            env["GB_GIT_USER"] = user
            env["GB_GIT_PASS"] = secret
        init = _run(None, env, "init", "-q", str(work))
        if init.returncode != 0:
            return {**base, "result": "unknown", "reason": "git could not prepare a work tree"}
        added = _run(work, env, "remote", "add", "origin", remote)
        if added.returncode != 0:
            return {**base, "result": "unknown", "reason": "git could not name the remote"}

        ref = f"refs/remotes/origin/{branch}"
        fetched = _run(
            work, env, "fetch", "origin", f"refs/heads/{branch}:{ref}",
        )
        absent = False
        if fetched.returncode != 0:
            err = fetched.stderr or ""
            if _missing_ref(err):
                absent = True
            elif _auth_rejected(err):
                return {**base, "result": "rejected", "reason": _clip(_redact_git(err))}
            else:
                return {**base, "result": "unknown", "reason": _clip(_redact_git(err) or "the fetch failed")}

        remote_blobs: dict[str, str] = {}
        tip = ""
        tip_tree = ""
        if not absent:
            remote_blobs = _ls_tree(work, env, ref)
            tip = _out(_run(work, env, "rev-parse", ref))
            tip_tree = _out(_run(work, env, "rev-parse", f"{ref}^{{tree}}"))
            if not tip or not tip_tree:
                return {**base, "result": "unknown", "reason": "the fetched branch has no tree"}

        our_tree = _write_tree(work, env, files)
        if our_tree is None:
            return {**base, "result": "unknown", "reason": "the rendered tree could not be written"}
        if not absent and our_tree == tip_tree:
            return {**base, "result": "already_published", "reason": "", "commit": tip}

        last = _last_pushed(work, env, ref if not absent else "", deployment_id)
        remote_text = {
            path: _blob_text(work, env, sha) for path, sha in remote_blobs.items()
        }
        blocked = _version_block(remote_text, files, last)
        if blocked:
            return {**base, **blocked}
        conflict = _path_conflict(remote_text, files, last)
        if conflict:
            return {**base, "result": "remote_changed", "reason": conflict}

        subject = f"Publish {manifest_hash}"
        body = _commit_body(files)
        args = ["commit-tree", our_tree, "-m", subject]
        if body:
            args.extend(["-m", body])
        if tip:
            args.extend(["-p", tip])
        # commit-tree reads the identity from the environment, which is the
        # deployment id. The machine user's name is not used.
        made = _run(work, env, *args)
        sha = _out(made)
        if made.returncode != 0 or not sha:
            return {**base, "result": "unknown", "reason": "the commit could not be made"}
        pushed = _run(work, env, "push", "origin", f"{sha}:refs/heads/{branch}")
        if pushed.returncode != 0:
            err = pushed.stderr or ""
            if _auth_rejected(err):
                return {**base, "result": "rejected", "reason": _clip(_redact_git(err))}
            if _non_ff(err):
                return {**base, "result": "remote_changed", "reason": "the remote rejected a non-fast-forward"}
            return {**base, "result": "unknown", "reason": _clip(_redact_git(err) or "the push failed")}
        return {**base, "result": "published", "reason": "", "commit": sha}


def _commit_body(files: dict) -> str:
    raw = files.get("manifest.json") or ""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    rows = doc.get("artifacts") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return ""
    return "\n".join(
        f"{row.get('id')} {row.get('content_hash')}"
        for row in rows if isinstance(row, dict)
    )


def _version_block(remote_text: dict, files: dict, last: dict) -> dict | None:
    """A remote rules version this deployment did not write and would not write.

    The version we last pushed may move forward: that file's hash is ours, so
    the new version replaces it. A third version is ``version_differs`` and the
    file stays.
    """
    remote_raw = remote_text.get(_RULES_PATH)
    render_raw = files.get(_RULES_PATH)
    if remote_raw is None or render_raw is None:
        return None
    try:
        remote_ver = json.loads(remote_raw).get("version")
        render_ver = json.loads(render_raw).get("version")
    except json.JSONDecodeError:
        return None
    if remote_ver == render_ver:
        return None
    remote_hash = _exact_hash(remote_raw)
    if last.get(_RULES_PATH) == remote_hash:
        return None
    return {
        "result": "version_differs",
        "reason": f"{_RULES_PATH} remote_version={remote_ver} render_version={render_ver}",
    }


def _path_conflict(remote_text: dict, files: dict, last: dict) -> str | None:
    """The first path whose remote bytes we can neither reproduce nor replace.

    A new path is ours to add. A remote hash equal to what we would write, or
    equal to what we last pushed, is ours to commit. Anything else stops the
    push and names the path and both hashes.
    """
    for path in sorted(set(remote_text) | set(files)):
        remote_raw = remote_text.get(path)
        render_raw = files.get(path)
        remote_hash = _exact_hash(remote_raw) if remote_raw is not None else "absent"
        render_hash = _exact_hash(render_raw) if render_raw is not None else "absent"
        last_hash = last.get(path) or "absent"
        if remote_raw is None:
            continue
        # A path the remote has and the render does not is not ours to delete.
        if render_raw is None:
            return f"{path} remote={remote_hash} last={last_hash} render=absent"
        if remote_hash == render_hash:
            continue
        if last_hash != "absent" and remote_hash == last_hash:
            continue
        return f"{path} remote={remote_hash} last={last_hash} render={render_hash}"
    return None


def _last_pushed(work: Path, env: dict, ref: str, deployment_id: str) -> dict[str, str]:
    """Content hashes from the newest commit this deployment itself wrote.

    Walks the named branch only. A history that does not contain that
    committer has no last hash, which fails closed on a file we cannot match.
    """
    if not ref:
        return {}
    log = _run(work, env, "log", ref, "--format=%H%x1f%cn")
    if log.returncode != 0:
        return {}
    sha = ""
    for line in (log.stdout or "").splitlines():
        commit, _, name = line.partition("\x1f")
        if name == deployment_id and commit:
            sha = commit
            break
    if not sha:
        return {}
    blobs = _ls_tree(work, env, sha)
    out: dict[str, str] = {}
    for path, blob in blobs.items():
        text = _blob_text(work, env, blob)
        if text is not None:
            out[path] = _exact_hash(text)
    return out


def _exact_hash(text: str) -> str:
    """``sha256:<hex>`` of the exact bytes, for comparing a remote file.

    Not ``content_hash``: that strips trailing whitespace, so a remote file whose
    only change was its line endings or its last newline would read as ours and
    be replaced.
    """
    return "sha256:" + hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _write_tree(work: Path, env: dict, files: dict) -> str | None:
    for path, text in files.items():
        dest = work / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8", newline="")
    added = _run(work, env, "add", "--all")
    if added.returncode != 0:
        return None
    tree = _out(_run(work, env, "write-tree"))
    return tree or None


def _ls_tree(work: Path, env: dict, ref: str) -> dict[str, str]:
    proc = _run(work, env, "ls-tree", "-r", "-z", ref)
    found: dict[str, str] = {}
    if proc.returncode != 0:
        return found
    for entry in (proc.stdout or "").split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3:
            found[path] = parts[2]
    return found


def _blob_text(work: Path, env: dict, sha: str) -> str | None:
    """A blob's bytes as text, with no newline translation.

    ``_run`` reads text mode, which turns CR LF into LF; a remote file whose
    only change is CR LF would then hash as ours. Undecodable bytes are kept
    as surrogates so they never hash equal to anything we render.
    """
    proc = subprocess.run(  # nosec B603 — fixed git argv list, shell stays off
        _argv(work, "cat-file", "blob", sha), env=env, capture_output=True,
        check=False, timeout=30,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "surrogateescape")


def _base_env(name: str, email_name: str, *, blank_credentials: bool = True) -> dict:
    env = os.environ.copy()
    ident = name or "deployment"
    email = f"{ident}@deployment"
    env["GIT_AUTHOR_NAME"] = ident
    env["GIT_AUTHOR_EMAIL"] = email
    env["GIT_COMMITTER_NAME"] = ident
    env["GIT_COMMITTER_EMAIL"] = email
    env["GIT_TERMINAL_PROMPT"] = "0"
    if blank_credentials:
        # In file mode an inherited helper would pop a keychain dialog, or send
        # a credential this push did not read. The file goes through askpass.
        # Git mode keeps both: that credential is the one the admin chose.
        env.pop("GIT_ASKPASS", None)
        env.pop("SSH_ASKPASS", None)
        _add_config(env, "credential.helper", "")
    del email_name
    return env


def _add_config(env: dict, key: str, value: str) -> None:
    """Append one ``-c`` style setting through the environment.

    Carried on the env rather than the argv, so the setting follows the mode
    the env was built for and an inherited GIT_CONFIG_* list is kept.
    """
    try:
        n = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        n = 0
    env[f"GIT_CONFIG_KEY_{n}"] = key
    env[f"GIT_CONFIG_VALUE_{n}"] = value
    env["GIT_CONFIG_COUNT"] = str(n + 1)


def _argv(cwd: Path | None, *args: str) -> list[str]:
    flags = ["-c", "core.autocrlf=false"]
    if cwd is not None:
        return ["git", "-C", str(cwd), *flags, *args]
    return ["git", *flags, *args]


def _run(cwd: Path | None, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # nosec B603 — fixed git argv list, shell stays off
        _argv(cwd, *args), env=env, capture_output=True, text=True, errors="replace",
        check=False, timeout=30,
    )


def _out(proc: subprocess.CompletedProcess) -> str:
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _missing_ref(text: str) -> bool:
    low = text.lower()
    return "couldn't find remote ref" in low or "could not find remote ref" in low


def _auth_rejected(text: str) -> bool:
    low = text.lower()
    needles = (
        "authentication failed",
        "authorization failed",
        "could not read username",
        "terminal prompts disabled",
        "invalid username or token",
        "access denied",
        "permission denied (publickey)",
        "returned error: 401",
        "returned error: 403",
    )
    return any(n in low for n in needles)


def _non_ff(text: str) -> bool:
    low = text.lower()
    return "non-fast-forward" in low or "[rejected]" in low or "failed to push some refs" in low


def _redact_git(text: str) -> str:
    """Drop askpass variable values if git echoed the command line."""
    kept = []
    for line in (text or "").splitlines():
        if "GB_GIT_PASS" in line or "GB_GIT_USER" in line:
            continue
        kept.append(line)
    return " ".join(kept).strip()


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text[:300]


def _clean(db: Session, outcome: dict) -> dict:
    from app.services.sync_storage import redact

    if outcome.get("reason"):
        outcome["reason"] = redact(db, str(outcome["reason"]))[:400]
    if outcome.get("error"):
        outcome["error"] = redact(db, str(outcome["error"]))[:400]
    return outcome
