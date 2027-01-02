"""Parsers for the structured sources of a rules import (GRPH-1949 / P92 D1).

Pure functions: file text (or forge JSON) in, findings out, in the shape
`import_runs.create_run` takes. No model reads anything here. A source a parser cannot read is
returned as *unread* with the reason, never as empty, so a run that could not see branch
protection is not reported clean. Proposals carry a `file` citation at the run's commit, so the
pipeline's citation check (the file must exist at that commit) applies unchanged.
"""
# area: cloud
from __future__ import annotations

import fnmatch
import json
import re

import httpx

from app.config import settings

#: Files whose first lines mark them generated (D1: "DO NOT EDIT" headers).
_GENERATED_HEADER = re.compile(r"do not edit|code generated|@generated|auto-?generated",
                               re.IGNORECASE)
LOCKFILES = ("uv.lock", "poetry.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
             "Cargo.lock", "Gemfile.lock", "go.sum", "composer.lock")
_FORGE_TIMEOUT = 5.0
ENGINE_RULE = "build.engine_evidence"
DONE_RULE = "merge.done_predicates"
_GITHUB_REPO = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$")


def repo_of(repo_url: str | None) -> str | None:
    """`owner/name` of a GitHub repo url (`github.com/o/r`, with or without scheme), else None."""
    m = _GITHUB_REPO.match((repo_url or "").strip())
    return m.group(1) if m else None


def unread(path: str, reason: str) -> dict:
    return {"path": path, "reason": reason}


def _cite(path: str, commit: str, lines: str = "1-1") -> list[dict]:
    return [{"kind": "file", "ref": {"path": path, "commit": commit, "lines": lines}}]


def _source(path: str, repo: str | None, commit: str) -> dict:
    out = {"path": path}
    if repo:
        out["url"] = f"https://github.com/{repo}/blob/{commit}/{path}"
    return out


def _tighten(rule_id: str, params: dict, why: str, path: str, commit: str, lines: str) -> dict:
    return {"kind": "tighten", "rule_id": rule_id, "params": params, "why": why,
            "citations": _cite(path, commit, lines)}


def _finding(bucket: str, stage: str, quote: str, path: str, repo: str | None, commit: str,
             **extra) -> dict:
    return {"bucket": bucket, "stage": stage, "quote": quote,
            "source": _source(path, repo, commit), **extra}


def owner_slug(owner: str) -> str:
    """A custom-rule slug for a CODEOWNERS owner: `@org/team-a` -> `codeowners-org-team-a`."""
    body = re.sub(r"[^a-z0-9]+", "-", owner.lower()).strip("-") or "owner"
    return ("codeowners-" + body)[:64].rstrip("-")


# ---- CODEOWNERS --------------------------------------------------------------------------

def parse_codeowners(text: str, path: str, *, commit: str, repo: str | None = None
                     ) -> tuple[list[dict], list[dict]]:
    """`(findings, unread_entries)`. A path owned by exactly one owner becomes one
    `exclusive_areas` proposal; ownership of review is guidance plus a `reviewer_property` gap.
    An entry pointing outside this repo is listed unread."""
    areas: dict[str, list[tuple[str, int]]] = {}
    skipped: list[dict] = []
    owned = 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        pattern, owners = parts[0], parts[1:]
        if "://" in pattern or pattern.startswith("..") or re.match(r"^[\w.-]+/[\w.-]+@", pattern):
            skipped.append(unread(f"{path}:{n}", "outside this project's repo"))
            continue
        if not owners:
            continue
        owned += 1
        concrete = pattern.strip("/")
        if len(owners) == 1 and concrete and not any(c in concrete for c in "*?["):
            areas.setdefault(owners[0], []).append((concrete, n))
    findings: list[dict] = []
    for owner, held in areas.items():
        lines = f"{held[0][1]}-{held[-1][1]}"
        findings.append(_finding(
            "proposed", "Plan", "; ".join(f"{p} owned only by {owner}" for p, _ in held[:5]),
            path, repo, commit,
            proposal={"kind": "new_rule", "primitive": "exclusive_areas",
                      "slug": owner_slug(owner),
                      "title": f"Areas {owner} alone owns",
                      "why": f"CODEOWNERS names {owner} as the only owner of these paths, so "
                             "one drain at a time works in each",
                      "params": {"paths": [p for p, _ in held]},
                      "citations": _cite(path, commit, lines)}))
    if owned:
        findings.append(_finding(
            "gap", "Review", f"{owned} CODEOWNERS entries name who reviews which path", path,
            repo, commit, label="review ownership",
            text="CODEOWNERS says who should review a path; no primitive binds a reviewer to "
                 "a path (`reviewer_property` takes a property, not an owner).",
            citations=_cite(path, commit)))
    return _one_engine(findings), skipped


# ---- GitHub Actions ----------------------------------------------------------------------

#: A reusable workflow or action in ANOTHER repo: `owner/repo/path...@ref`. `./...` is local
#: and `docker://` is an image. A bare published action (`actions/checkout@v4`) names no path.
_REMOTE_PATH = re.compile(r"^[\w.-]+/[\w.-]+/[^@]+@\S+$")
_TEST_RUN = re.compile(r"pytest|npm test|pnpm test|yarn test|go test|cargo test")
ENGINES = ("postgres", "mysql")


def _remote(uses: object) -> bool:
    return isinstance(uses, str) and not uses.startswith(("./", "docker://")) and \
        bool(_REMOTE_PATH.match(uses.strip()))


def _one_engine(findings: list[dict]) -> list[dict]:
    """`build.engine_evidence` has ONE engine, so the import proposes one `turn_on`: the first.
    The same engine again is dropped; another engine is a gap a person settles."""
    first: str | None = None
    out = []
    for f in findings:
        p = f.get("proposal") or {}
        if p.get("rule_id") != ENGINE_RULE:
            out.append(f)
            continue
        engine = p["params"].get("engine")
        if first is None:
            first = engine
            out.append(f)
        elif engine != first:
            out.append({k: v for k, v in f.items() if k != "proposal"} | {
                "bucket": "gap", "label": "engine evidence engine",
                "text": f"CI also runs the tests on {engine}; `{ENGINE_RULE}` takes one engine "
                        f"and this import proposes {first}.",
                "citations": p["citations"]})
    return out


def engine_path(patterns: list[str]) -> str | None:
    """The one directory every trigger pattern names, as the substring `build.engine_evidence`
    matches a touchpoint against: `db/**` -> `db/`. None when the patterns name more than one
    place, or a place that is not a directory prefix (`**/*.sql`), so a person sets it."""
    out: set[str] = set()
    for pat in patterns:
        lit = re.split(r"[*?\[]", pat, maxsplit=1)[0].lstrip("/")
        rest = pat.lstrip("/")[len(lit):]
        if not lit.endswith("/") or rest not in ("", "**", "**/*", "*"):
            return None
        out.add(lit)
    return out.pop() if len(out) == 1 else None


def parse_workflow(text: str, path: str, *, commit: str, repo: str | None = None
                   ) -> tuple[list[dict], list[dict]]:
    """A job that runs the tests against a database service is evidence the tests run on that
    engine: one `turn_on` of `build.engine_evidence` with that engine. The rule's `path` and
    `engine` declare no comparator, so a parser never proposes a CHANGED `path` (it would be
    `not_proposable`). Turning the rule on may set it: when the trigger paths name one directory
    (`db/**`), the `turn_on` carries the substring the gate matches a touchpoint against
    (`db/`), never a glob. Trigger paths that name more than that are reported as guidance.
    A reusable workflow or action that lives in another repo is listed unread, never dropped."""
    try:
        import yaml
        doc = yaml.safe_load(text)
    except ImportError:
        return [], [unread(path, "no YAML parser installed")]
    except Exception as e:  # noqa: BLE001 — malformed YAML is reported, not an empty workflow
        return [], [unread(path, f"could not parse: {str(e).splitlines()[0][:120]}")]
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return [], [unread(path, "no `jobs` mapping")]
    on = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    trig_paths: list[str] = []
    if isinstance(on, dict):
        for ev in ("pull_request", "push"):
            cfg = on.get(ev)
            if isinstance(cfg, dict) and isinstance(cfg.get("paths"), list):
                trig_paths += [p for p in cfg["paths"] if isinstance(p, str)
                               and p not in trig_paths]
    skipped: list[dict] = []
    seen: dict[str, str] = {}  # engine -> the first job that showed it
    for name, job in doc["jobs"].items():
        if not isinstance(job, dict):
            continue
        if _remote(job.get("uses")):
            skipped.append(unread(f"{path}: jobs.{name} uses {job['uses']}",
                                  "outside this project's repo"))
            continue
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
        for i, st in enumerate(steps):
            if _remote(st.get("uses")):
                skipped.append(unread(f"{path}: jobs.{name}.steps[{i}] uses {st['uses']}",
                                      "outside this project's repo"))
        services = job.get("services") if isinstance(job.get("services"), dict) else {}
        runs = " ".join(str(s.get("run", "")) for s in steps)
        if not _TEST_RUN.search(runs):
            continue
        for engine in ENGINES:
            if engine not in seen and any(
                    engine in k.lower() or engine in str(v.get("image", "")).lower()
                    for k, v in services.items() if isinstance(v, dict)):
                seen[engine] = name
    findings = []
    prefix = engine_path(trig_paths)
    for engine, name in seen.items():
        params = {"engine": engine} | ({"path": prefix} if prefix else {})
        why = f"CI job `{name}` already runs the tests on {engine}" + (
            f" for {', '.join(trig_paths)}" if prefix else "")
        findings.append(_finding(
            "proposed", "Build", f"job `{name}` runs tests against {engine}"
            + (f" for {', '.join(trig_paths)}" if prefix else ""), path, repo,
            commit, proposal={"kind": "turn_on", "rule_id": ENGINE_RULE, "params": params,
                              "why": why, "citations": _cite(path, commit)}))
        if trig_paths and not prefix:
            findings.append(_finding(
                "gap", "Build", f"job `{name}` runs on {engine} for " + ", ".join(trig_paths),
                path, repo, commit, label="engine evidence paths",
                text=f"CI runs the {engine} tests for {', '.join(trig_paths)}. "
                     f"`{ENGINE_RULE}` binds one path substring, set by a person.",
                citations=_cite(path, commit)))
    return findings, skipped


# ---- Branch protection -------------------------------------------------------------------

def parse_branch_protection(data: dict, branch: str, path: str, *, commit: str,
                            repo: str | None = None, cite_path: str | None = None
                            ) -> list[dict]:
    """Branch protection is enforced by GitHub: EXTERNAL findings. Required checks also
    propose `suite_green` as a done predicate, cited to `cite_path` (a file at the commit; the
    API answer is not a file, so with none the proposal is left out)."""
    findings = []
    reviews = (data.get("required_pull_request_reviews") or {})
    n = reviews.get("required_approving_review_count")
    if n:
        findings.append(_finding(
            "external", "Review", f"`{branch}` requires {n} approving review(s)", path, repo,
            commit, label="required reviews",
            text=f"GitHub requires {n} approving review(s) before merge on `{branch}`."))
    checks = (data.get("required_status_checks") or {})
    names = checks.get("contexts") or [c.get("context") for c in checks.get("checks") or []
                                       if isinstance(c, dict)]
    names = [c for c in names if c]
    if names:
        findings.append(_finding(
            "external", "Merge", f"`{branch}` requires checks: {', '.join(names)}", path, repo,
            commit, label="required checks",
            text="GitHub blocks merge until these checks pass: " + ", ".join(names)))
        if cite_path:
            findings.append(_finding(
                "proposed", "Merge", f"`{branch}` requires status checks", cite_path, repo,
                commit, proposal=_tighten(
                    "merge.done_predicates", {"predicates": ["suite_green"]},
                    "branch protection already requires CI checks to pass", cite_path, commit,
                    "1-1")))
    if data.get("required_linear_history", {}).get("enabled"):
        findings.append(_finding(
            "external", "Merge", f"`{branch}` requires linear history", path, repo, commit,
            label="merge method",
            text="Linear history is required, so merge commits are blocked: squash or rebase."))
    return findings


def fetch_branch_protection(repo: str, branch: str, token: str | None = None
                            ) -> tuple[dict | None, dict | None]:
    """`(protection, unread_entry)`. A token that cannot read it is unread, naming the
    permission; it is never read as "no branch protection"."""
    path = f"branch protection: {repo}@{branch}"
    token = token or settings.github_token
    if not token:
        return None, unread(path, "no GitHub token configured (needs repository permission "
                                  "`Administration: read`)")
    try:
        r = httpx.get(f"https://api.github.com/repos/{repo}/branches/{branch}/protection",
                      headers={"Accept": "application/vnd.github+json",
                               "Authorization": f"Bearer {token}"}, timeout=_FORGE_TIMEOUT)
    except httpx.HTTPError as e:
        return None, unread(path, f"could not reach GitHub: {type(e).__name__}")
    if r.status_code == 200:
        return r.json(), None
    if r.status_code in (401, 403):
        return None, unread(path, "could not read branch protection: token lacks "
                                  "admin:read (`Administration: read`)")
    if r.status_code == 404:
        # GitHub answers 404 both for "not protected" and "token cannot see it".
        return None, unread(path, "GitHub returned 404: the branch is unprotected or the "
                                  "token lacks `Administration: read`")
    return None, unread(path, f"GitHub answered {r.status_code}")


# ---- Generated-file markers --------------------------------------------------------------

def parse_gitattributes(text: str, path: str, *, commit: str, repo: str | None = None
                        ) -> list[dict]:
    globs = []
    for raw in text.splitlines():
        parts = raw.split("#", 1)[0].split()
        if len(parts) >= 2 and any(a in ("linguist-generated", "linguist-generated=true")
                                   for a in parts[1:]):
            globs.append(parts[0].lstrip("/"))
    if not globs:
        return []
    return [_finding(
        "proposed", "Build", "linguist-generated: " + ", ".join(globs[:5]), path, repo, commit,
        proposal=_tighten("build.generated_files", {"paths": globs},
                          "`.gitattributes` marks these paths linguist-generated", path, commit,
                          "1-1"))]


def generated_paths(files: dict[str, str], *, head_lines: int = 5) -> list[str]:
    """Files whose header says DO NOT EDIT, plus lockfiles present."""
    out = [p for p in files if p.rsplit("/", 1)[-1] in LOCKFILES]
    for p, body in files.items():
        if p in out or p.rsplit("/", 1)[-1] in LOCKFILES:
            continue
        if _GENERATED_HEADER.search("\n".join(body.splitlines()[:head_lines])):
            out.append(p)
    return sorted(out)


def parse_generated_markers(files: dict[str, str], *, commit: str, repo: str | None = None
                            ) -> list[dict]:
    paths = generated_paths(files)
    if not paths:
        return []
    return [_finding(
        "proposed", "Build", "generated: " + ", ".join(paths[:5]), paths[0], repo, commit,
        proposal=_tighten("build.generated_files", {"paths": paths},
                          "lockfiles and DO-NOT-EDIT headers mark these paths generated",
                          paths[0], commit, "1-5"))]


# ---- Existing agent and quality config (GRPH-2414 / P123 "Detect existing config") ----------
#
# What the repo already enforces through its own tools: a harness's permission rules and hooks,
# Cursor rules, git hooks, commit-message linting, the PR template. Graphban does not enforce
# any of it, so each is an EXTERNAL finding: recorded on the run, never filed as a proposal.
# Every finding cites its file and the lines that say it, at the run's commit. A file a parser
# cannot read is unread with the reason, never a file that says nothing.

CLAUDE_SETTINGS = ".claude/settings.json"
CURSOR_HOOKS = ".cursor/hooks.json"
PRE_COMMIT = ".pre-commit-config.yaml"
PR_TEMPLATES = (".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md",
                "pull_request_template.md", "docs/pull_request_template.md")
LEFTHOOK = ("lefthook.yml", "lefthook.yaml", ".lefthook.yml", ".lefthook.yaml",
            "lefthook-local.yml")
COMMITLINT = (".commitlintrc", ".commitlintrc.json", ".commitlintrc.yml", ".commitlintrc.yaml",
              ".commitlintrc.js", ".commitlintrc.cjs", ".commitlintrc.mjs", ".commitlintrc.ts",
              "commitlint.config.js", "commitlint.config.cjs", "commitlint.config.mjs",
              "commitlint.config.ts")
HARNESS_CONFIG = (".codex/config.toml", ".grok/config.toml", ".grok/settings.json")
AGENT_DIRS = (".claude/agents/", ".cursor/agents/", ".codex/agents/")
#: The git hooks husky and lefthook can run.
GIT_HOOKS = ("applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
             "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
             "pre-rebase", "post-checkout", "post-merge", "pre-push", "post-rewrite")


def _external(stage: str, label: str, quote: str, text: str, path: str, repo: str | None,
              commit: str, lines: str) -> dict:
    src = _source(path, repo, commit) | {"lines": lines}
    if "url" in src:
        a, _, b = lines.partition("-")
        src["url"] += f"#L{a}" + (f"-L{b}" if b and b != a else "")
    return {"bucket": "external", "stage": stage, "quote": quote[:500], "source": src,
            "label": label, "text": text[:2000], "citations": _cite(path, commit, lines)}


def _span(text: str, needles: list[str], start: int = 1) -> str:
    """`a-b`: the first and last line (from `start`) holding any of `needles`; the whole file
    when none is found, so a finding never cites a line that does not say it."""
    hits = []
    lines = text.splitlines()
    for n, line in enumerate(lines, 1):
        if n >= start and any(x and x in line for x in needles):
            hits.append(n)
    if not hits:
        return f"1-{max(len(lines), 1)}"
    return f"{hits[0]}-{hits[-1]}"


def _why(e: Exception) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0][:120]


def _jstr(s: str) -> str:
    """How `s` appears inside a JSON string, cut short enough to find on one line."""
    return json.dumps(s)[1:-1][:60]


def _json(text: str, path: str) -> tuple[object, dict | None]:
    try:
        return json.loads(text), None
    except ValueError as e:
        return None, unread(path, f"could not parse JSON: {_why(e)}")


def _yaml(text: str, path: str) -> tuple[object, dict | None]:
    try:
        import yaml
    except ImportError:
        return None, unread(path, "no YAML parser installed")
    try:
        return yaml.safe_load(text), None
    except Exception as e:  # noqa: BLE001 — malformed YAML is reported, not an empty file
        return None, unread(path, f"could not parse: {_why(e)}")


def parse_claude_settings(text: str, path: str, *, commit: str, repo: str | None = None
                          ) -> tuple[list[dict], list[dict]]:
    """`.claude/settings.json`: each permission list (allow, ask, deny) and each hook event."""
    doc, bad = _json(text, path)
    if bad:
        return [], [bad]
    if not isinstance(doc, dict):
        return [], [unread(path, "not a JSON object")]
    out = []
    perms = doc.get("permissions") if isinstance(doc.get("permissions"), dict) else {}
    for kind in ("deny", "ask", "allow"):
        rules = [r for r in perms.get(kind) or [] if isinstance(r, str)]
        if rules:
            out.append(_external(
                "Build", f"Claude permissions: {kind}", f"{kind}: " + ", ".join(rules[:10]),
                f"Claude Code {'refuses' if kind == 'deny' else 'asks before' if kind == 'ask' else 'allows without asking'}"
                f" {len(rules)} tool pattern(s): " + ", ".join(rules), path, repo, commit,
                _span(text, [f'"{r}"' for r in rules])))
    hooks = doc.get("hooks") if isinstance(doc.get("hooks"), dict) else {}
    for event, groups in hooks.items():
        cmds, raw = [], []
        for g in groups if isinstance(groups, list) else []:
            if not isinstance(g, dict):
                continue
            m = g.get("matcher")
            for h in g.get("hooks") or []:
                if isinstance(h, dict) and h.get("command"):
                    raw.append(str(h["command"]))
                    cmds.append((f"({m}) " if m else "") + raw[-1])
        if cmds:
            out.append(_external(
                "Build", f"Claude hook: {event}", f"{event}: " + "; ".join(cmds[:5]),
                f"Claude Code runs on {event}: " + "; ".join(cmds), path, repo, commit,
                _span(text, [f'"{event}"'] + [_jstr(c) for c in raw])))
    return out, []


def _front_matter(text: str) -> tuple[list[tuple[int, str]] | None, str | None]:
    """The `---` block that opens a file, as numbered lines; (None, None) when there is none,
    (None, reason) when one opens and never closes."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, None
    for n, line in enumerate(lines[1:], 2):
        if line.strip() == "---":
            return [(i, lines[i - 1]) for i in range(2, n)], None
    return None, "front matter opens with `---` and never closes"


def parse_cursor_rule(text: str, path: str, *, commit: str, repo: str | None = None
                      ) -> tuple[list[dict], list[dict]]:
    """`.cursor/rules/*.mdc` front matter: when Cursor attaches the rule (`alwaysApply`,
    `globs`). Read line by line: Cursor writes unquoted globs (`*.ts`) YAML would refuse. The
    body is prose and stays with the customer's agent."""
    fm, bad = _front_matter(text)
    if bad:
        return [], [unread(path, bad)]
    name = path.rsplit("/", 1)[-1]
    if fm is None:
        return [_external("Build", "Cursor rule", f"{name}: no front matter",
                          f"Cursor attaches `{name}` only when it is mentioned (no front "
                          "matter)", path, repo, commit, "1-1")], []
    keys: dict[str, tuple[int, str]] = {}
    for n, line in fm:
        k, sep, v = line.partition(":")
        if sep and k.strip() in ("globs", "alwaysApply", "description"):
            keys[k.strip()] = (n, v.strip().strip("'\""))
    always = keys.get("alwaysApply", (0, ""))[1].lower() == "true"
    globs = keys.get("globs", (0, ""))[1]
    if always:
        when = "on every request (`alwaysApply: true`)"
    elif globs:
        when = f"to files matching {globs}"
    elif keys.get("description", (0, ""))[1]:
        when = "when the agent judges its description relevant"
    else:
        when = "only when it is mentioned"
    used = [n for k, (n, _) in keys.items() if k in ("globs", "alwaysApply")] or \
        [fm[0][0] if fm else 1]
    quote = ", ".join(f"{k}: {v}" for k, (_, v) in keys.items() if k != "description") \
        or "front matter names no globs"
    return [_external("Build", "Cursor rule", f"{name}: {quote}",
                      f"Cursor attaches `{name}` {when}", path, repo, commit,
                      f"{min(used)}-{max(used)}")], []


def parse_cursor_hooks(text: str, path: str, *, commit: str, repo: str | None = None
                       ) -> tuple[list[dict], list[dict]]:
    """`.cursor/hooks.json`: each hook event and the commands it runs."""
    doc, bad = _json(text, path)
    if bad:
        return [], [bad]
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    if not isinstance(hooks, dict):
        return [], [unread(path, "no `hooks` object")]
    out = []
    for event, entries in hooks.items():
        cmds = [str(e["command"]) for e in entries if isinstance(e, dict) and e.get("command")] \
            if isinstance(entries, list) else []
        if cmds:
            out.append(_external(
                "Build", f"Cursor hook: {event}", f"{event}: " + "; ".join(cmds[:5]),
                f"Cursor runs on {event}: " + "; ".join(cmds), path, repo, commit,
                _span(text, [f'"{event}"'] + [_jstr(c) for c in cmds])))
    return out, []


def parse_pre_commit(text: str, path: str, *, commit: str, repo: str | None = None
                     ) -> tuple[list[dict], list[dict]]:
    """`.pre-commit-config.yaml`: the hook ids each repo entry runs before a commit."""
    doc, bad = _yaml(text, path)
    if bad:
        return [], [bad]
    if not isinstance(doc, dict) or not isinstance(doc.get("repos"), list):
        return [], [unread(path, "no `repos` list")]
    out = []
    for entry in doc["repos"]:
        if not isinstance(entry, dict):
            continue
        ids = [str(h["id"]) for h in entry.get("hooks") or [] if isinstance(h, dict)
               and h.get("id")]
        if not ids:
            continue
        src = str(entry.get("repo") or "")
        lines = _span(text, [f"id: {i}" for i in ids] + ([src] if src else []))
        out.append(_external(
            "Build", "pre-commit hooks", f"{src or 'local'}: " + ", ".join(ids),
            f"pre-commit runs {', '.join(ids)} ({src or 'local'}) before each commit",
            path, repo, commit, lines))
    return out, []


def _commands(text: str) -> list[tuple[int, str]]:
    skip = re.compile(r'^(#|\.\s|source\s|export\s|set\s|exit\b)|husky\.sh')
    return [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1)
            if line.strip() and not skip.search(line.strip())]


def parse_husky(text: str, path: str, *, commit: str, repo: str | None = None
                ) -> tuple[list[dict], list[dict]]:
    """`.husky/<git hook>`: the commands husky runs on that hook."""
    hook = path.rsplit("/", 1)[-1]
    cmds = _commands(text)
    if not cmds:
        return [_external("Build", f"husky {hook}", f"{hook}: runs no command",
                          f"husky installs a {hook} hook that runs no command", path, repo,
                          commit, "1-1")], []
    return [_external("Build", f"husky {hook}", f"{hook}: " + "; ".join(c for _, c in cmds[:5]),
                      f"husky runs on {hook}: " + "; ".join(c for _, c in cmds), path, repo,
                      commit, f"{cmds[0][0]}-{cmds[-1][0]}")], []


def parse_lefthook(text: str, path: str, *, commit: str, repo: str | None = None
                   ) -> tuple[list[dict], list[dict]]:
    """`lefthook.yml`: for each git hook, its commands, scripts and jobs."""
    doc, bad = _yaml(text, path)
    if bad:
        return [], [bad]
    if not isinstance(doc, dict):
        return [], [unread(path, "not a YAML mapping")]
    out = []
    for hook, cfg in doc.items():
        if hook not in GIT_HOOKS or not isinstance(cfg, dict):
            continue
        runs: list[str] = []
        for key in ("commands", "scripts"):
            for name, c in (cfg.get(key) or {}).items() if isinstance(cfg.get(key), dict) \
                    else []:
                run = c.get("run") if isinstance(c, dict) else None
                runs.append(f"{name}: {run}" if run else str(name))
        for j in cfg.get("jobs") or [] if isinstance(cfg.get("jobs"), list) else []:
            if isinstance(j, dict) and (j.get("run") or j.get("name")):
                runs.append(str(j.get("name") or j.get("run")))
        if runs:
            out.append(_external(
                "Build", f"lefthook {hook}", f"{hook}: " + "; ".join(runs[:5]),
                f"lefthook runs on {hook}: " + "; ".join(runs), path, repo, commit,
                _span(text, [f"{hook}:"] + [r.split(": ", 1)[0] + ":" for r in runs])))
    if not out:
        return [], [unread(path, "names no git hook with commands, scripts or jobs")]
    return out, []


_JS_EXTENDS = re.compile(r"extends\s*:\s*\[([^\]]*)\]|extends\s*:\s*['\"]([^'\"]+)['\"]")
_JS_RULE = re.compile(r"['\"]?([a-z]+(?:-[a-z]+)+)['\"]?\s*:\s*\[")


def parse_commitlint(text: str, path: str, *, commit: str, repo: str | None = None
                     ) -> tuple[list[dict], list[dict]]:
    """commitlint config: the presets it extends and the rules it sets. A JavaScript config is
    read for `extends` and rule names only; one that shows neither is unread, not empty."""
    base = path.rsplit("/", 1)[-1]
    extends: list[str] = []
    rules: list[str] = []
    if base.endswith((".js", ".cjs", ".mjs", ".ts")):
        for m in _JS_EXTENDS.finditer(text):
            extends += re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)) if m.group(1) \
                else [m.group(2)]
        body = text.split("rules", 1)[1] if "rules" in text else ""
        rules = list(dict.fromkeys(_JS_RULE.findall(body)))
        if not extends and not rules:
            return [], [unread(path, "JavaScript config: no `extends` or `rules` found "
                                     "without running it")]
    else:
        doc, bad = _json(text, path) if base.endswith(".json") or (
            base == ".commitlintrc" and text.lstrip().startswith("{")) else _yaml(text, path)
        if bad:
            return [], [bad]
        if not isinstance(doc, dict):
            return [], [unread(path, "not a mapping")]
        ext = doc.get("extends")
        extends = [ext] if isinstance(ext, str) else [str(e) for e in ext or []
                                                      if isinstance(ext, list)]
        rules = [str(r) for r in doc.get("rules") or {}] if isinstance(doc.get("rules"),
                                                                       dict) else []
    what = ([f"extends {', '.join(extends)}"] if extends else []) + \
        ([f"sets {', '.join(rules)}"] if rules else [])
    if not what:
        return [], [unread(path, "names no preset and no rule")]
    return [_external("Merge", "commit messages", "; ".join(what),
                      "commitlint checks each commit message: " + "; ".join(what), path, repo,
                      commit, _span(text, extends + rules))], []


def parse_pr_template(text: str, path: str, *, commit: str, repo: str | None = None
                      ) -> tuple[list[dict], list[dict]]:
    """The PR template: its sections and checklist items, which a reviewer is asked to fill."""
    heads = [(n, l.lstrip("#").strip()) for n, l in enumerate(text.splitlines(), 1)
             if re.match(r"^#{1,6}\s+\S", l)]
    boxes = [(n, l) for n, l in enumerate(text.splitlines(), 1)
             if re.match(r"^\s*[-*]\s+\[[ xX]\]", l)]
    if not heads and not boxes:
        n = len(text.splitlines())
        return [_external("Review", "PR template", "a template with no sections or checklist",
                          "Each pull request opens with this template", path, repo, commit,
                          f"1-{max(n, 1)}")], []
    cited = [n for n, _ in heads + boxes]
    quote = "; ".join([h for _, h in heads[:6]] + ([f"{len(boxes)} checklist item(s)"]
                                                   if boxes else []))
    return [_external("Review", "PR template", quote,
                      "Each pull request opens with sections " + ", ".join(h for _, h in heads)
                      + (f" and {len(boxes)} checklist item(s)" if boxes else ""),
                      path, repo, commit, f"{min(cited)}-{max(cited)}")], []


def parse_harness_config(text: str, path: str, *, commit: str, repo: str | None = None
                         ) -> tuple[list[dict], list[dict]]:
    """A harness's project config (`.codex/config.toml`, `.grok/config.toml` or
    `.grok/settings.json`): its MCP servers and the settings it sets."""
    harness = "Codex" if path.startswith(".codex/") else "Grok"
    if path.endswith(".toml"):
        import tomllib
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            return [], [unread(path, f"could not parse TOML: {_why(e)}")]
    else:
        doc, bad = _json(text, path)
        if bad:
            return [], [bad]
    if not isinstance(doc, dict):
        return [], [unread(path, "not a mapping")]
    servers = doc.get("mcp_servers") or doc.get("mcpServers") or {}
    servers = list(servers) if isinstance(servers, dict) else []
    settings_ = [k for k, v in doc.items() if k not in ("mcp_servers", "mcpServers")
                 and not isinstance(v, dict)]
    what = ([f"MCP servers {', '.join(servers)}"] if servers else []) + \
        ([f"sets {', '.join(settings_)}"] if settings_ else [])
    if not what:
        n = len(text.splitlines())
        return [_external("Build", f"{harness} config", "no MCP servers or settings",
                          f"{harness}'s project config sets nothing", path, repo, commit,
                          f"1-{max(n, 1)}")], []
    return [_external("Build", f"{harness} config", "; ".join(what),
                      f"{harness}'s project config: " + "; ".join(what), path, repo, commit,
                      _span(text, [f"mcp_servers.{x}]" for x in servers] + [f'"{x}"' for x in servers]
                            + [f"{k} " for k in settings_]
                            + [f'"{k}"' for k in settings_]))], []


def parse_agent_lists(paths: list[str], *, commit: str, repo: str | None = None
                      ) -> list[dict]:
    """The agents each harness's agent folder defines, by file name, cited to the first."""
    out = []
    for d in AGENT_DIRS:
        names = sorted(p for p in paths if p.startswith(d) and "/" not in p[len(d):])
        if names:
            harness = d.split("/")[0].lstrip(".").capitalize()
            out.append(_external(
                "Build", f"{harness} agents", ", ".join(n[len(d):] for n in names[:10]),
                f"{harness} agents defined in {d}: " + ", ".join(n[len(d):] for n in names),
                names[0], repo, commit, "1-1"))
    return out


def is_config_source(path: str) -> bool:
    """A path one of the agent and quality config parsers reads."""
    return config_parser(path) is not None or any(
        path.startswith(d) and "/" not in path[len(d):] and path != d for d in AGENT_DIRS)


def config_parser(path: str):
    base = path.rsplit("/", 1)[-1]
    if path == CLAUDE_SETTINGS:
        return parse_claude_settings
    if path.startswith(".cursor/rules/") and path.endswith(".mdc"):
        return parse_cursor_rule
    if path == CURSOR_HOOKS:
        return parse_cursor_hooks
    if path == PRE_COMMIT:
        return parse_pre_commit
    if path.startswith(".husky/") and path.count("/") == 1 and base in GIT_HOOKS:
        return parse_husky
    if path in LEFTHOOK:
        return parse_lefthook
    if path in COMMITLINT:
        return parse_commitlint
    if path in PR_TEMPLATES:
        return parse_pr_template
    if path in HARNESS_CONFIG:
        return parse_harness_config
    return None


# ---- Current values ----------------------------------------------------------------------

LIST_RULES = ("build.generated_files", "merge.done_predicates")


def current_params(db, project_id: str) -> dict[str, dict]:
    """The project's adopted params for the rules a parser proposes against, read once per run.
    `build.engine_evidence` also carries `_on`, whether it is already on."""
    from app.services import rule_toggles as T
    out: dict[str, dict] = {}
    for rid in (*LIST_RULES, ENGINE_RULE):
        if rid in T.LIBRARY:
            st = T.resolve(db, rid, project_id)
            # GRPH-1971: a default naming this repo's own paths is not the project's value.
            own = not T.repo_path_default(rid, st)
            out[rid] = dict(st["params"]["value"] or {}) if own else {}
            if rid == ENGINE_RULE:
                out[rid]["_on"] = bool(st["on"]["value"])
    return out


def _engine_against_current(f: dict, cur: dict) -> dict | None:
    """A `turn_on` of a rule that is already on is no difference: dropped when the engine
    matches, a gap naming both engines when it does not (the param has no comparator, so only
    a person changes it)."""
    if not cur.get("_on") or (not cur.get("path") and not cur.get("engine")):
        return f
    want, have = f["proposal"]["params"].get("engine"), cur.get("engine") or "postgres"
    want_path, have_path = f["proposal"]["params"].get("path"), cur.get("path")
    if want == have:
        if not want_path or not have_path or want_path == have_path:
            return None
        return {k: v for k, v in f.items() if k != "proposal"} | {
            "bucket": "gap", "label": "engine evidence paths",
            "text": f"CI runs the {want} tests for {want_path}; `{ENGINE_RULE}` is on for "
                    f"{have_path}. The path has no comparator, so a person changes it.",
            "citations": f["proposal"]["citations"]}
    return {k: v for k, v in f.items() if k != "proposal"} | {
        "bucket": "gap", "label": "engine evidence engine",
        "text": f"CI runs the tests on {want}; `{ENGINE_RULE}` is on with engine {have}. "
                "The engine has no comparator, so a person changes it.",
        "citations": f["proposal"]["citations"]}


def _generated_covers(entry: str, path: str) -> bool:
    """Whether an adopted `build.generated_files` entry covers `path`: the same matching the
    supervisor's undeclared-file hold uses (`gbfleet.supervisor.is_generated`) — an exact path,
    a prefix ending `/`, or a glob."""
    if path == entry or (entry.endswith("/") and path.startswith(entry)):
        return True
    return any(c in entry for c in "*?[") and fnmatch.fnmatchcase(path, entry)


def _against_current(findings: list[dict], current: dict[str, dict]) -> list[dict]:
    """A proposal replaces a list param whole, so it carries the adopted entries plus the new
    ones. One that adds nothing to what is adopted is not a difference and is dropped."""
    out = []
    for f in findings:
        p = f.get("proposal")
        cur = current.get(p.get("rule_id")) if p else None
        if cur is not None and p["rule_id"] == ENGINE_RULE:
            f = _engine_against_current(f, cur)
            if f is None:
                continue
        elif cur is not None and p["rule_id"] in LIST_RULES:
            key = "paths" if "paths" in p["params"] else "predicates"
            have = list(cur.get(key) or [])
            covered = _generated_covers if p["rule_id"] == "build.generated_files" \
                else (lambda entry, path: entry == path)
            new = [x for x in p["params"][key] if not any(covered(h, x) for h in have)]
            if not new:
                continue
            f = {**f, "proposal": {**p, "params": {key: have + new}}}
        out.append(f)
    return out


# ---- The whole read ----------------------------------------------------------------------

def read_sources(files: dict[str, str], *, commit: str, repo: str | None = None,
                 branch: str = "main", protection: dict | None = None,
                 protection_unread: dict | None = None,
                 current: dict[str, dict] | None = None) -> dict:
    """Run every parser over `files` (path -> text). Returns the body `create_run` takes:
    `sources_read`, `sources_unread`, `findings`. Prose sources are the skill's, not read here.
    A source a parser could not read is in `sources_unread` and never in `sources_read`."""
    read: list[dict] = []
    unreads: list[dict] = []
    findings: list[dict] = []
    for p, body in sorted(files.items()):
        base = p.rsplit("/", 1)[-1]
        if base == "CODEOWNERS":
            f, u = parse_codeowners(body, p, commit=commit, repo=repo)
        elif fnmatch.fnmatch(p, ".github/workflows/*.y*ml"):
            f, u = parse_workflow(body, p, commit=commit, repo=repo)
        elif base == ".gitattributes":
            f, u = parse_gitattributes(body, p, commit=commit, repo=repo), []
        elif (parser := config_parser(p)) is not None:
            f, u = parser(body, p, commit=commit, repo=repo)
        else:
            continue
        findings += f
        unreads += u
        if not any(x["path"] == p for x in u):  # unread whole, so not read
            read.append({"path": p})
    agents = parse_agent_lists(sorted(files), commit=commit, repo=repo)
    findings += agents
    read += [{"path": p} for p in sorted(files) if is_config_source(p)
             and config_parser(p) is None]
    findings = _one_engine(findings)
    gen = parse_generated_markers(files, commit=commit, repo=repo)
    if gen:
        findings += gen
        read.append({"path": gen[0]["source"]["path"]})
    if protection is not None:
        findings += parse_branch_protection(protection, branch, f"branch protection: {branch}",
                                            commit=commit, repo=repo,
                                            cite_path=next((p for p in sorted(files) if
                                                            p.startswith(".github/workflows/")),
                                                           None))
        read.append({"path": f"branch protection: {branch}"})
    elif protection_unread is not None:
        unreads.append(protection_unread)
    if current is not None:
        findings = _against_current(findings, current)
    return {"commit": commit, "sources_read": read, "sources_unread": unreads,
            "findings": findings, "clean": not unreads}
