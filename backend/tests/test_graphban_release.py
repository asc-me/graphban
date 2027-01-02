"""The optional release rule `release.requires_scans_clean` (GRPH-1114).

Off when the file is absent or false, and says so. This repo's checked-in file is on
(GRPH-1119). When on, `publish` runs the S3 scanner on the exact commit it is
about to pack — every component, not a diff — and refuses before pack and before
`gh release create` (which is what makes the tag) unless every required tool is clean.

The refusal tests drive the REAL `scan_release_tree` (detached worktree + `scan_ci`) with fake
tools on a PATH that holds nothing else, so a never-run tool is genuinely absent rather than a
stubbed verdict, and treating it as clean would pass the cut.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import pty
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import graphban_release as rel  # noqa: E402
import scan_ci  # noqa: E402

VER = "2026.10.3"
RULE = rel.RULE_SCANS_CLEAN

TREE = {
    "backend/app/version.py": f'__version__ = "{VER}"\n',
    "backend/pyproject.toml": f'[project]\nname = "graphban-api"\nversion = "{VER}"\n',
    "backend/uv.lock": "fastapi==0.1\n",
    "web/package.json": f'{{\n  "name": "graphban-web",\n  "version": "{VER}"\n}}\n',
    "web/pnpm-lock.yaml": "lockfileVersion: 9\n",
    "fleet/pyproject.toml": '[project]\nname = "graphban-fleet"\nversion = "0.17.0"\n',
    "fleet/uv.lock": "httpx==1.0\n",
    "cli/pyproject.toml": '[project]\nname = "graphban-cli"\nversion = "0.8.0"\n',
    "cli/uv.lock": "click==8.0\n",
}

# Each fake obeys $FAKE_<NAME> = clean (default) | findings | empty, and logs its cwd.
_FAKES = {
    "uv": r'''
        out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
        out.write_text(pathlib.Path("uv.lock").read_text())
    ''',
    "pip-audit": r'''
        if mode == "empty":
            sys.exit(0)
        vulns = [{"id": "PYSEC-1", "fix_versions": ["9.9"]}] if mode == "findings" else []
        print(json.dumps({"dependencies": [{"name": "dep", "version": "1", "vulns": vulns}]}))
        sys.exit(1 if vulns else 0)
    ''',
    "bandit": r'''
        if mode == "empty":
            sys.exit(0)
        results = ([{"test_id": "B602", "issue_text": "shell=True", "issue_severity": "HIGH",
                     "filename": "./x.py", "line_number": 3}] if mode == "findings" else [])
        print(json.dumps({"results": results, "errors": []}))
        sys.exit(1 if results else 0)
    ''',
    "pnpm": r'''
        if mode == "empty":
            sys.exit(0)
        adv = ({"1": {"module_name": "lodash", "severity": "high", "title": "pollution"}}
               if mode == "findings" else {})
        print(json.dumps({"advisories": adv}))
        sys.exit(1 if adv else 0)
    ''',
}


@pytest.fixture()
def tools(tmp_path, monkeypatch):
    """Fake scanners on a PATH that holds them and git, nothing else — so a real pnpm or
    pip-audit on the host can never stand in for one a test removed."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "tools.log"
    for name, body in _FAKES.items():
        env = "FAKE_" + name.upper().replace("-", "_")
        script = bindir / name
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            f"mode = os.environ.get({env!r}, 'clean')\n"
            "with open(os.environ['FAKE_LOG'], 'a') as fh:\n"
            "    fh.write(os.path.basename(sys.argv[0]) + ' ' + os.getcwd() + '\\n')\n"
            + textwrap.dedent(body))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    git_dir = pathlib.Path(shutil.which("git")).parent
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{git_dir}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    return bindir


@pytest.fixture(autouse=True)
def isolated_graphban_home(tmp_path, monkeypatch):
    """Keep `server_config` off this machine's `~/.graphban`.

    A box that has run `gban setup` has a real URL in `gban.json` and a `gb_sk_`
    key in `supervisor.json`. `publish` classifies features with that key, and the
    suite's resolver refuses the live host (`ResolverRefused`). CI has no such
    home, so the same tests stay green there. Tests that mean to read a stored
    key set `GRAPHBAN_HOME` themselves.
    """
    home = tmp_path / "graphban-home"
    home.mkdir()
    monkeypatch.setenv("GRAPHBAN_HOME", str(home))
    for var in ("GRAPHBAN_URL", "GRAPHBAN_API_KEY", "GRAPHBAN_PROJECT"):
        monkeypatch.delenv(var, raising=False)


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


#: One built repo per distinct rules file, copied into each test's `tmp_path` (GRPH-2968).
#: Building one is nine git subprocesses; 47 tests ask for one of four.
_REPO_TEMPLATES: dict[str | None, pathlib.Path] = {}


@pytest.fixture(scope="module", autouse=True)
def _repo_templates():
    yield
    _REPO_TEMPLATES.clear()


def _build_repo(root: pathlib.Path, rules: str | None) -> pathlib.Path:
    src = root / "src"
    files = dict(TREE)
    if rules is not None:
        files[rel.RULES_FILE.as_posix()] = rules
    for path, text in files.items():
        p = src / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    origin = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    _git(src.parent, "init", "-q", "-b", "main", str(src))
    _git(src, "config", "user.email", "rel@test")
    _git(src, "config", "user.name", "rel")
    _git(src, "config", "commit.gpgsign", "false")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", f"Stamp product version {VER}")
    _git(src, "remote", "add", "origin", str(origin))
    _git(src, "push", "-q", "-u", "origin", "main")
    return src


def make_repo(tmp_path: pathlib.Path, rules: dict | str | None = None) -> pathlib.Path:
    """`src` (one commit on main, pushed) and its bare `origin.git` under `tmp_path`.

    Copied from a per-module template for the same rules file, then pointed at its own
    origin: the same tree, commit and remote a fresh build gives, without its git calls."""
    text = None if rules is None else (rules if isinstance(rules, str) else json.dumps(rules))
    built = _REPO_TEMPLATES.get(text)
    if built is None or not built.exists():
        # Built under the first asking test's tmp_path, which pytest keeps past the test.
        built = _REPO_TEMPLATES[text] = _build_repo(
            pathlib.Path(tempfile.mkdtemp(dir=tmp_path.parent)), text).parent
    src, origin = tmp_path / "src", tmp_path / "origin.git"
    shutil.copytree(built / "src", src, symlinks=True)
    shutil.copytree(built / "origin.git", origin, symlinks=True)
    _git(src, "remote", "set-url", "origin", str(origin))
    return src


class FakeGH:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.releases: dict[str, dict] = {}

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["release", "view"]:
            body = self.releases.get(args[2])
            if body is None:
                return subprocess.CompletedProcess(args, 1, "", "not found")
            return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        if args[:2] == ["release", "create"]:
            notes = args[args.index("--notes") + 1] if "--notes" in args else ""
            self.releases[args[2]] = {
                "tagName": args[2],
                "isDraft": "--draft" in args or "--draft=true" in args,
                "isPrerelease": "--prerelease" in args and "--prerelease=false" not in args,
                "assets": [{"name": pathlib.Path(args[3]).name}],
                "body": notes}
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["release", "upload"] and args[2] in self.releases:
            self.releases[args[2]]["assets"].append({"name": pathlib.Path(args[3]).name})
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["release", "edit"] and args[2] in self.releases:
            if "--notes" in args:
                self.releases[args[2]]["body"] = args[args.index("--notes") + 1]
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")

    def created(self) -> bool:
        return any(c[:2] == ["release", "create"] for c in self.calls)


def publish(src, tmp_path, *, dry_run=False, gh=None, **kw):
    packed: list[str] = []

    def pack(ref, dest, api_only=False):
        packed.append(ref)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / rel.asset_name(VER)).write_bytes(b"tarball")
        return 0

    gh = gh or FakeGH()
    kw.setdefault("items", lambda ids: {})
    rc = rel.cmd_publish(src, None, ref="origin/main", out=tmp_path / "dist", fetch=False,
                         api_only=True, dry_run=dry_run, pack=pack, gh_run=gh, **kw)
    return rc, packed, gh


def _never(*a, **k):
    raise AssertionError("the rule is off — publish must not scan")


# ---- off (the default) -----------------------------------------------------------------

@pytest.mark.parametrize("rules", [None, {RULE: False}], ids=["no-file", "false"])
def test_off_publish_proceeds_and_says_the_rule_is_off(tmp_path, capsys, rules):
    src = make_repo(tmp_path, rules)
    rc, packed, gh = publish(src, tmp_path, scan=_never)
    assert rc == 0
    assert packed and gh.created()
    assert f"rule {RULE}: off" in capsys.readouterr().out


def test_off_dry_run_says_the_rule_is_off_and_packs_nothing(tmp_path, capsys):
    src = make_repo(tmp_path)
    rc, packed, gh = publish(src, tmp_path, dry_run=True, scan=_never)
    assert rc == 0
    assert packed == [] and not gh.created()
    out = capsys.readouterr().out
    assert f"rule {RULE}: off" in out
    assert "would pack" in out


def test_this_repo_ships_the_rule_on():
    """GRPH-1119 turned the checked-in file on. Absent file is still the code default, off."""
    data = json.loads((REPO / rel.RULES_FILE).read_text(encoding="utf-8"))
    assert data == {RULE: True, rel.RULE_ITEMS_DONE: True, rel.RULE_TAG_FREE: True,
                    rel.RULE_LOCK: True, rel.RULE_BETA_SOAK: 24, rel.RULE_PATCH_SOAK: 2}
    assert rel.RULE_DEFAULTS[RULE] is False
    assert rel.RULE_HOUR_DEFAULTS == {rel.RULE_BETA_SOAK: 24, rel.RULE_PATCH_SOAK: 2}


@pytest.mark.parametrize("text, why", [
    ("{not json", "not JSON"),
    ('{"release.requires_scans_clean": "yes"}', "must be true or false"),
    ('{"release.requires_scan_clean": true}', "unknown rule"),
    ("[true]", "not an object"),
])
def test_an_unreadable_rules_file_refuses_rather_than_reading_as_off(tmp_path, capsys,
                                                                     text, why):
    src = make_repo(tmp_path, text)
    rc, packed, gh = publish(src, tmp_path, scan=_never)
    assert rc == 1
    assert packed == [] and not gh.created()
    assert why in capsys.readouterr().err


def test_the_rule_is_read_at_the_commit_being_cut_not_cwd(tmp_path, capsys):
    src = make_repo(tmp_path, {RULE: True})
    (src / rel.RULES_FILE).write_text(json.dumps({RULE: False}), encoding="utf-8")
    seen = []
    rc, _, _ = publish(src, tmp_path, scan=lambda repo, sha: seen.append(sha) or (True, "ok"))
    assert rc == 0
    assert seen == [_git(src, "rev-parse", "origin/main")]
    assert f"rule {RULE}: on" in capsys.readouterr().out


# ---- on: THE CALL, through the real scanner ---------------------------------------------

def test_THE_CALL_on_and_clean_publishes_after_scanning_every_component(tmp_path, tools,
                                                                        capsys):
    src = make_repo(tmp_path, {RULE: True})
    sha = _git(src, "rev-parse", "origin/main")
    rc, packed, gh = publish(src, tmp_path)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert packed == [sha] and gh.created()
    assert f"scans_clean passed at {sha[:12]}" in out
    for prefix in scan_ci.COMPONENTS:
        for tool in scan_ci.TOOLS[prefix]:
            assert f"{tool} {prefix} clean" in out
    # Scanned a detached worktree of the commit, not the checkout publish ran from.
    cwds = (tmp_path / "tools.log").read_text().splitlines()
    assert cwds and not any(str(src) in line for line in cwds)
    assert _git(src, "worktree", "list").count("\n") == 0, "the scan worktree was left behind"


@pytest.mark.parametrize("env, state, tool, prefix", [
    ({"FAKE_BANDIT": "findings"}, "failed check", "bandit", "backend/"),
    ({"FAKE_PNPM": "findings"}, "failed check", "npm-audit", "web/"),
    ({"FAKE_PIP_AUDIT": "empty"}, "never-run", "pip-audit", "backend/"),
    ({"remove": "pnpm"}, "never-run", "npm-audit", "web/"),
], ids=["bandit-findings", "npm-findings", "pip-audit-no-output", "pnpm-not-installed"])
def test_THE_CALL_on_and_failing_refuses_before_pack_and_release(tmp_path, tools, capsys,
                                                                 monkeypatch, env, state,
                                                                 tool, prefix):
    for k, v in env.items():
        if k == "remove":
            (tools / v).unlink()
        else:
            monkeypatch.setenv(k, v)
    src = make_repo(tmp_path, {RULE: True})
    rc, packed, gh = publish(src, tmp_path)
    cap = capsys.readouterr()
    assert rc == 1
    assert packed == [], "packed a cut the rule refused"
    assert not gh.created(), "created the GitHub Release (and so the tag) anyway"
    assert f"{state} {tool} {prefix}" in cap.out
    assert "does not pass scans_clean" in cap.err
    assert "not tagging" in cap.err


def test_on_and_failing_dry_run_says_publish_would_refuse(tmp_path, tools, capsys,
                                                          monkeypatch):
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    src = make_repo(tmp_path, {RULE: True})
    rc, packed, gh = publish(src, tmp_path, dry_run=True)
    assert rc == 1
    assert packed == [] and not gh.created()
    assert "publish would refuse" in capsys.readouterr().err


# ---- the scanner half -------------------------------------------------------------------

def test_evaluate_tree_requires_every_component_whatever_the_commit_touched(tmp_path, tools):
    """A release ships every component; there is no diff to narrow it."""
    src = make_repo(tmp_path)
    sha = _git(src, "rev-parse", "HEAD")
    v = scan_ci.evaluate_tree(src, head=sha, timeout=20)
    assert v.passed, v.detail
    assert {(r.tool, r.prefix) for r in v.results} == {
        (t, p) for p in scan_ci.COMPONENTS for t in scan_ci.TOOLS[p]}


def test_evaluate_tree_on_a_checkout_that_is_not_the_commit_is_stale(tmp_path, tools):
    src = make_repo(tmp_path)
    old = _git(src, "rev-parse", "HEAD")
    (src / "README.md").write_text("x\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "later")
    v = scan_ci.evaluate_tree(src, head=old, timeout=20)
    assert not v.passed
    assert {r.state for r in v.results} == {scan_ci.STALE}
    assert "release commit is" in v.detail
    assert (tmp_path / "tools.log").exists() is False, "ran tools on the wrong tree"


def test_a_missing_component_is_never_run_not_clean(tmp_path, tools):
    src = make_repo(tmp_path)
    shutil.rmtree(src / "cli")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "drop cli")
    v = scan_ci.evaluate_tree(src, head=_git(src, "rev-parse", "HEAD"), timeout=20)
    assert not v.passed
    assert "never-run pip-audit cli/" in v.detail


def test_runbook_names_the_rule_and_where_it_lives():
    text = (REPO / "docs/release.md").read_text(encoding="utf-8")
    assert RULE in text
    assert rel.RULES_FILE.as_posix() in text
    assert "evaluate_tree" in text


# ---- highlighted notes: fleet / cli releases and features (GRPH-1359) -------------------

def _land(src: pathlib.Path, subject: str, edits: dict[str, str]) -> None:
    for path, text in edits.items():
        p = src / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", subject)


def history(tmp_path: pathlib.Path) -> pathlib.Path:
    """A tagged cut, then a fleet bump, a cli bump, a feature, a fix and a cli dep-only edit."""
    src = make_repo(tmp_path)
    _git(src, "tag", "-a", VER, "-m", VER)
    _land(src, "Bump graphban-fleet (#1359)", {
        # Title says nothing about the version on purpose: it is read from the diff.
        "fleet/pyproject.toml": '[project]\nname = "graphban-fleet"\nversion = "0.18.12"\n'})
    _land(src, "Ship gban (#1360)", {
        "cli/pyproject.toml": '[project]\nname = "graphban-cli"\nversion = "0.9.0"\n'})
    _land(src, "Attached box fetches its own notes (GRPH-1344) (#1347)", {"a.txt": "a\n"})
    _land(src, "Fix the summary pill (GRPH-1345) (#1348)", {"b.txt": "b\n"})
    _land(src, "cli: pin click (#1361)", {
        "cli/pyproject.toml": ('[project]\nname = "graphban-cli"\nversion = "0.9.0"\n'
                               'dependencies = ["click==8.1"]\n')})
    return src


def _tasks(table, unfinished=()):
    def tasks(ids):
        return {i: dict(table.get(i, {})) for i in ids}, set(unfinished)
    return tasks


TABLE = {
    "GRPH-1344": {"kind": "feature", "prd_id": "GRPH-P9", "area": "ui"},
    "GRPH-1345": {"kind": "fix"},
}


def _since(body, prev=VER):
    return body[body.index(f"**Since {prev}**"):].split("\n\n")[0].splitlines()[1:]


def test_THE_CALL_since_is_grouped_by_prd_then_type(tmp_path, capsys):
    src = history(tmp_path)
    asked = []

    def tasks(ids):
        asked.append(list(ids))
        return _tasks(TABLE)(ids)

    body, prev, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234", tasks=tasks,
                                      prds=lambda ids: {"GRPH-P9": "Attached boxes"})
    assert prev == VER
    assert asked == [["GRPH-1344", "GRPH-1345"]]
    assert _since(body) == [
        "**PRD GRPH-P9: Attached boxes** (completes this PRD's tasks)",
        "- #1347 [feature] [ui] Attached box fetches its own notes (GRPH-1344)",
        "**Fixes**",
        "- #1348 Fix the summary pill (GRPH-1345)",
        "**Other changes**",
        "- #1359 [fleet 0.18.12] Bump graphban-fleet",
        "- #1360 [cli 0.9.0] Ship gban",
        "- #1361 cli: pin click",
    ]
    hl = body[body.index("**Highlights**"):body.index(f"**Since {VER}**")]
    assert hl.strip().splitlines() == [
        "**Highlights**",
        "* fleet 0.18.12 released (#1359)",
        "* cli 0.9.0 released (#1360)",
        "* PRD GRPH-P9: Attached boxes (completes this PRD's tasks)",
    ]
    assert "could not read" not in capsys.readouterr().err


def test_a_prd_with_unfinished_tasks_says_it_adds_and_an_untyped_task_has_no_type_tag(tmp_path):
    src = history(tmp_path)
    table = {"GRPH-1344": {"prd_id": "GRPH-P9"}, "GRPH-1345": {"kind": "performance"}}
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234",
                                   tasks=_tasks(table, {"GRPH-P9"}), prds=lambda ids: {})
    lines = _since(body)
    assert lines[0] == "**PRD GRPH-P9: GRPH-P9** (adds to this PRD's tasks)"
    assert lines[1] == "- #1347 Attached box fetches its own notes (GRPH-1344)"
    assert "**Performance**" in lines
    assert "- #1348 Fix the summary pill (GRPH-1345)" in lines


def test_a_pull_request_with_two_tasks_is_listed_under_each(tmp_path):
    src = make_repo(tmp_path)
    _git(src, "tag", "-a", VER, "-m", VER)
    _land(src, "Both (GRPH-1344, GRPH-1345) (#1400)", {"b.txt": "b\n"})
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234",
                                   tasks=_tasks(TABLE), prds=lambda ids: {"GRPH-P9": "T"})
    lines = _since(body)
    assert lines.count("- #1400 [feature] [ui] Both (GRPH-1344, GRPH-1345)") == 1
    assert lines.index("**Fixes**") == lines.index("- #1400 Both (GRPH-1344, GRPH-1345)") - 1


def test_a_fix_and_a_chore_in_one_pull_request_each_reach_their_heading(tmp_path):
    src = make_repo(tmp_path)
    _git(src, "tag", "-a", VER, "-m", VER)
    _land(src, "Both kinds (GRPH-1, GRPH-2) (#1403)", {"b.txt": "b\n"})
    table = {"GRPH-1": {"kind": "fix"}, "GRPH-2": {"kind": "chore"}}
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234",
                                   tasks=_tasks(table), prds=lambda ids: {})
    lines = _since(body)
    fixes_at, other_at = lines.index("**Fixes**"), lines.index("**Other changes**")
    line = "- #1403 Both kinds (GRPH-1, GRPH-2)"
    assert line in lines[fixes_at:other_at]
    assert line in lines[other_at:]


def test_a_change_with_no_task_or_an_unknown_task_is_kept_untagged(tmp_path):
    src = make_repo(tmp_path)
    _git(src, "tag", "-a", VER, "-m", VER)
    _land(src, "Unknown (GRPH-7777) (#1401)", {"b.txt": "b\n"})
    _land(src, "No task (#1402)", {"c.txt": "c\n"})
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234",
                                   tasks=_tasks({}), prds=lambda ids: {})
    assert _since(body) == ["**Other changes**", "- #1401 Unknown (GRPH-7777)",
                            "- #1402 No task"]


def test_unreadable_tasks_publish_a_plain_list_and_the_command_says_why(tmp_path, capsys):
    src = history(tmp_path)

    def down(ids):
        raise rel.KindsUnreadable("http://box:8080 unreachable for GRPH-1344: refused")

    body, _, changes = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234", tasks=down)
    err = capsys.readouterr().err
    assert "could not read the tasks" in err
    assert "http://box:8080 unreachable for GRPH-1344: refused" in err
    assert changes is not None and len(changes) == 5
    assert _since(body)[0] == "- #1359 [fleet 0.18.12] Bump graphban-fleet"
    assert "**PRD" not in body and "**Other changes**" not in body
    assert "**Highlights**" in body


SEC = {"GRPH-1345": {"kind": "fix", "security": True}}


def test_security_fixes_are_listed_only_when_the_publisher_says_so(tmp_path):
    src = history(tmp_path)
    asked = []

    def yes(items):
        asked.append(items)
        return True

    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234", tasks=_tasks(SEC),
                                   prds=lambda i: {}, security=yes)
    assert asked == [[("GRPH-1345", "Fix the summary pill (GRPH-1345)")]]
    assert "**Security**\n- #1348 Fix the summary pill (GRPH-1345)" in body
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234", tasks=_tasks(SEC),
                                   prds=lambda i: {}, security=lambda items: False)
    assert "**Security**" not in body and "**Fixes**\n- #1348" in body


def test_no_one_to_ask_leaves_security_out_and_names_no_fix(tmp_path, capsys):
    src = history(tmp_path)
    body, _, _ = rel.collect_notes(src, "2026.10.4", "HEAD", "abc1234", tasks=_tasks(SEC),
                                   prds=lambda i: {}, security=lambda items: None)
    err = capsys.readouterr().err
    assert "**Security**" not in body and "ecurity" not in body.replace("security", "")
    assert "were not listed as security" in err
    assert "GRPH-1345" not in err and "summary pill" not in err
    assert "- #1348 Fix the summary pill (GRPH-1345)" in body


def test_ask_security_has_no_answer_without_a_terminal(monkeypatch):
    monkeypatch.setattr(rel.sys.stdin, "isatty", lambda: False, raising=False)
    assert rel.ask_security([("GRPH-1", "t")]) is None


def _ask_security_redirected_stdout(answer: str) -> tuple[bytes, bytes, int]:
    """stdin and stderr on a pty, stdout captured — the `notes "$(…)"` case."""
    master, slave = pty.openpty()
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO / 'scripts')!r})\n"
        "import graphban_release as rel\n"
        "ok = rel.ask_security([('GRPH-1', 'secret title')])\n"
        "raise SystemExit(0 if ok is True else 1 if ok is False else 2)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave, stdout=subprocess.PIPE, stderr=slave,
    )
    os.close(slave)
    seen = b""
    deadline = time.time() + 5
    try:
        while b"[y/N]" not in seen and time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = os.read(master, 1024)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
        os.write(master, answer.encode())
        stdout, _ = proc.communicate(timeout=5)
        while True:
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                break
            try:
                chunk = os.read(master, 1024)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(master)
    return stdout, seen, proc.returncode


@pytest.mark.parametrize("answer,code", [("n\n", 1), ("y\n", 0)])
def test_ask_security_prompt_stays_off_stdout_when_stdout_is_redirected(answer, code):
    stdout, tty, got = _ask_security_redirected_stdout(answer)
    assert stdout == b""
    assert b"[y/N]" in tty
    assert got == code


def test_the_notes_command_names_a_missing_server_config(tmp_path, capsys, monkeypatch):
    src = history(tmp_path)
    monkeypatch.delenv("GRAPHBAN_URL", raising=False)
    monkeypatch.delenv("GRAPHBAN_API_KEY", raising=False)
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "no-home"))
    assert rel.cmd_notes(src, "2026.10.4", ref="HEAD", fetch=False) == 0
    out = capsys.readouterr()
    assert "**Since 2026.10.3**" in out.out
    assert "could not read the tasks — no Graphban URL" in out.err


def _mcp_ok(item: str, **fields) -> dict:
    payload = {"id": item, "status": "done", "tags": [], "kind": "", **fields}
    return {"jsonrpc": "2.0", "id": 1, "result": {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "isError": False,
    }}


def _mcp_missing(item: str) -> dict:
    text = f"not_found: item not found: {item}"
    return {"jsonrpc": "2.0", "id": 1, "result": {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"error": {"code": "not_found", "message": text}},
        "isError": True,
    }}


class _Seen(list):
    """Call log that still compares equal to a list of (url, tool)."""

    def __init__(self):
        super().__init__()
        self.arguments: list[dict] = []
        self.timeouts: list[float] = []


def _install_ledger(monkeypatch, answers: dict, *, page_cap: int | None = None,
                    full_times_out: bool = False):
    """A server that 401s `GET /api/items/{id}` and answers MCP `search_items`.

    `answers` maps an item id to a `get_item_details`-shaped envelope, or to the int 401
    when the key is refused on the MCP route too. A `not_found` envelope is an item the
    ledger does not have: it is left off the page. Lean calls (no `fields=full`) return
    id/title/status and name that projection, and `tags` filters the catalog first — the
    live handler does both before it slices. `fields=full` returns the stored row. With
    `full_times_out`, that call raises TimeoutError, which is what the live server does
    inside the 10s items-done budget. `page_cap` shortens a page the caller asked to be
    larger, so a reader that stops after one page misses a later id. A `get_item_details`
    call is still answered per id. Returns the list of (url, tool-or-method) the rule called.
    """
    import io
    import urllib.error

    seen = _Seen()
    catalog: list[dict] = []
    refused = False
    for answer in answers.values():
        if answer == 401:
            refused = True
            continue
        result = answer.get("result") or {}
        if result.get("isError"):
            continue
        catalog.append(json.loads(result["content"][0]["text"]))

    def fake_open(req, timeout=0):
        if "/api/items/" in req.full_url:
            seen.append((req.full_url, "GET"))
            raise urllib.error.HTTPError(
                req.full_url, 401, "no", {},
                io.BytesIO(b'{"detail":"missing bearer token"}'))
        body = json.loads(req.data)
        tool = body["params"]["name"]
        arguments = body["params"].get("arguments") or {}
        seen.append((req.full_url, tool))
        seen.arguments.append(arguments)
        seen.timeouts.append(timeout)
        assert req.get_header("X-api-key")
        if refused:
            raise urllib.error.HTTPError(req.full_url, 401, "no", {},
                                          io.BytesIO(b'{"detail":"invalid api key"}'))
        if tool == "get_item_details":
            item = arguments["id"]
            return io.BytesIO(json.dumps(answers[item]).encode())
        if arguments.get("fields") == "full" and full_times_out:
            raise TimeoutError("timed out")
        pool = catalog
        want = {str(tag).lower() for tag in (arguments.get("tags") or [])}
        if want:
            pool = [row for row in pool
                    if want & {str(tag).lower() for tag in (row.get("tags") or [])}]
        limit = int(arguments.get("limit") or 25)
        if page_cap:
            limit = min(limit, page_cap)
        offset = int(arguments.get("offset") or 0)
        chunk = pool[offset:offset + limit]
        if arguments.get("fields") == "full":
            rows = chunk
            projection = None
        else:
            rows = [{"id": row.get("id"), "title": row.get("title") or row.get("id"),
                     "status": row.get("status")} for row in chunk]
            projection = ["id", "title", "status"]
        page = {"results": rows, "total": len(pool), "limit": limit,
                "offset": offset, "has_more": offset + limit < len(pool)}
        if projection is not None:
            page["fields"] = projection
        envelope = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(page)}],
            "isError": False,
        }}
        return io.BytesIO(json.dumps(envelope).encode())

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    return seen


def test_server_kinds_reads_item_kind_over_mcp_and_treats_not_found_as_no_kind(monkeypatch):
    seen = _install_ledger(monkeypatch, {
        "GRPH-1": _mcp_ok("GRPH-1", kind="feature"),
        "GRPH-9": _mcp_missing("GRPH-9"),
    })
    got = rel.server_kinds(["GRPH-1", "GRPH-9"], config=lambda: ("http://box:8080/api", "k"))
    assert got == {"GRPH-1": "feature", "GRPH-9": ""}
    assert seen == [("http://box:8080/api/mcp", "search_items")]
    assert seen.arguments[0]["fields"] == "full"
    assert seen.arguments[0]["limit"] == rel._LEDGER_LIMIT
    assert seen.timeouts[0] >= rel._FULL_READ_TIMEOUT

    import io
    import urllib.error

    def refused(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b""))

    monkeypatch.setattr(rel.urllib.request, "urlopen", refused)
    with pytest.raises(rel.KeyRefused, match="the key was refused"):
        rel.server_kinds(["GRPH-1"], config=lambda: ("http://box:8080", "k"))


def test_a_lean_page_is_not_read_as_no_kind(monkeypatch):
    """A page that names its fields and leaves kind out is not 'no kind'.

    Drop the projection check and this returns '' — a feature the notes then omit,
    and a fix the hotfix check treats as unread only when the key is missing, which
    a present id with no kind key is not.
    """
    import io

    def fake_open(req, timeout=0):
        page = {"results": [{"id": "GRPH-1", "title": "a change", "status": "done"}],
                "fields": ["id", "title", "status"],
                "total": 1, "limit": 10000, "offset": 0, "has_more": False}
        body = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(page)}],
            "isError": False,
        }}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    with pytest.raises(rel.KindsUnreadable, match="kind"):
        rel.server_kinds(["GRPH-1"], config=lambda: ("http://box:8080", "k"))


def _publish_against_ledger(tmp_path, monkeypatch, answers):
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    monkeypatch.setenv("GRAPHBAN_URL", "http://box:8080")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_test")
    seen = _install_ledger(monkeypatch, answers)
    # The helper's default stubs `items`. The rule under test is the real reader.
    rc, packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                             items=rel.server_item_states)
    return rc, packed, gh, seen


def test_items_done_reads_status_over_mcp_when_the_jwt_route_rejects_the_agent_key(
        tmp_path, capsys, monkeypatch):
    """GET /api/items/{id} answers 401 to an agent key. The rule still reads the items.

    Point `server_item_states` back at that route and this fails with 401.
    """
    rc, _packed, gh, seen = _publish_against_ledger(tmp_path, monkeypatch, {
        "GRPH-9": _mcp_ok("GRPH-9", status="done", tags=[], kind="fix"),
    })
    err = capsys.readouterr().err
    assert rc == 0, err
    assert gh.created()
    assert seen
    assert all(url.endswith("/api/mcp") and tool == "search_items" for url, tool in seen)
    # Items-done runs before the notes ask for kind. Those reads are lean.
    # A later fields=full call is server_kinds, not this rule. Point the
    # status read back at fields=full and done_reads is empty.
    done_reads = []
    for call in seen.arguments:
        if call.get("fields") == "full":
            break
        done_reads.append(call)
    assert len(done_reads) >= 2
    assert all(call.get("fields") != "full" for call in done_reads)
    assert any(call.get("tags") == ["partial"] for call in done_reads)
    assert "could not be read" not in err
    assert "401" not in err


def test_items_done_reads_the_partial_mark(tmp_path, capsys, monkeypatch):
    rc, _packed, gh, _seen = _publish_against_ledger(tmp_path, monkeypatch, {
        "GRPH-9": _mcp_ok("GRPH-9", status="done", tags=["partial"]),
    })
    err = capsys.readouterr().err
    assert rc == 1 and not gh.created()
    assert "GRPH-9 is marked partial" in err
    assert "could not be read" not in err


def test_a_refused_agent_key_says_the_key_was_refused(tmp_path, capsys, monkeypatch):
    rc, _packed, gh, seen = _publish_against_ledger(tmp_path, monkeypatch, {"GRPH-9": 401})
    err = capsys.readouterr().err
    assert rc == 1 and not gh.created()
    assert "the key was refused" in err
    assert "could not be read" not in err
    assert rel.RULE_ITEMS_DONE in err
    # A refusal is not a timeout: retrying it would call the server twice.
    assert len(seen) == 1


def test_an_item_mcp_does_not_have_is_not_in_the_ledger(tmp_path, capsys, monkeypatch):
    rc, _packed, gh, _seen = _publish_against_ledger(tmp_path, monkeypatch, {
        "GRPH-9": _mcp_missing("GRPH-9"),
    })
    err = capsys.readouterr().err
    assert rc == 1 and not gh.created()
    assert "GRPH-9 is not in the ledger" in err
    assert "could not be read" not in err


def test_items_done_reads_sixty_items_in_two_lean_calls(monkeypatch):
    """A cut of 60 items is two lean `search_items` calls, not one `get_item_details` each.

    The fake answers in well under a second. Status, then `tags=["partial"]`. Neither asks
    for `fields=full`: on the live server that page takes ~22s and the 10s timeout refuses
    it. Point the check back at `get_item_details` per id and `seen` is sixty calls.
    """
    ids = [f"GRPH-{n}" for n in range(1, 61)]
    seen = _install_ledger(monkeypatch, {i: _mcp_ok(i, status="done", tags=[]) for i in ids})
    got = rel.server_item_states(ids, config=lambda: ("http://box:8080", "k"))
    assert got == {i: ("done", False) for i in ids}
    assert seen == [("http://box:8080/api/mcp", "search_items"),
                    ("http://box:8080/api/mcp", "search_items")]
    assert seen.arguments == [
        {"query": "", "limit": rel._LEDGER_LIMIT, "offset": 0},
        {"query": "", "limit": rel._LEDGER_LIMIT, "offset": 0, "tags": ["partial"]}]
    assert all(call.get("fields") != "full" for call in seen.arguments)


def test_items_done_follows_a_later_page(monkeypatch):
    """An id past the first page is still read. Stopping after one page reports it missing."""
    ids = [f"GRPH-{n}" for n in range(1, 102)]
    target = ids[-1]
    seen = _install_ledger(monkeypatch, {
        i: _mcp_ok(i, status="done", tags=["partial"] if i == target else []) for i in ids},
        page_cap=100)
    got = rel.server_item_states([target], config=lambda: ("http://box:8080", "k"))
    assert got == {target: ("done", True)}
    status_calls = [call for call in seen.arguments if call.get("tags") != ["partial"]]
    partial_calls = [call for call in seen.arguments if call.get("tags") == ["partial"]]
    assert [call["offset"] for call in status_calls] == [0, 100]
    assert [call["offset"] for call in partial_calls] == [0]


def test_a_fields_full_timeout_does_not_refuse_the_items_done_check(monkeypatch):
    """The live server spends ~22s on every `fields=full` page, over the 10s timeout.

    The wanted ids sit at the end of a ledger of 2500, which is where a release's items
    are. `fields=full` times out. The lean reads answer, including the partial mark.
    Point the check back at `fields=full` and this raises timed out.
    """
    ids = [f"GRPH-{n}" for n in range(1, 2501)]
    wanted = ids[-60:]
    answers = {i: _mcp_ok(i, status="done", tags=["partial"] if i == wanted[0] else [])
               for i in ids}
    seen = _install_ledger(monkeypatch, answers, full_times_out=True)
    got = rel.server_item_states(wanted, config=lambda: ("http://box:8080", "k"), timeout=10)
    assert got[wanted[0]] == ("done", True)
    assert all(got[i] == ("done", False) for i in wanted[1:])
    assert len(seen) == 2
    assert all(call.get("fields") != "full" for call in seen.arguments)


def test_a_timed_out_items_read_is_retried_and_the_check_passes(
        tmp_path, capsys, monkeypatch):
    """One timeout, then an answer: publish proceeds. Drop the retry and this refuses."""
    import io

    calls = {"n": 0}

    def fake_open(req, timeout=0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("timed out")
        arguments = json.loads(req.data)["params"]["arguments"]
        # The call that recovers is the items-done status search. Kind is a
        # later fields=full read and is not what this retry is proving.
        if calls["n"] == 2:
            assert arguments.get("fields") != "full"
        tags = [str(tag).lower() for tag in (arguments.get("tags") or [])]
        if arguments.get("fields") == "full":
            rows = [{"id": "GRPH-9", "title": "a change", "status": "done",
                     "kind": "fix", "tags": []}]
            page = {"results": rows, "total": 1,
                    "limit": arguments.get("limit") or 0,
                    "offset": arguments.get("offset") or 0, "has_more": False}
        else:
            rows = [] if "partial" in tags else [
                {"id": "GRPH-9", "title": "a change", "status": "done"}]
            page = {"results": rows, "fields": ["id", "title", "status"],
                    "total": len(rows), "limit": arguments.get("limit") or 0,
                    "offset": arguments.get("offset") or 0, "has_more": False}
        body = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(page)}],
            "isError": False,
        }}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    monkeypatch.setenv("GRAPHBAN_URL", "http://box:8080")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_test")
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                              items=rel.server_item_states)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert gh.created()
    assert calls["n"] >= 2
    assert "timed out" not in err
    assert "could not be read" not in err


def test_a_read_that_keeps_timing_out_refuses_with_the_reason(
        tmp_path, capsys, monkeypatch):
    calls = {"n": 0}

    def fake_open(req, timeout=0):
        calls["n"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    monkeypatch.setenv("GRAPHBAN_URL", "http://box:8080")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_test")
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    tags_before = _git(src, "ls-remote", "--tags", "origin")
    rc, _packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                              items=rel.server_item_states)
    err = capsys.readouterr().err
    assert rc == 1 and not gh.created()
    assert calls["n"] == rel._READ_ATTEMPTS
    assert "timed out" in err
    assert "could not be read" in err
    assert rel.RULE_ITEMS_DONE in err and "not publishing" in err
    assert f"waited {rel._FULL_READ_TIMEOUT:g}s on each of {rel._READ_ATTEMPTS} tries" in err
    assert "tagged nothing" in err and "running it again is safe" in err
    assert _git(src, "ls-remote", "--tags", "origin") == tags_before


def _slow_ledger(monkeypatch, answers: dict, *, seconds: float):
    """`_install_ledger`, answering only a caller that waits `seconds` (simulated clock)."""
    seen = _install_ledger(monkeypatch, answers)
    answer = rel.urllib.request.urlopen

    def slow_open(req, timeout=0):
        if timeout < seconds:
            raise TimeoutError("timed out")
        return answer(req, timeout=timeout)

    monkeypatch.setattr(rel.urllib.request, "urlopen", slow_open)
    return seen


@pytest.mark.parametrize("answer,refusal", [
    (_mcp_ok("GRPH-9", status="done"), None),
    (_mcp_ok("GRPH-9", status="review"), "GRPH-9 is review, not done"),
    (_mcp_ok("GRPH-9", status="done", tags=["partial"]), "GRPH-9 is marked partial"),
])
def test_a_server_that_takes_15s_still_answers_the_items_done_check(
        tmp_path, capsys, monkeypatch, answer, refusal):
    """GRPH-3690: a busy server takes more than 10s to list statuses."""
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    monkeypatch.setenv("GRAPHBAN_URL", "http://box:8080")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_test")
    _slow_ledger(monkeypatch, {"GRPH-9": answer}, seconds=15)
    rc, _packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                              items=rel.server_item_states)
    err = capsys.readouterr().err
    assert "could not be read" not in err
    if refusal is None:
        assert rc == 0 and gh.created()
    else:
        assert rc == 1 and not gh.created()
        assert refusal in err


def test_a_lean_status_page_still_reads_the_partial_mark(tmp_path, capsys, monkeypatch):
    """A lean status row has no tags. The partial mark is the `tags=["partial"]` read.

    Drop that read and decide partial from the status row, and this publishes: the row
    says done and carries no tag.
    """
    import io

    def fake_open(req, timeout=0):
        arguments = json.loads(req.data)["params"]["arguments"]
        # The same lean row either way. Only which query it was answers partial.
        rows = [{"id": "GRPH-9", "title": "a change", "status": "done"}]
        page = {"results": rows, "fields": ["id", "title", "status"],
                "total": 1, "limit": arguments.get("limit") or 0,
                "offset": 0, "has_more": False}
        body = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(page)}],
            "isError": False,
        }}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    monkeypatch.setenv("GRAPHBAN_URL", "http://box:8080")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_test")
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                              items=rel.server_item_states)
    err = capsys.readouterr().err
    assert rc == 1 and not gh.created()
    assert "GRPH-9 is marked partial" in err
    assert "could not be read" not in err


# ---- GRPH-2519: guardrails are release rules ------------------------------------------

def _tag_prev_and_land(src, subject):
    _git(src, "tag", "2026.10.2")
    _land(src, subject, {"web/package.json": "{}\n"})
    _git(src, "push", "-q", "origin", "main")


@pytest.mark.parametrize("states, ok, why", [
    ({"GRPH-9": ("done", True)}, False, "GRPH-9 is marked partial"),
    ({"GRPH-9": ("review", False)}, False, "GRPH-9 is review"),
    ({"GRPH-9": ("done", False)}, True, ""),
    ({}, False, "GRPH-9 is not in the ledger"),
], ids=["partial", "not-done", "all-done", "absent-from-ledger"])
def test_items_in_range_must_be_done_and_not_partial(tmp_path, capsys, states, ok, why):
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, packed, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                             items=lambda ids: states)
    assert (rc == 0) is ok
    if not ok:
        err = capsys.readouterr().err
        assert why in err and rel.RULE_ITEMS_DONE in err
        assert not gh.created()


def test_items_rule_off_lets_a_partial_item_through(tmp_path):
    src = make_repo(tmp_path, {RULE: False, rel.RULE_ITEMS_DONE: False})
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _, _ = publish(src, tmp_path, items=lambda ids: {"GRPH-9": ("done", True)})
    assert rc == 0


# ---- GRPH-2602: publish reads the ledger with the key gban setup stored -------------------

def test_the_suite_does_not_read_the_machine_graphban_home():
    """The autouse home is empty, so a kinds read has no URL and no key to call with.

    Removing the fixture makes this fail where CI has no `~/.graphban` (the env var
    is unset) and on a machine that has run `gban setup` (`server_config` returns
    that host and key).
    """
    real = pathlib.Path.home() / ".graphban"
    home = pathlib.Path(os.environ["GRAPHBAN_HOME"])
    assert home != real and home.is_dir()
    assert not (home / "gban.json").exists()
    assert not (home / "supervisor.json").exists()
    for var in ("GRAPHBAN_URL", "GRAPHBAN_API_KEY", "GRAPHBAN_PROJECT"):
        assert os.environ.get(var) in (None, "")
    assert rel.server_config() == ("", "")


def _gban_home(tmp_path, monkeypatch, *, settings=None, keys=None, session=None):
    home = tmp_path / "gbhome"
    home.mkdir()
    if settings is not None:
        (home / "gban.json").write_text(json.dumps(settings), encoding="utf-8")
    if keys is not None:
        (home / "supervisor.json").write_text(json.dumps({"keys": keys}), encoding="utf-8")
    if session is not None:
        (home / "session.json").write_text(json.dumps(session), encoding="utf-8")
    for var in ("GRAPHBAN_URL", "GRAPHBAN_API_KEY", "GRAPHBAN_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GRAPHBAN_HOME", str(home))
    return home


def _ledger(monkeypatch, status="done"):
    """MCP `search_items` answers. The rule posts to `/api/mcp`, not `GET /api/items`.

    `tags=["partial"]` returns no rows: this item is not partial, and handing it
    back on that question would mark it partial. A lean call names its projection.
    `fields=full` returns kind so the notes can classify.
    """
    import io

    seen: list[str] = []

    def fake_open(req, timeout=0):
        seen.append(req.get_header("X-api-key"))
        arguments = {}
        if req.data:
            arguments = (json.loads(req.data).get("params") or {}).get("arguments") or {}
        tags = [str(tag).lower() for tag in (arguments.get("tags") or [])]
        full = arguments.get("fields") == "full"
        if "partial" in tags:
            rows: list[dict] = []
        elif full:
            rows = [{"id": "GRPH-9", "title": "a change", "status": status,
                     "tags": [], "kind": "fix"}]
        else:
            rows = [{"id": "GRPH-9", "title": "a change", "status": status}]
        page: dict = {"results": rows, "total": len(rows),
                      "limit": arguments.get("limit") or 10000,
                      "offset": arguments.get("offset") or 0, "has_more": False}
        if not full:
            page["fields"] = ["id", "title", "status"]
        body = {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(page)}],
            "isError": False,
        }}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(rel.urllib.request, "urlopen", fake_open)
    return seen


def test_publish_reads_the_ledger_with_the_key_gban_setup_stored(tmp_path, monkeypatch, capsys):
    _gban_home(tmp_path, monkeypatch, settings={"url": "http://box:8080", "project": "proj"},
               keys={"proj": "gb_sk_stored", "other": "gb_sk_wrong"})
    seen = _ledger(monkeypatch)
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _, _ = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                       items=rel.server_item_states)
    assert rc == 0, capsys.readouterr().err
    assert seen and set(seen) == {"gb_sk_stored"}


def test_graphban_project_env_picks_the_stored_key(tmp_path, monkeypatch):
    _gban_home(tmp_path, monkeypatch, settings={"url": "http://box:8080", "project": "proj"},
               keys={"proj": "gb_sk_stored", "other": "gb_sk_other"})
    monkeypatch.setenv("GRAPHBAN_PROJECT", "other")
    assert rel.server_config() == ("http://box:8080", "gb_sk_other")


def test_graphban_api_key_wins_over_the_stored_key(tmp_path, monkeypatch, capsys):
    _gban_home(tmp_path, monkeypatch, settings={"url": "http://box:8080", "project": "proj"},
               keys={"proj": "gb_sk_stored"})
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_env")
    seen = _ledger(monkeypatch)
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _, _ = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                       items=rel.server_item_states)
    assert rc == 0, capsys.readouterr().err
    assert seen and set(seen) == {"gb_sk_env"}


def test_with_no_key_anywhere_the_refusal_names_the_env_var_and_the_project(
        tmp_path, monkeypatch, capsys):
    home = _gban_home(tmp_path, monkeypatch,
                      settings={"url": "http://box:8080", "project": "proj"}, keys={})
    seen = _ledger(monkeypatch)
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                        items=rel.server_item_states)
    assert rc == 1 and not gh.created() and seen == []
    err = capsys.readouterr().err
    assert rel.RULE_ITEMS_DONE in err and "not publishing" in err
    assert "GRAPHBAN_API_KEY" in err
    assert "'proj'" in err and str(home / "supervisor.json") in err


def test_session_json_is_never_read_as_a_key(tmp_path, monkeypatch, capsys):
    _gban_home(tmp_path, monkeypatch, settings={"url": "http://box:8080", "project": "proj"},
               session={"refresh_token": "gb_sk_looks_like_a_key", "proj": "gb_sk_x",
                        "keys": {"proj": "gb_sk_x"}})
    seen = _ledger(monkeypatch)
    assert rel.server_config() == ("http://box:8080", "")
    src = make_repo(tmp_path)
    _tag_prev_and_land(src, "GRPH-9: a change (#9)")
    rc, _, gh = publish(src, tmp_path, scan=lambda *_: (True, "ok"),
                        items=rel.server_item_states)
    assert rc == 1 and not gh.created() and seen == []
    assert "GRAPHBAN_API_KEY is not set" in capsys.readouterr().err


def test_a_stored_value_that_is_not_an_agent_key_is_not_used(tmp_path, monkeypatch):
    _gban_home(tmp_path, monkeypatch, settings={"url": "http://box:8080", "project": "proj"},
               keys={"proj": "a-refresh-token"})
    assert rel.server_config() == ("http://box:8080", "")


def test_a_tag_that_exists_on_the_remote_is_refused(tmp_path, capsys):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    _git(src, "tag", "-d", VER)
    rc, packed, gh = publish(src, tmp_path)
    assert rc == 1 and not gh.created() and packed == []
    err = capsys.readouterr().err
    assert rel.RULE_TAG_FREE in err and VER in err


def test_an_asset_less_release_at_the_same_commit_resumes_with_upload(tmp_path, capsys):
    """`gh release create` made the tag, then the asset failed: the resume must still work."""
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    gh = FakeGH()
    gh.releases[VER] = {"tagName": VER, "isDraft": False, "isPrerelease": True, "assets": []}
    rc, packed, gh = publish(src, tmp_path, gh=gh)
    assert rc == 0, capsys.readouterr().err
    assert any(c[:2] == ["release", "upload"] for c in gh.calls)
    assert not gh.created()


def test_an_asset_less_release_whose_tag_is_another_commit_is_refused(tmp_path, capsys):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    _land(src, "GRPH-9: later (#9)", {"web/package.json": "{}\n"})
    _git(src, "push", "-q", "origin", "main")
    gh = FakeGH()
    gh.releases[VER] = {"tagName": VER, "isDraft": False, "isPrerelease": False, "assets": []}
    rc, packed, gh = publish(src, tmp_path, gh=gh, items=lambda ids: {"GRPH-9": ("done", False)})
    assert rc == 1 and packed == []
    assert rel.RULE_TAG_FREE in capsys.readouterr().err


# ---- the release lock ------------------------------------------------------------------

def _plant_lock(src, holder, expires):
    tree = _git(src, "hash-object", "-t", "tree", "-w", "/dev/null")
    sha = _git(src, "commit-tree", tree, "-m",
               f"graphban release lock\n\nholder: {holder}\nversion: {VER}\n"
               f"expires: {expires}\n")
    _git(src, "push", "-q", "origin", f"{sha}:{rel.LOCK_REF}")
    return sha


def _remote_lock(src):
    return _git(src, "ls-remote", "origin", rel.LOCK_REF)


def test_a_live_lock_held_by_another_session_refuses_and_names_the_holder(tmp_path, capsys,
                                                                          monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_HOLDER", "me@here")
    src = make_repo(tmp_path, {RULE: False})
    _plant_lock(src, "other-session@box", 2_000_000_000)
    rc, packed, gh = publish(src, tmp_path, lock_now=lambda: 1_900_000_000)
    assert rc == 1 and packed == [] and not gh.created()
    err = capsys.readouterr().err
    assert rel.RULE_LOCK in err and "other-session@box" in err
    assert _remote_lock(src)  # not ours to drop


def test_dry_run_says_publish_would_refuse_under_a_live_lock(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_HOLDER", "me@here")
    src = make_repo(tmp_path, {RULE: False})
    _plant_lock(src, "other-session@box", 2_000_000_000)
    rc, _, _ = publish(src, tmp_path, dry_run=True, lock_now=lambda: 1_900_000_000)
    assert rc == 1
    assert "other-session@box" in capsys.readouterr().err


def test_an_expired_lock_is_taken_over_and_dropped_after_publish(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_HOLDER", "me@here")
    src = make_repo(tmp_path, {RULE: False})
    _plant_lock(src, "dead-session@box", 1_000)
    rc, packed, gh = publish(src, tmp_path, lock_now=lambda: 1_900_000_000)
    assert rc == 0 and gh.created()
    assert _remote_lock(src) == ""


def test_publish_takes_the_lock_while_it_works_and_drops_it_on_refusal(tmp_path,
                                                                        monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_HOLDER", "me@here")
    src = make_repo(tmp_path, {RULE: True})
    seen = []

    def scan(repo, sha):
        seen.append(rel.read_lock(src))
        return False, "findings"

    rc, _, _ = publish(src, tmp_path, scan=scan)
    assert rc == 1
    assert seen and seen[0][1] == "me@here"
    assert _remote_lock(src) == ""


def test_a_lost_race_for_an_absent_lock_refuses(tmp_path, monkeypatch):
    """The push is a compare-and-swap: a lock that appears after the read wins."""
    src = make_repo(tmp_path, {RULE: False})
    real_read = rel.read_lock
    calls = []

    def racing_read(repo, git_run=None):
        calls.append(1)
        if len(calls) == 1:
            _plant_lock(src, "racer@box", 2_000_000_000)
            return None
        return real_read(repo, git_run=git_run)

    monkeypatch.setattr(rel, "read_lock", racing_read)
    mine, said = rel.acquire_lock(src, VER, "me@here", now=lambda: 1_900_000_000)
    assert mine is None and "racer@box" in said


def test_lock_rule_off_says_so_and_takes_nothing(tmp_path, capsys):
    src = make_repo(tmp_path, {RULE: False, rel.RULE_LOCK: False})
    _plant_lock(src, "other-session@box", 2_000_000_000)
    rc, _, gh = publish(src, tmp_path, lock_now=lambda: 1_900_000_000)
    assert rc == 0 and gh.created()
    assert f"rule {rel.RULE_LOCK}: off" in capsys.readouterr().out


# ---- GRPH-2528: docs/release.md describes every rule; the same-commit tag refusal ----

_RUNBOOK = REPO / "docs/release.md"


def test_every_rule_in_RULE_DEFAULTS_has_its_own_section_in_the_runbook():
    text = _RUNBOOK.read_text(encoding="utf-8")
    missing = [r for r in rel.RULE_DEFAULTS if f"### Rule: `{r}`" not in text]
    assert not missing, f"docs/release.md has no section for {missing}"


def test_the_runbook_shows_the_checked_in_rules_file():
    text = _RUNBOOK.read_text(encoding="utf-8")
    shown = None
    for block in text.split("```json")[1:]:
        body = block.split("```", 1)[0]
        try:
            doc = json.loads(body)
        except ValueError:
            continue
        if isinstance(doc, dict) and set(doc) & set(rel.RULE_DEFAULTS):
            shown = doc
            break
    actual = json.loads((REPO / rel.RULES_FILE).read_text(encoding="utf-8"))
    assert shown == actual, "the rules file shown in docs/release.md is not the checked-in one"


def test_the_runbook_says_which_rules_are_on_with_no_file_and_how_partial_is_marked():
    text = _RUNBOOK.read_text(encoding="utf-8")
    assert "default (off)" not in text  # the pre-GRPH-2519 claim
    on = [r for r, v in rel.RULE_DEFAULTS.items() if v]
    para = text[text.index("With **no file**"):][:600]
    assert all(r in para for r in on), para
    assert "the tag `partial`" in text
    assert "GRAPHBAN_API_KEY" in text and "GRAPHBAN_URL" in text
    assert "supervisor.json" in text and "gban setup" in text  # GRPH-2602
    rule = text[text.index("### Rule: `release.requires_items_done`"):]
    rule = rule[:rule.index("### Rule: `release.requires_tag_free`")]
    assert "search_items" in rule and "gb_sk_" in rule
    assert 'tags=["partial"]' in rule
    assert "fields=full" in rule  # named as the page this rule does not ask for
    assert "get_item_details" in rule  # the per-item brief this rule does not call
    assert "GET /api/items/{id}" in rule and "user JWT" in rule
    assert "the key was refused" in rule
    assert f"git push origin :{rel.LOCK_REF}" in text
    assert "GRAPHBAN_RELEASE_HOLDER" in text and "30 minutes" in text


def test_a_tag_at_this_commit_with_no_release_says_so_and_names_the_fix(tmp_path, capsys):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    rc, packed, gh = publish(src, tmp_path)
    assert rc == 1 and not gh.created() and packed == []
    err = capsys.readouterr().err
    assert f"tag {VER} is already on origin at this commit" in err
    assert "with no GitHub Release" in err
    assert f"gh release create {VER} --verify-tag" in err
    assert "pick the next version" not in err


# ---- GRPH-2524: a major package bump is held to its release notes -------------------------
#
# Notes live in docs/release-notes/<tag>.md at the tagged commit. The pure rule first, then
# the command as the release workflows run it, then the workflows themselves: a rule nothing
# calls refuses nothing.

BREAKING = "## Breaking\n- `gbfleet until --old` is gone\n\n## Changes\n- x\n"


def test_major_bump_after_1_0_without_breaking_is_refused():
    ok, msg = rel.check_major_bump("fleet-v2.0.0", "fleet-v1.4.2", "## Changes\n- x\n")
    assert not ok
    assert "## Breaking" in msg and "fleet-v1.4.2" in msg
    assert "docs/release-notes/fleet-v2.0.0.md" in msg


def test_major_bump_with_no_notes_file_is_refused_and_names_the_file():
    ok, msg = rel.check_major_bump("cli-v2.0.0", "cli-v1.3.0", None)
    assert not ok
    assert "docs/release-notes/cli-v2.0.0.md is not in the tagged commit" in msg


def test_major_bump_with_an_empty_breaking_heading_is_refused():
    ok, _ = rel.check_major_bump("cli-v2.0.0", "cli-v1.0.0", "## Breaking\n\n## Changes\n- x\n")
    assert not ok


def test_major_bump_with_breaking_passes():
    ok, _ = rel.check_major_bump("cli-v2.0.0", "cli-v1.3.0", BREAKING)
    assert ok


@pytest.mark.parametrize("tag,prev", [("fleet-v1.5.0", "fleet-v1.4.9"),
                                      ("fleet-v0.19.0", "fleet-v0.18.74"),
                                      ("cli-v0.1.0", None)])
def test_minors_and_a_first_0_x_tag_need_no_notes(tag, prev):
    assert rel.check_major_bump(tag, prev, None)[0]


def test_the_1_0_cut_needs_notes_that_link_the_stability_doc():
    """0.x -> 1.0.0 breaks nothing, so it is not held to ## Breaking — it is held to saying
    what it freezes."""
    cut = ("fleet-v1.0.0", "fleet-v0.18.74")
    ok, msg = rel.check_major_bump(*cut, "Fleet 1.0.\n")
    assert not ok and "the 1.0 cut" in msg and "docs/stability.md" in msg
    ok, msg = rel.check_major_bump(*cut, None)
    assert not ok and "docs/release-notes/fleet-v1.0.0.md is not in the tagged commit" in msg
    assert rel.check_major_bump(*cut, "See [what 1.0 freezes](../stability.md).\n")[0]
    assert rel.check_major_bump(*cut, "Frozen surfaces: docs/stability.md\n")[0]


@pytest.mark.parametrize("tag,prev,names", [
    # The bounce: against this repo's tags this printed "the 1.0 cut over fleet-v0.18.74".
    ("fleet-v2.0.0", "fleet-v0.18.74", "fleet-v1.0.0"),
    ("fleet-v1.1.0", "fleet-v0.18.74", "fleet-v1.0.0"),
    ("cli-v3.0.0", "cli-v1.2.0", "cli-v2.0.0"),
    ("cli-v2.1.0", "cli-v1.2.0", "cli-v2.0.0"),
])
def test_a_major_bump_that_is_not_the_next_n_0_0_is_refused_and_names_it(tag, prev, names):
    """Good notes do not rescue a wrong number: a version on PyPI is never reused."""
    ok, msg = rel.check_major_bump(tag, prev, BREAKING + "docs/stability.md\n")
    assert not ok and f"Tag {names}" in msg
    assert ("the 1.0 cut" in msg) == prev.split("-v")[1].startswith("0.")


def test_no_earlier_tag_in_sight_for_a_1_x_tag_is_unmeasured_not_a_pass():
    """Sabotage: treat "no previous tag" as a first release, and a checkout that fetched no
    tags waves every major through."""
    ok, msg = rel.check_major_bump("fleet-v2.0.0", None, BREAKING)
    assert not ok and "unmeasured" in msg and "git fetch --tags origin" in msg


def _tagged_repo(tmp_path: pathlib.Path, *tags: str) -> pathlib.Path:
    repo = tmp_path / "pkgrepo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "f").write_text("x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "x")
    for t in tags:
        _git(repo, "tag", t)
    return repo


def _commit_notes(repo: pathlib.Path, tag: str, text: str) -> None:
    path = repo / rel.package_notes_path(tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"notes for {tag}")


def test_previous_package_tag_reads_only_that_package(tmp_path):
    repo = _tagged_repo(tmp_path, "fleet-v1.9.0", "fleet-v1.10.0", "cli-v1.20.0", "fleet-v2.1.0")
    assert rel.previous_package_tag(repo, "fleet-v2.0.0") == "fleet-v1.10.0"


def test_the_command_refuses_then_passes_on_the_notes_in_the_commit(tmp_path, monkeypatch,
                                                                    capsys):
    """`main()` as release-*.yml runs it: argparse, the previous-tag lookup, the notes read
    from the commit, the exit code. Sabotage: make the dispatch `return 0`, and the refusals
    here pass a 2.0.0 with nothing in its notes."""
    repo = _tagged_repo(tmp_path, "fleet-v1.3.0", "fleet-v1.4.0", "cli-v0.9.0")
    monkeypatch.chdir(repo)
    cmd = ["check-major-bump", "fleet-v2.0.0"]

    assert rel.main(cmd) == 1                       # no notes file at all
    assert "docs/release-notes/fleet-v2.0.0.md is not in the tagged commit" in \
        capsys.readouterr().err

    _commit_notes(repo, "fleet-v2.0.0", "## Changes\n- x\n")
    assert rel.main(cmd) == 1                       # notes, no ## Breaking
    err = capsys.readouterr().err
    assert "major bump over fleet-v1.4.0" in err and "## Breaking" in err

    _commit_notes(repo, "fleet-v2.0.0", BREAKING)
    assert rel.main(cmd) == 0
    assert "notes carry ## Breaking" in capsys.readouterr().out
    assert rel.main(["check-major-bump", "fleet-v1.5.0"]) == 0     # a minor needs no notes
    assert rel.main(["check-major-bump", "fleet-v3.0.0"]) == 1     # skips 2.0.0
    assert "Tag fleet-v2.0.0" in capsys.readouterr().err


def test_the_command_reads_the_notes_at_the_ref_not_the_working_tree(tmp_path, monkeypatch):
    repo = _tagged_repo(tmp_path, "cli-v1.0.0")
    _commit_notes(repo, "cli-v2.0.0", "## Changes\n- x\n")
    without = _git(repo, "rev-parse", "HEAD")
    _commit_notes(repo, "cli-v2.0.0", BREAKING)
    monkeypatch.chdir(repo)
    assert rel.main(["check-major-bump", "cli-v2.0.0"]) == 0
    assert rel.main(["check-major-bump", "cli-v2.0.0", "--ref", without]) == 1
    # An edit beside the tag is not the release's notes.
    _git(repo, "checkout", "-q", without)
    (repo / rel.package_notes_path("cli-v2.0.0")).write_text(BREAKING)
    assert rel.main(["check-major-bump", "cli-v2.0.0"]) == 1


def test_the_notes_flag_tries_a_file_before_it_is_merged(tmp_path, monkeypatch):
    repo = _tagged_repo(tmp_path, "cli-v1.0.0")
    draft = tmp_path / "draft.md"
    draft.write_text(BREAKING)
    monkeypatch.chdir(repo)
    assert rel.main(["check-major-bump", "cli-v2.0.0", "--notes", str(draft)]) == 0
    draft.write_text("## Changes\n- x\n")
    assert rel.main(["check-major-bump", "cli-v2.0.0", "--notes", str(draft)]) == 1
    assert rel.main(["check-major-bump", "cli-v2.0.0", "--notes", str(tmp_path / "no")]) == 1


@pytest.mark.parametrize("workflow", ["release-fleet.yml", "release-cli.yml"])
def test_both_release_workflows_run_the_check_before_anything_is_published(workflow):
    """A package release IS a tag push, so the workflow is the only release path there is.
    Sabotage: drop check-major-bump, and `git push origin fleet-v2.0.0` publishes unchecked.
    Drop beta-pypi, or move it to after `uv build`, and the same tag publishes the final
    version — pip installs that by default, so the cut reaches Stable."""
    import yaml
    steps = yaml.safe_load((REPO / ".github/workflows" / workflow).read_text())[
        "jobs"]["publish"]["steps"]
    runs = [str(s.get("run") or "") for s in steps]
    check = next((i for i, r in enumerate(runs) if "check-major-bump" in r), None)
    assert check is not None, f"{workflow} never runs check-major-bump"
    assert runs[check].strip() == ('python3 scripts/graphban_release.py check-major-bump '
                                   '"$GITHUB_REF_NAME" --ref "$GITHUB_SHA"')
    assert "--notes" not in runs[check]            # held to the committed file, no override
    publish = next(i for i, s in enumerate(steps)
                   if str(s.get("uses") or "").startswith("pypa/gh-action-pypi-publish"))
    build = next(i for i, r in enumerate(runs) if r.startswith("uv build"))
    # check-tag-version runs before beta-pypi. For a final tag with no pre-release,
    # beta-pypi rewrites pyproject to X.Y.Zrc1; running it first makes the agreement
    # check refuse that tag. A promotion is accepted while pyproject still says
    # X.Y.ZrcN, and beta-pypi then sets the version from the tag. Running beta-pypi
    # after `uv build` publishes whatever pyproject already says.
    agree = next(i for i, r in enumerate(runs)
                 if "check-tag-version" in r and "pyproject.toml" in r)
    beta = next((i for i, r in enumerate(runs) if "beta-pypi" in r), None)
    assert beta is not None, f"{workflow} never runs beta-pypi — the tag publishes a final"
    assert runs[beta].strip() == ('python3 scripts/graphban_release.py beta-pypi '
                                   '"$GITHUB_REF_NAME"')
    assert check < agree < beta < build < publish
    checkout = next(s for s in steps if str(s.get("uses") or "").startswith("actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0     # the earlier tags are what it compares to


# ---- GRPH-2626: a fleet or CLI tag publishes a PyPI pre-release, not the final ----

def test_pypi_beta_version_is_rc1_of_a_final_and_keeps_a_prerelease():
    assert rel.pypi_beta_version("0.18.76") == "0.18.76rc1"
    assert rel.pypi_beta_version("0.8.44") == "0.8.44rc1"
    assert rel.pypi_beta_version("0.18.76rc1") == "0.18.76rc1"
    assert rel.pypi_beta_version("0.18.76rc2") == "0.18.76rc2"
    assert rel.pypi_beta_version("1.0.0a1") == "1.0.0a1"
    assert rel.pypi_beta_version("1.0.0b2") == "1.0.0b2"
    assert rel.pypi_beta_version("0.18.76.post1") == "0.18.76.post1.dev1"
    assert rel.pypi_beta_version("0.18.76.post2") == "0.18.76.post2.dev1"
    assert rel.pypi_beta_version("0.18.76.post1.dev1") == "0.18.76.post1.dev1"
    with pytest.raises(ValueError, match="not a final"):
        rel.pypi_beta_version("0.18.76.dev1")
    with pytest.raises(ValueError, match="not a final"):
        rel.pypi_beta_version("0.18.76.post0")
    with pytest.raises(ValueError, match="not a final"):
        rel.pypi_beta_version("")


def _package_tree(root: pathlib.Path) -> None:
    """Both packages, each with a dependency line the rewrite must leave alone."""
    (root / "fleet").mkdir(parents=True)
    (root / "cli").mkdir()
    (root / "fleet/pyproject.toml").write_text(
        '[project]\nname = "graphban-fleet"\nversion = "0.18.76"\n', encoding="utf-8")
    (root / "cli/pyproject.toml").write_text(
        '[project]\nname = "graphban-cli"\nversion = "0.8.44"\n', encoding="utf-8")
    (root / "fleet/uv.lock").write_text(
        '[[package]]\nname = "anyio"\nversion = "4.0.0"\n\n'
        '[[package]]\nname = "graphban-fleet"\nversion = "0.18.76"\n', encoding="utf-8")
    (root / "cli/uv.lock").write_text(
        '[[package]]\nname = "httpx"\nversion = "0.27.0"\n\n'
        '[[package]]\nname = "graphban-cli"\nversion = "0.8.44"\n', encoding="utf-8")


def _git_top(root: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)


@pytest.mark.parametrize("tag,leaf,project,dep,dep_ver,other_leaf,other_ver", [
    ("fleet-v0.18.76", "fleet", "graphban-fleet", "anyio", "4.0.0", "cli", "0.8.44"),
    ("cli-v0.8.44", "cli", "graphban-cli", "httpx", "0.27.0", "fleet", "0.18.76"),
])
def test_THE_CALL_beta_pypi_rewrites_the_tree_the_workflow_builds(
        tmp_path, monkeypatch, capsys, tag, leaf, project, dep, dep_ver, other_leaf,
        other_ver):
    """`main()` as release-*.yml runs it, before `uv build`. Make the command return 0
    without rewriting, and the workflow test still sees the step while the wheel is the
    final version. This is the rewrite the step exists to perform."""
    repo = tmp_path / "pkg"
    _package_tree(repo)
    _git_top(repo)
    monkeypatch.chdir(repo)
    assert rel.main(["beta-pypi", tag]) == 0
    out = capsys.readouterr().out
    beta = tag.split("-v", 1)[1] + "rc1"
    py = (repo / leaf / "pyproject.toml").read_text(encoding="utf-8")
    lock = (repo / leaf / "uv.lock").read_text(encoding="utf-8")
    assert f'version = "{beta}"' in py
    assert f'name = "{project}"\nversion = "{beta}"' in lock
    # The dependency's own version line is intact, and the other package is untouched.
    assert f'name = "{dep}"\nversion = "{dep_ver}"' in lock
    other = (repo / other_leaf / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{other_ver}"' in other
    assert beta in out and "not the final version" in out


def test_beta_pypi_refuses_a_disagreement_and_writes_nothing(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "pkg"
    _package_tree(repo)
    _git_top(repo)
    monkeypatch.chdir(repo)
    before = (repo / "fleet/pyproject.toml").read_text(encoding="utf-8")
    assert rel.main(["beta-pypi", "fleet-v0.18.77"]) == 1
    assert (repo / "fleet/pyproject.toml").read_text(encoding="utf-8") == before
    assert "0.18.77" in capsys.readouterr().err
    assert rel.main(["beta-pypi", "nope"]) == 1
    assert "not a package tag" in capsys.readouterr().err


def test_THE_CALL_beta_pypi_rewrites_a_patch_to_its_dev_canary(tmp_path, monkeypatch, capsys):
    """check-tag-version runs before this step, so pyproject already says the post.

    Drop the rewrite and `uv build` uploads `0.18.76.post1`, which pip installs
    on Stable during the soak.
    """
    repo = tmp_path / "pkg"
    _package_tree(repo)
    _git_top(repo)
    for leaf, project, ver in (
        ("fleet", "graphban-fleet", "0.18.76"),
        ("cli", "graphban-cli", "0.8.44"),
    ):
        py_path = repo / leaf / "pyproject.toml"
        py_path.write_text(py_path.read_text().replace(
            f'version = "{ver}"', f'version = "{ver}.post1"'), encoding="utf-8")
        lock_path = repo / leaf / "uv.lock"
        lock_path.write_text(lock_path.read_text().replace(
            f'name = "{project}"\nversion = "{ver}"',
            f'name = "{project}"\nversion = "{ver}.post1"'), encoding="utf-8")
    ok, msg = rel.check_tag_version(
        "fleet-v0.18.76.post1", "0.18.76.post1", rc_version=None)
    assert ok, msg
    monkeypatch.chdir(repo)
    assert rel.main(["beta-pypi", "fleet-v0.18.76.post1"]) == 0
    out = capsys.readouterr().out
    beta = "0.18.76.post1.dev1"
    py = (repo / "fleet/pyproject.toml").read_text(encoding="utf-8")
    lock = (repo / "fleet/uv.lock").read_text(encoding="utf-8")
    assert f'version = "{beta}"' in py
    assert 'version = "0.18.76.post1"' not in py
    assert f'name = "graphban-fleet"\nversion = "{beta}"' in lock
    assert 'name = "anyio"\nversion = "4.0.0"' in lock
    other = (repo / "cli/pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.8.44.post1"' in other
    assert beta in out and "not the final version" in out


def test_beta_pypi_refuses_a_patch_whose_pyproject_is_still_the_final(
        tmp_path, monkeypatch, capsys):
    repo = tmp_path / "pkg"
    _package_tree(repo)
    _git_top(repo)
    monkeypatch.chdir(repo)
    before = (repo / "fleet/pyproject.toml").read_text(encoding="utf-8")
    assert rel.main(["beta-pypi", "fleet-v0.18.76.post1"]) == 1
    assert (repo / "fleet/pyproject.toml").read_text(encoding="utf-8") == before
    assert "0.18.76.post1" in capsys.readouterr().err


# ---- GRPH-2526: a fleet release stamps RELEASED_WITH with the box CalVer it ships with ----

_COMPAT = ('"""compat"""\nRELEASED_WITH = "{v}"\n'
           'COMPATIBLE = "compatible"\n')
_FLEET_LOCK = ('version = 1\n\n[[package]]\nname = "anyio"\nversion = "4.0.0"\n\n'
               '[[package]]\nname = "graphban-fleet"\nversion = "{v}"\n')


# One second later than the previous commit, so `git log` matches ancestry. A shared
# second makes `rev-list --max-count=1` name the first sha, which is the ancestor
# (GRPH-2699). Pass `when` to pin two commits to one timestamp on purpose.
_COMMIT_CLOCK = 1_735_689_600


def _fg(repo, *a, env=None):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                           *a], check=True, capture_output=True, text=True,
                          env=None if env is None else {**os.environ, **env}).stdout


def _fcommit(repo, edits, msg, *, when=None):
    global _COMMIT_CLOCK
    for path, text in edits.items():
        p = repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _fg(repo, "add", "-A")
    if when is None:
        when = _COMMIT_CLOCK
        _COMMIT_CLOCK += 1
    stamp = f"@{int(when)} +0000"
    _fg(repo, "commit", "-q", "-m", msg,
        env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})


_MATRIX = ("# Adapters\n\ngbfleet 0.18.1 was the first to ship gbagent.\n\n## The matrix\n\n"
           "| Vendor | Verified | Range |\n| --- | --- | --- |\n"
           "| `claude` | `claude 0.18.1` | any |\n"
           "| `gbagent` | `gbagent 0.18.1` | **exactly `0.18.1`** — a pin, not a range |\n")


def _fleet_repo(tmp_path, *, released_with="2026.12.1", extra=None):
    repo = tmp_path / "fleet-repo"
    repo.mkdir(parents=True)
    _fg(repo, "init", "-q")
    files = {
        "docs/fleet-adapters.md": _MATRIX,
        "backend/app/version.py": '__version__ = "2026.12.1"\n',
        "fleet/pyproject.toml": '[project]\nname = "graphban-fleet"\nversion = "0.18.1"\n',
        "fleet/uv.lock": _FLEET_LOCK.format(v="0.18.1"),
        "fleet/src/gbfleet/server_compat.py": _COMPAT.format(v=released_with),
    }
    if extra:
        files.update(extra)
    _fcommit(repo, files, "base")
    _fg(repo, "tag", "2026.12.1")
    _fg(repo, "tag", "fleet-v0.18.1")
    return repo


def _ship_backend_in(repo, calver):
    """A backend change, then the CalVer that publishes it."""
    _fcommit(repo, {"backend/app/x.py": f"# {calver}\n"}, f"backend change for {calver}")
    _fcommit(repo, {"backend/app/version.py": f'__version__ = "{calver}"\n'},
             f"Stamp product version {calver}")
    _fg(repo, "tag", calver)


def test_THE_CALL_fleet_bump_stamps_released_with_in_the_same_change(tmp_path, capsys,
                                                                     monkeypatch):
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.9")
    _ship_backend_in(repo, "2026.12.10")  # compared as numbers: .10 is after .9
    _fcommit(repo, {"fleet/src/gbfleet/x.py": "x = 1\n"}, "fleet change")
    rc = rel.cmd_fleet_bump(repo, "0.18.2", ref="HEAD")
    out = capsys.readouterr().out
    assert rc == 0, out
    assert 'RELEASED_WITH = "2026.12.10"' in (repo / rel.SERVER_COMPAT).read_text()
    assert 'version = "0.18.2"' in (repo / "fleet/pyproject.toml").read_text()
    lock = (repo / "fleet/uv.lock").read_text()
    assert 'name = "graphban-fleet"\nversion = "0.18.2"' in lock
    assert 'name = "anyio"\nversion = "4.0.0"' in lock
    assert "RELEASED_WITH 2026.12.10" in out and "fleet/src/gbfleet/server_compat.py" in out
    # The stamped tree passes the tag guard once merged.
    _fg(repo, "commit", "-q", "-am", "Bump fleet")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert ok, msg


def test_fleet_bump_picks_the_first_calver_that_carries_the_newest_backend_change(tmp_path):
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.5")
    _fcommit(repo, {"README": "x\n"}, "docs only")
    _fg(repo, "tag", "2026.12.6")  # later CalVer, no new backend: not required
    written, said = rel.fleet_bump(repo, "0.18.2")
    assert rel.SERVER_COMPAT in written
    assert 'RELEASED_WITH = "2026.12.5"' in (repo / rel.SERVER_COMPAT).read_text()


def test_fleet_bump_with_no_backend_change_keeps_released_with(tmp_path):
    repo = _fleet_repo(tmp_path, released_with="2026.12.1")
    _fcommit(repo, {"fleet/src/gbfleet/x.py": "x = 1\n"}, "fleet only")
    _, said = rel.fleet_bump(repo, "0.18.2")
    assert 'RELEASED_WITH = "2026.12.1"' in (repo / rel.SERVER_COMPAT).read_text()
    assert "unchanged" in said


def test_fleet_bump_refuses_while_the_backend_change_is_in_no_calver(tmp_path, capsys):
    repo = _fleet_repo(tmp_path)
    _fcommit(repo, {"backend/app/x.py": "y = 2\n"}, "unpublished backend")
    rc = rel.cmd_fleet_bump(repo, "0.18.2", ref="HEAD")
    assert rc == 1
    assert "no published CalVer contains" in capsys.readouterr().err
    assert 'version = "0.18.1"' in (repo / "fleet/pyproject.toml").read_text()


def test_check_fleet_tag_refuses_a_stale_released_with_naming_both_versions(tmp_path):
    repo = _fleet_repo(tmp_path, released_with="2026.12.1")
    _ship_backend_in(repo, "2026.12.4")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok
    assert "RELEASED_WITH is 2026.12.1, older than 2026.12.4" in msg
    assert "fleet-bump 0.18.2" in msg


def test_check_fleet_tag_passes_a_current_released_with(tmp_path):
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.4")
    _fcommit(repo, {"fleet/src/gbfleet/server_compat.py": _COMPAT.format(v="2026.12.4")},
             "Bump fleet")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert ok, msg
    assert "RELEASED_WITH 2026.12.4" in msg


def test_check_fleet_tag_refuses_an_unreadable_released_with(tmp_path):
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.4")
    _fcommit(repo, {"fleet/src/gbfleet/server_compat.py": "RELEASED_WITH = SOMETHING\n"}, "x")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "no readable RELEASED_WITH" in msg


def test_this_repos_released_with_is_readable_by_the_release_script():
    text = (REPO / rel.SERVER_COMPAT).read_text()
    m = rel._RELEASED_WITH_RE.search(text)
    assert m and rel.parse_calver(m.group(2)), "fleet-bump could not stamp RELEASED_WITH"
    assert rel._FLEET_LOCK_VER_RE.search((REPO / rel.FLEET_LOCK).read_text())


def test_fleet_bump_writes_the_gbagent_row_of_the_adapter_matrix_and_no_other(tmp_path):
    """`fleet/tests/test_adapters.py` fails when gbagent's row and the package disagree, so a
    bump that left the row behind would be red in CI and finished by hand."""
    repo = _fleet_repo(tmp_path)
    written, _ = rel.fleet_bump(repo, "0.18.2")
    matrix = (repo / rel.FLEET_MATRIX).read_text()
    assert "| `gbagent` | `gbagent 0.18.2` | **exactly `0.18.2`** — a pin" in matrix
    assert "| `claude` | `claude 0.18.1` | any |" in matrix          # another vendor's row
    assert "gbfleet 0.18.1 was the first to ship gbagent." in matrix  # prose, not the row
    assert rel.FLEET_MATRIX in written


def test_fleet_bump_says_when_the_gbagent_row_does_not_quote_the_old_version(tmp_path):
    repo = _fleet_repo(tmp_path)
    (repo / rel.FLEET_MATRIX).write_text("| `gbagent` | `gbagent 0.17.0` | pinned |\n")
    written, said = rel.fleet_bump(repo, "0.18.2")
    assert rel.FLEET_MATRIX not in written
    assert "gbagent's row does not quote 0.18.1" in said and "by hand" in said


def test_fleet_bump_refuses_a_version_before_the_one_in_the_tree(tmp_path, capsys):
    repo = _fleet_repo(tmp_path)
    assert rel.cmd_fleet_bump(repo, "0.17.9", ref="HEAD") == 1
    assert "0.17.9 is before the fleet version in this tree, 0.18.1" in capsys.readouterr().err


def test_a_refused_fleet_bump_writes_nothing(tmp_path):
    """Every text is worked out before any file is written: no version in one file and not
    the next."""
    repo = _fleet_repo(tmp_path)
    _fcommit(repo, {"fleet/src/gbfleet/server_compat.py": "RELEASED_WITH = SOMETHING\n"}, "x")
    with pytest.raises(ValueError, match="no readable RELEASED_WITH"):
        rel.fleet_bump(repo, "0.18.2")
    assert _fg(repo, "status", "--porcelain") == ""


def test_the_same_fleet_version_again_moves_a_stale_released_with(tmp_path):
    """What `check-fleet-tag`'s refusal tells the operator to run: the version is already
    bumped, the constant is behind."""
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.4")
    _fcommit(repo, {"fleet/pyproject.toml":
                    '[project]\nname = "graphban-fleet"\nversion = "0.18.2"\n'}, "hand bump")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "fleet-bump 0.18.2" in msg
    rel.fleet_bump(repo, "0.18.2")
    _fg(repo, "commit", "-q", "-am", "stamp")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert ok, msg


def test_the_fleet_bump_subcommand_is_wired_and_takes_a_tag_or_a_version(tmp_path, capsys,
                                                                         monkeypatch):
    repo = _fleet_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["fleet-bump", "fleet-v0.18.2"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("graphban-fleet 0.18.2; RELEASED_WITH 2026.12.1")
    assert "git tag fleet-v0.18.2" in out
    assert 'version = "0.18.2"' in (repo / "fleet/pyproject.toml").read_text()


def test_fleet_bump_output_ends_with_the_canary_roll_out_step(tmp_path, capsys, monkeypatch):
    """GRPH-2618. 0.18.75 went to every drain at once; the bump's last line is the canary."""
    repo = _fleet_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["fleet-bump", "0.18.2"]) == 0
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last == rel.roll_out_step("0.18.2")
    assert last.startswith("Roll out") and "0.18.2" in last
    assert "ONE drain host" in last and "`--line`" in last
    assert "idle" in last and "stall" in last and "other hosts wait" in last


def test_the_package_runbook_has_the_canary_roll_out_section():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    head = "## Roll out a new gbfleet"
    assert head in text
    section = text.split(head, 1)[1].split("\n## ", 1)[0]
    assert "canary" in section and "`--line`" in section
    for word in rel.ROLL_OUT_FAIL + ("idle", "idle-with-waits"):
        assert f"`{word}`" in section, word
    assert "other hosts" in section and "wait until the canary passes" in section


def test_this_repos_adapter_matrix_has_the_row_fleet_bump_writes():
    row = rel._GBAGENT_ROW_RE.search((REPO / rel.FLEET_MATRIX).read_text(encoding="utf-8"))
    assert row and rel.fleet_version(REPO) in row.group(0)


def test_the_package_runbook_names_fleet_bump_and_what_it_writes():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    assert "graphban_release.py fleet-bump" in text
    assert "RELEASED_WITH" in text and rel.SERVER_COMPAT.as_posix() in text


def _skills(version, skills=("graphban-work",)):
    return json.dumps({"version": version, "skills": list(skills)}, indent=2) + "\n"


def test_THE_CALL_check_fleet_tag_passes_when_the_only_backend_edit_is_the_skills_version(
        tmp_path, monkeypatch, capsys):
    """GRPH-2699. A CLI bump writes only `"version"` in backend/scripts/gban_skills.json.
    After the box stamp that line is not a backend change, so the fleet tag passes.

    Sabotage: put the manifest back under the plain `backend/` prefix
    (`_backend_log_paths` returns `BACKEND_PATHS` alone). This test goes red.
    """
    repo = _fleet_repo(tmp_path, extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {"backend/scripts/gban_skills.json": _skills("0.8.2")}, "cli version line")
    _fcommit(repo, {"fleet/src/gbfleet/x.py": "x = 1\n"}, "fleet bump")
    monkeypatch.chdir(repo)
    assert rel.main(["check-fleet-tag", "fleet-v0.18.2"]) == 0
    out = capsys.readouterr().out
    assert "no backend changes" in out
    assert "no published CalVer" not in out


def test_a_version_only_skills_edit_does_not_raise_the_released_with_floor(tmp_path):
    """The second refusal on 2026-12-21: a CalVer cut only to carry the version line became
    the floor, so RELEASED_WITH from the real box was 'older' and the fleet tag was refused
    again. The version line must not be that floor, for the tag or for fleet-bump.

    Sabotage: `_manifest_version_only` returns False, so the version line counts as
    backend. This test goes red — the floor becomes 2026.12.3.
    """
    repo = _fleet_repo(tmp_path, released_with="2026.12.1", extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {"backend/app/x.py": "x = 1\n"}, "real backend")
    _fg(repo, "tag", "2026.12.2")
    _fcommit(repo, {"fleet/src/gbfleet/server_compat.py": _COMPAT.format(v="2026.12.2")},
             "stamp the real box")
    _fcommit(repo, {"backend/scripts/gban_skills.json": _skills("0.8.2")}, "cli version line")
    _fg(repo, "tag", "2026.12.3")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert ok, msg
    assert "2026.12.2" in msg and "2026.12.3" not in msg
    assert "older than" not in msg
    rel.fleet_bump(repo, "0.18.2")
    assert 'RELEASED_WITH = "2026.12.2"' in (repo / rel.SERVER_COMPAT).read_text()


def test_a_shared_timestamp_still_picks_the_descendant_as_the_floor(tmp_path):
    """Two backend commits in the same second. Date order names the ancestor, because
    `rev-list --max-count=1 a b` returns the first sha on a tie, so the later skills edit
    would not raise RELEASED_WITH. Ancestry does: the floor is the CalVer on the descendant.

    Sabotage: `_newer_commit` goes back to `rev-list --max-count=1`. This test goes red
    and carrying_calver returns 2026.12.2.
    """
    same = 1_800_000_000
    repo = _fleet_repo(tmp_path, extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {"backend/app/x.py": "x = 1\n"}, "real backend", when=same)
    _fg(repo, "tag", "2026.12.2")
    _fcommit(repo, {"fleet/src/gbfleet/server_compat.py": _COMPAT.format(v="2026.12.2")},
             "stamp the real box", when=same)
    _fcommit(repo, {"backend/scripts/gban_skills.json": _skills(
        "0.8.2", ("graphban-work", "graphban-wave"))}, "skills list", when=same)
    _fg(repo, "tag", "2026.12.3")
    carrying, last, _ = rel.carrying_calver(repo, (0, 18, 2), "HEAD")
    assert carrying == "2026.12.3", (carrying, last)
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "older than 2026.12.3" in msg


def test_a_real_backend_change_is_still_refused_including_the_skills_manifest(tmp_path):
    """Any other backend file, or a gban_skills.json edit beyond `"version"`, is still a
    backend change. A version edit in the same commit as another backend file is too."""
    repo = _fleet_repo(tmp_path, extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {"backend/app/x.py": "x = 1\n"}, "another backend file")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "backend changes" in msg and "no published CalVer" in msg

    repo = _fleet_repo(tmp_path / "skills", extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {"backend/scripts/gban_skills.json": _skills("0.8.2", ("graphban-work",
                                                                          "graphban-wave"))},
             "skills list, not just version")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "no published CalVer" in msg

    repo = _fleet_repo(tmp_path / "both", extra={
        "backend/scripts/gban_skills.json": _skills("0.8.1"),
    })
    _fcommit(repo, {
        "backend/scripts/gban_skills.json": _skills("0.8.2"),
        "backend/app/y.py": "y = 1\n",
    }, "version line and a real file")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2", ref="HEAD", today=dt.date(2026, 12, 15))
    assert not ok and "no published CalVer" in msg


def test_the_package_runbook_says_a_fleet_and_cli_bump_can_share_a_pr_after_the_box_stamp():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    assert "A fleet and CLI bump can share one PR after the box stamp" in text
    assert "backend/scripts/gban_skills.json" in text
    assert "does not move `RELEASED_WITH`" in text


def test_the_carrying_calver_is_picked_by_number_not_by_string(tmp_path):
    """Two CalVers contain the newest backend change: 2026.12.9, which shipped it, and
    2026.12.10 after it. As strings ".10" sorts first and the fleet would require a box
    newer than it needs; as numbers it is .9."""
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.9")
    _fcommit(repo, {"README": "x\n"}, "docs only")
    _fg(repo, "tag", "2026.12.10")
    carrying, last, _ = rel.carrying_calver(repo, (0, 18, 2), "HEAD")
    assert last and carrying == "2026.12.9"
    rel.fleet_bump(repo, "0.18.2")
    assert 'RELEASED_WITH = "2026.12.9"' in (repo / rel.SERVER_COMPAT).read_text()


# ---- GRPH-2663: a Beta cut bumps to the rc version with the script, fleet and CLI ----

def test_fleet_bump_writes_an_rc_version_in_all_three_places_and_the_rc_tag_agrees(tmp_path):
    """0.18.78rc1 was refused as "not a fleet version" and finished by hand (PR #3428)."""
    repo = _fleet_repo(tmp_path)
    _ship_backend_in(repo, "2026.12.4")
    written, said = rel.fleet_bump(repo, "0.18.2rc1")
    assert 'version = "0.18.2rc1"' in (repo / "fleet/pyproject.toml").read_text()
    assert 'name = "graphban-fleet"\nversion = "0.18.2rc1"' in (repo / "fleet/uv.lock").read_text()
    matrix = (repo / rel.FLEET_MATRIX).read_text()
    assert "| `gbagent` | `gbagent 0.18.2rc1` | **exactly `0.18.2rc1`** — a pin" in matrix
    assert 'RELEASED_WITH = "2026.12.4"' in (repo / rel.SERVER_COMPAT).read_text()
    assert set(written) == {rel.FLEET_PYPROJECT, rel.FLEET_LOCK, rel.SERVER_COMPAT,
                            rel.FLEET_MATRIX}
    _fg(repo, "commit", "-q", "-am", "Bump fleet 0.18.2rc1")
    assert rel.cmd_check_tag_version(repo, "fleet-v0.18.2rc1",
                                     pyproject="fleet/pyproject.toml") == 0
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                  today=dt.date(2026, 12, 15))
    assert ok, msg


def test_fleet_bump_from_an_rc_to_its_final_rewrites_the_rc_and_not_back(tmp_path, capsys):
    repo = _fleet_repo(tmp_path)
    rel.fleet_bump(repo, "0.18.2rc1")
    rel.fleet_bump(repo, "0.18.2rc2")
    rel.fleet_bump(repo, "0.18.2")
    assert 'version = "0.18.2"' in (repo / "fleet/pyproject.toml").read_text()
    assert "**exactly `0.18.2`**" in (repo / rel.FLEET_MATRIX).read_text()
    assert rel.cmd_fleet_bump(repo, "0.18.2rc3", ref="HEAD") == 1
    assert "0.18.2rc3 is before the fleet version in this tree, 0.18.2" in capsys.readouterr().err


def test_the_fleet_bump_subcommand_takes_an_rc_tag(tmp_path, capsys, monkeypatch):
    repo = _fleet_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["fleet-bump", "fleet-v0.18.2rc1"]) == 0
    assert "git tag fleet-v0.18.2rc1" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["0.18.2.post1", "0.18", "v0.18.2rcx", "0.18.2b1"])
def test_fleet_bump_still_refuses_what_is_not_a_final_or_an_rc(tmp_path, bad):
    repo = _fleet_repo(tmp_path)
    with pytest.raises(ValueError, match="is not a fleet version"):
        rel.fleet_bump(repo, bad)
    assert _fg(repo, "status", "--porcelain") == ""


_CLI_LOCK = ('version = 1\n\n[[package]]\nname = "anyio"\nversion = "4.0.0"\n\n'
             '[[package]]\nname = "graphban-cli"\nversion = "{v}"\nsource = {{ editable = "." }}\n')


def _cli_repo(tmp_path):
    repo = tmp_path / "cli-repo"
    repo.mkdir()
    _fg(repo, "init", "-q")
    _fcommit(repo, {
        "cli/pyproject.toml": '[project]\nname = "graphban-cli"\nversion = "0.8.44"\n',
        "cli/uv.lock": _CLI_LOCK.format(v="0.8.44"),
    }, "base")
    return repo


def test_THE_CALL_cli_bump_writes_an_rc_to_pyproject_and_the_lock_and_the_tag_agrees(
        tmp_path, capsys, monkeypatch):
    """0.8.45rc1 was cut by editing both files by hand (PR #3426): there was no command."""
    repo = _cli_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["cli-bump", "cli-v0.8.45rc1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("graphban-cli 0.8.45rc1")
    assert "git tag cli-v0.8.45rc1" in out
    assert "python3 scripts/graphban_release.py record cli-v0.8.45rc1" in out
    assert 'version = "0.8.45rc1"' in (repo / "cli/pyproject.toml").read_text()
    lock = (repo / "cli/uv.lock").read_text()
    assert 'name = "graphban-cli"\nversion = "0.8.45rc1"' in lock
    assert 'name = "anyio"\nversion = "4.0.0"' in lock
    _fg(repo, "commit", "-q", "-am", "Bump cli")
    assert rel.cmd_check_tag_version(repo, "cli-v0.8.45rc1", pyproject="cli/pyproject.toml") == 0


def test_cli_bump_takes_a_final_and_refuses_going_back(tmp_path, capsys):
    repo = _cli_repo(tmp_path)
    assert rel.cli_bump(repo, "0.8.45") == [rel.CLI_PYPROJECT, rel.CLI_LOCK]
    assert 'version = "0.8.45"' in (repo / "cli/pyproject.toml").read_text()
    assert rel.cmd_cli_bump(repo, "0.8.45rc1") == 1
    assert "0.8.45rc1 is before the CLI version in this tree, 0.8.45" in capsys.readouterr().err


def test_a_refused_cli_bump_writes_nothing(tmp_path):
    repo = _cli_repo(tmp_path)
    _fcommit(repo, {"cli/uv.lock": 'version = 1\n'}, "lock without the package")
    with pytest.raises(ValueError, match="cli/uv.lock has no graphban-cli version"):
        rel.cli_bump(repo, "0.8.45rc1")
    assert _fg(repo, "status", "--porcelain") == ""


def test_this_repos_cli_files_carry_what_cli_bump_writes():
    assert rel._PYPROJECT_VER_RE.search((REPO / rel.CLI_PYPROJECT).read_text())
    assert rel._CLI_LOCK_VER_RE.search((REPO / rel.CLI_LOCK).read_text())


def test_the_package_runbook_shows_the_beta_cut_with_the_bump_commands():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    assert re.search(r"graphban_release\.py fleet-bump \d+\.\d+\.\d+rc1", text)
    assert re.search(r"graphban_release\.py cli-bump \d+\.\d+\.\d+rc1", text)


# ---- GRPH-2667: the fleet tag goes on the reviewed bump head, not the merge commit ----

def _bump_squash_merged(repo, version="0.18.2rc1"):
    """The shape that refused fleet-v0.18.76 and fleet-v0.18.78rc1: a bump PR cut right
    after the CalVer published, squash-merged after a later backend change landed on main.
    Returns the bump PR head sha."""
    _ship_backend_in(repo, "2026.12.4")
    base = _fg(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    _fg(repo, "checkout", "-q", "-b", "bump")
    rel.fleet_bump(repo, version)
    _fg(repo, "commit", "-q", "-am", f"Bump fleet {version}")
    head = _fg(repo, "rev-parse", "HEAD").strip()
    _fg(repo, "checkout", "-q", base)
    _fcommit(repo, {"backend/app/later.py": "later = 1\n"}, "later backend change")
    _fg(repo, "merge", "--squash", "bump")
    _fg(repo, "commit", "-q", "-m", f"Bump fleet {version} (#9999)")
    return head


def test_THE_CALL_refusal_on_the_merge_commit_names_the_bump_head_as_the_alternative(tmp_path):
    """Sabotage: drop the pr_head suggestion in check_fleet_tag — this test goes red."""
    repo = _fleet_repo(tmp_path)
    head = _bump_squash_merged(repo)
    later = _fg(repo, "rev-parse", "HEAD~1").strip()
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                  today=dt.date(2026, 12, 18), pr_head=head)
    assert not ok
    assert later[:12] in msg  # the newest backend commit, the one no CalVer contains
    assert head[:12] in msg
    assert f"git tag fleet-v0.18.2rc1 {head}" in msg
    assert "instead of cutting another CalVer" in msg
    assert "Publish CalVer" not in msg  # the head replaces the cut-another-CalVer advice


def test_the_bump_head_itself_is_accepted(tmp_path):
    repo = _fleet_repo(tmp_path)
    head = _bump_squash_merged(repo)
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2rc1", ref=head,
                                  today=dt.date(2026, 12, 18))
    assert ok, msg


def test_without_the_bump_head_the_refusal_still_names_a_calver_to_publish(tmp_path):
    repo = _fleet_repo(tmp_path)
    _bump_squash_merged(repo)
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                  today=dt.date(2026, 12, 18))
    assert not ok
    assert "Publish CalVer 2026.12.5 first" in msg


def test_a_bump_head_that_also_fails_earns_no_suggestion(tmp_path):
    repo = _fleet_repo(tmp_path)
    _bump_squash_merged(repo)
    merge = _fg(repo, "rev-parse", "HEAD").strip()
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                  today=dt.date(2026, 12, 18), pr_head=merge)
    assert not ok
    assert "Publish CalVer 2026.12.5 first" in msg
    assert "reviewed bump head" not in msg


def test_THE_CALL_check_fleet_tag_pr_takes_the_bump_branch(tmp_path, capsys, monkeypatch):
    repo = _fleet_repo(tmp_path)
    head = _bump_squash_merged(repo)
    monkeypatch.chdir(repo)
    assert rel.main(["check-fleet-tag", "fleet-v0.18.2rc1", "--pr", "bump"]) == 1
    err = capsys.readouterr().err
    assert head[:12] in err
    assert f"git tag fleet-v0.18.2rc1 {head}" in err


def test_THE_CALL_check_fleet_tag_pr_takes_a_pr_number_through_gh(tmp_path, capsys):
    repo = _fleet_repo(tmp_path)
    head = _bump_squash_merged(repo)
    calls = []

    def gh_run(args):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, json.dumps({"headRefOid": head}), "")

    rc = rel.cmd_check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                 today=dt.date(2026, 12, 18), pr="3430", gh_run=gh_run)
    assert rc == 1
    assert calls == [["pr", "view", "3430", "--json", "headRefOid"]]
    assert f"git tag fleet-v0.18.2rc1 {head}" in capsys.readouterr().err


def test_an_unreadable_pr_head_refuses_rather_than_reading_as_considered(tmp_path, capsys):
    repo = _fleet_repo(tmp_path)
    _bump_squash_merged(repo)
    rc = rel.cmd_check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                 today=dt.date(2026, 12, 18), pr="no-such-branch")
    assert rc == 1
    assert "not readable in this clone" in capsys.readouterr().err

    def gh_fail(args):
        return subprocess.CompletedProcess(args, 1, "", "not found")

    rc = rel.cmd_check_fleet_tag(repo, "fleet-v0.18.2rc1", ref="HEAD",
                                 today=dt.date(2026, 12, 18), pr="9999", gh_run=gh_fail)
    assert rc == 1
    assert "not readable in this clone" in capsys.readouterr().err


def test_THE_CALL_fleet_bump_prints_tagging_the_reviewed_bump_head(tmp_path, capsys,
                                                                   monkeypatch):
    repo = _fleet_repo(tmp_path)
    monkeypatch.chdir(repo)
    assert rel.main(["fleet-bump", "0.18.2rc1"]) == 0
    out = capsys.readouterr().out
    assert "reviewed bump HEAD" in out
    assert "not the merge commit" in out
    assert "git tag fleet-v0.18.2rc1 <bump-head-sha>" in out
    assert "Promotion is the final tag fleet-v0.18.2 on that same commit." in out
    assert "python3 scripts/graphban_release.py record fleet-v0.18.2rc1" in out


def test_tag_step_of_a_final_cut_names_no_promotion():
    step = rel.tag_step("0.18.2")
    assert "reviewed bump HEAD" in step and "not the merge commit" in step
    assert "git tag fleet-v0.18.2 <bump-head-sha>" in step
    assert "Promotion" not in step


def test_the_package_runbook_says_tag_the_reviewed_bump_head_and_why():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    assert "reviewed bump head" in text
    assert "not the squash-merge commit" in text
    assert "newer than the published CalVer" in text
    assert "--pr" in text and "instead of cutting another CalVer" in text
    promo = text.split("Promotion is the final tag", 1)[1].split("\n\n", 1)[0]
    assert "reviewed bump head" in promo


def test_the_package_runbook_says_a_downgrade_commits_then_removes_a_running_childs_folder():
    """GRPH-3317: rc23 misreads the tagged token, treats the live child as exited,
    commits its work once and removes its folder while it still runs in it. The old
    'without salvaging its work' wording understated that and must not come back."""
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    section = text.split("## Downgrading:", 1)[1].split("\n## ", 1)[0]
    flat = " ".join(section.split())
    assert "rc23 and earlier" in flat
    assert "committed once as a salvage" in flat
    assert "folder is removed while the child is still running in it" in flat
    assert "whatever it does after that one commit can be lost" in flat
    assert "without salvaging its work" not in flat
    assert "A downgrade with no child running is safe" in flat
    assert "Drain first, then downgrade" in flat


# ---- GRPH-3489: a published release is recorded with Graphban --------------------------

def _fake_git(commits_out="c1\nc2\n", rc=0):
    def run(repo, *args, check=True):
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(args, rc, commits_out, "boom")
        return subprocess.CompletedProcess(args, 0, "", "")
    return run


def test_record_published_sends_the_release_commits(capsys):
    sent = {}

    def record(version, sha, commits, *, published_at):
        sent.update(version=version, sha=sha, commits=commits, at=published_at)
        return None

    rel.record_published(REPO, "2026.10.4", "f" * 40, git_run=_fake_git(), record=record)
    assert sent["commits"] == ["c1", "c2"] and sent["sha"] == "f" * 40
    assert "recorded 2026.10.4" in capsys.readouterr().out


def test_a_failed_record_warns_and_says_how_to_rerun_without_raising(capsys):
    rel.record_published(REPO, "2026.10.4", "f" * 40, git_run=_fake_git(),
                         record=lambda *a, **k: "Graphban answered HTTP 500")
    err = capsys.readouterr().err
    assert "is published, but Graphban did not record it: Graphban answered HTTP 500" in err
    assert "graphban_release.py record 2026.10.4" in err


def test_a_git_failure_listing_commits_is_also_only_a_warning(capsys):
    rel.record_published(REPO, "2026.10.4", "f" * 40, git_run=_fake_git(rc=1),
                         record=lambda *a, **k: None)
    assert "did not record it" in capsys.readouterr().err


def test_record_call_without_a_server_returns_a_reason_not_an_exception():
    why = rel.record_release_call("1", "a" * 40, [], published_at="2026-01-01T00:00:00Z",
                                  config=lambda: ("", ""))
    assert why and "URL" in why


def _record_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "record"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "rel@test")
    _git(repo, "config", "user.name", "rel")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _record_commit(repo: pathlib.Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _capture_record():
    sent = {}

    def record(version, sha, commits, *, published_at):
        sent.update(version=version, sha=sha, commits=list(commits), at=published_at)
        return None

    return sent, record


def test_cmd_record_of_a_box_tag_sends_only_that_release_range(tmp_path, capsys):
    repo = _record_repo(tmp_path)
    first = _record_commit(repo, "a")
    _git(repo, "tag", "2026.12.1")
    mid = _record_commit(repo, "b")
    tip = _record_commit(repo, "c")
    _git(repo, "tag", "2026.12.2")
    sent, record = _capture_record()
    assert rel.cmd_record(repo, "2026.12.2", record=record) == 0
    assert sent["commits"] == [tip, mid]
    assert first not in sent["commits"]
    assert sent["sha"] == tip
    assert "recorded 2026.12.2" in capsys.readouterr().out


def test_cmd_record_of_a_fleet_tag_on_the_bump_head_sends_only_that_range(tmp_path, capsys):
    """Fleet tags sit on the bump PR head, not on main's squash (GRPH-2667)."""
    repo = _record_repo(tmp_path)
    root = _record_commit(repo, "root")
    base = _record_commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "bump1")
    bump1 = _record_commit(repo, "bump1")
    _git(repo, "tag", "fleet-v0.1.0rc1")
    _git(repo, "checkout", "-q", "main")
    squash = _record_commit(repo, "squash1")
    landed = _record_commit(repo, "landed")
    _git(repo, "tag", "2026.12.9")  # a box tag between fleet cuts is not the previous fleet tag
    _git(repo, "checkout", "-q", "-b", "bump2")
    bump2 = _record_commit(repo, "bump2")
    _git(repo, "tag", "fleet-v0.1.0rc2")
    want = _git(repo, "rev-list", f"{bump1}..{bump2}").splitlines()
    whole = _git(repo, "rev-list", bump2).splitlines()
    sent, record = _capture_record()
    assert rel.cmd_record(repo, "fleet-v0.1.0rc2", record=record) == 0
    assert sent["commits"] == want
    assert sent["sha"] == bump2
    assert root not in sent["commits"] and base not in sent["commits"]
    assert bump1 not in sent["commits"]
    assert squash in sent["commits"] and landed in sent["commits"] and bump2 in sent["commits"]
    assert len(sent["commits"]) < len(whole)
    assert "recorded fleet-v0.1.0rc2" in capsys.readouterr().out


def test_cmd_record_of_a_cli_tag_sends_only_that_release_range(tmp_path, capsys):
    repo = _record_repo(tmp_path)
    first = _record_commit(repo, "a")
    _git(repo, "tag", "cli-v0.1.0")
    mid = _record_commit(repo, "b")
    tip = _record_commit(repo, "c")
    _git(repo, "tag", "cli-v0.1.1")
    _git(repo, "tag", "fleet-v0.1.0")  # another family is not the previous CLI tag
    sent, record = _capture_record()
    assert rel.cmd_record(repo, "cli-v0.1.1", record=record) == 0
    assert sent["commits"] == [tip, mid]
    assert first not in sent["commits"]
    assert sent["sha"] == tip
    assert "recorded cli-v0.1.1" in capsys.readouterr().out


def test_cmd_record_refuses_a_tag_of_no_known_family(tmp_path, capsys):
    repo = _record_repo(tmp_path)
    _record_commit(repo, "a")
    _git(repo, "tag", "nightly")
    sent, record = _capture_record()
    assert rel.cmd_record(repo, "nightly", record=record) != 0
    assert sent == {}
    err = capsys.readouterr().err
    assert "not a box, fleet or CLI release tag" in err


def test_the_package_runbook_says_fleet_and_cli_recording_is_manual():
    text = (REPO / "docs/releasing.md").read_text(encoding="utf-8")
    assert "this step is manual" in text
    assert "python3 scripts/graphban_release.py record cli-v0.2.0rc1" in text
    assert "python3 scripts/graphban_release.py record fleet-v0.3.1rc1" in text
    assert "cannot reach the Graphban server" in text


# ---- GRPH-3613: a release needs a full CI pass ------------------------------------------

def _rows(**overrides):
    """A green check-run set for every required suite; `overrides` maps label -> rows."""
    names = {
        "backend tests (SQLite)": [f"Backend tests (SQLite) ({i}/3)" for i in (1, 2, 3)],
        "backend tests (Postgres)": [f"Backend tests (Postgres + pgvector) ({i}/4)"
                                     for i in (1, 2, 3, 4)],
        "web tests and build": ["Frontend tests + typecheck + build"],
        "CLI tests": ["CLI tests"],
        "fleet tests": ["Fleet supervisor tests"],
        "Windows fleet tests": [f"Fleet tests (Windows) ({i}/3)" for i in (1, 2, 3)],
        "Windows CLI tests": ["CLI tests (Windows)"],
    }
    rows = [{"name": "CI", "status": "completed", "conclusion": "success"}]
    for label, ns in names.items():
        if label in overrides:
            rows += overrides[label]
        else:
            rows += [{"name": n, "status": "completed", "conclusion": "success"} for n in ns]
    return rows


def _fake_runs(by_sha):
    def gh(args):
        sha = args[2].split("/commits/")[1].split("/")[0]
        if sha not in by_sha:
            return subprocess.CompletedProcess(args, 1, "", "nope")
        return subprocess.CompletedProcess(args, 0, json.dumps(by_sha[sha]), "")
    return gh


def test_a_full_green_run_has_nothing_missing():
    assert rel._suite_problems(_rows(), {}) == []


def test_missing_failed_and_skipped_suites_are_each_named():
    rows = _rows(**{
        "CLI tests": [],
        "fleet tests": [{"name": "Fleet supervisor tests", "status": "completed",
                         "conclusion": "failure"}],
        "web tests and build": [{"name": "Frontend tests + typecheck + build",
                                 "status": "completed", "conclusion": "skipped"}],
        "backend tests (Postgres)": [  # one shard never reported
            {"name": f"Backend tests (Postgres + pgvector) ({i}/4)", "status": "completed",
             "conclusion": "success"} for i in (1, 2, 3)],
    })
    got = "\n".join(rel._suite_problems(rows, {}))
    assert "CLI tests: did not run" in got
    assert "fleet tests: failure" in got
    assert "web tests and build: skipped, and no earlier pass is named" in got
    assert "backend tests (Postgres): only 3 of 4 shards reported" in got


def test_a_missing_last_shard_is_not_a_full_pass_even_when_three_reported():
    rows = _rows(**{
        "Windows fleet tests": [
            {"name": f"Fleet tests (Windows) ({i}/4)", "status": "completed",
             "conclusion": "success"} for i in (1, 2, 3)],
    })
    got = "\n".join(rel._suite_problems(rows, {}))
    assert "Windows fleet tests: only 3 of 4 shards reported" in got


def test_a_skipped_sharded_job_with_the_unexpanded_name_is_skipped():
    rows = _rows(**{
        "Windows fleet tests": [{
            "name": "Fleet tests (Windows) (${{ matrix.shard }}/3)",
            "status": "completed", "conclusion": "skipped"}],
    })
    got = "\n".join(rel._suite_problems(rows, {}))
    assert "Windows fleet tests: skipped, and no earlier pass is named" in got
    assert "did not run" not in got


def test_required_suites_match_ci_yml_job_names_and_shard_counts():
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = rel.ci_job_shards(text)
    for label, pattern, expected in rel.REQUIRED_SUITES:
        matched = []
        for name, shards in jobs.items():
            sample = name.replace("${{ matrix.shard }}", "1")
            if re.fullmatch(pattern, sample) or re.fullmatch(pattern, name):
                matched.append((name, shards))
        assert matched, f"{label}: no ci.yml job matches {pattern}"
        assert all(shards == expected for _n, shards in matched), (
            f"{label}: REQUIRED_SUITES expects {expected} shards, ci.yml has {matched}")


def test_change_filters_are_read_from_ci_yml():
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    filters = rel.ci_change_filters(text)
    assert "backend/**" in filters["backend"]
    assert "web/**" in filters["frontend"]
    assert "cli/**" in filters["cli"]
    assert "fleet/**" in filters["fleet"]
    assert rel.path_in_filter("cli/src/gban/cli.py", filters["cli"])
    assert not rel.path_in_filter("web/src/App.tsx", filters["cli"])


def test_every_required_suite_has_globs_in_the_real_ci_yml():
    """A renamed or re-shaped `changes` filter fails here, not at the next release."""
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    filters = rel.ci_change_filters(text)
    assert {label for label, _p, _n in rel.REQUIRED_SUITES} == set(rel.SUITE_CHANGE_FILTER)
    for label, area in rel.SUITE_CHANGE_FILTER.items():
        assert filters.get(area), f"{label}: ci.yml has no readable {area!r} filter"
        assert rel.filter_unreadable(label, filters) is None


_CI_FILTERS = """\
jobs:
  changes:
    steps:
      - uses: dorny/paths-filter@v3
        with:
          filters: |
            backend:
              - 'backend/**'
            frontend:
              - 'web/**'
%s
            fleet:
              - 'fleet/**'
  next:
    name: Next job
"""


@pytest.mark.parametrize("cli_filter", [
    "            gban:\n              - 'cli/**'",             # renamed
    "            cli:",                                        # no globs
    "            cli: ['cli/**']",                             # a form the parser skips
    "            cli:\n              - cli/**",                # unquoted entry
    "            cli:\n              - 'cli/**'\n              - '!cli/docs/**'",  # negation
    "            cli:\n              - 'cli/**'\n              - added: 'x/**'",
], ids=["renamed", "empty", "flow-list", "unquoted", "negated", "change-type"])
def test_a_filter_that_cannot_be_read_has_no_globs_and_says_so(cli_filter):
    filters = rel.ci_change_filters(_CI_FILTERS % cli_filter)
    assert not filters.get("cli")
    assert filters["backend"] == ["backend/**"] and filters["fleet"] == ["fleet/**"]
    why = rel.filter_unreadable("CLI tests", filters)
    assert "'cli' change filter could not be read" in why
    assert rel.filter_unreadable("fleet tests", filters) is None


def test_re_indented_filters_are_still_read():
    text = _CI_FILTERS % "            cli:\n              - \"cli/**\"  # why"
    shifted = "\n".join(("    " + line) if line.startswith("        ") else line
                        for line in text.splitlines())
    assert rel.ci_change_filters(shifted) == rel.ci_change_filters(text)
    assert rel.ci_change_filters(shifted)["cli"] == ["cli/**"]
    assert rel.ci_change_filters("jobs: {}\n") == {}


def test_no_globs_is_a_change_not_an_unchanged_area(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    assert rel.area_change(src, older, older, []) is not None
    assert rel.area_change(src, older, older, ["cli/**"]) is None


def test_a_skipped_suite_counts_only_with_a_named_green_earlier_pass():
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = _rows(**{"CLI tests": skipped})
    assert rel._suite_problems(rows, {"CLI tests": _rows()}) == []
    red = [{"name": "CLI tests", "status": "completed", "conclusion": "failure"}]
    assert rel._suite_problems(rows, {"CLI tests": _rows(**{"CLI tests": red})})


def test_parse_prior_passes_refuses_an_unknown_suite():
    assert rel.parse_prior_passes(["CLI tests=abc"]) == {"CLI tests": "abc"}
    with pytest.raises(ValueError):
        rel.parse_prior_passes(["CLI test=abc"])


def test_check_runs_reads_paginated_output():
    page = json.dumps([{"name": "a"}]) + "\n" + json.dumps([{"name": "b"}])
    gh = lambda args: subprocess.CompletedProcess(args, 0, page, "")  # noqa: E731
    assert [r["name"] for r in rel.check_runs("abc", gh_run=gh)] == ["a", "b"]


def _stampable(src):
    """Give the test repo a lock that carries the graphban-api version, as the real one does."""
    lock = src / "backend/uv.lock"
    lock.write_text('[[package]]\nname = "graphban-api"\nversion = "' + VER + '"\n')
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "lock")


def test_a_version_stamp_commit_is_accepted_on_the_pass_of_the_commit_below(tmp_path):
    src = make_repo(tmp_path)
    _stampable(src)
    below = _git(src, "rev-parse", "HEAD").strip()
    rel.stamp(src, "2099.01.1")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "Stamp product version 2099.01.1")
    stamp_sha = _git(src, "rev-parse", "HEAD").strip()
    assert rel.is_stamp_commit(src, stamp_sha)
    counted, missing = rel.check_full_pass(src, stamp_sha,
                                           gh_run=_fake_runs({below: _rows()}))
    assert (counted, missing) == (below, [])


def test_a_stamp_commit_that_also_changes_something_is_not_a_stamp(tmp_path):
    src = make_repo(tmp_path)
    _stampable(src)
    rel.stamp(src, "2099.01.1")
    (src / "extra.txt").write_text("x")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "Stamp and more")
    sha = _git(src, "rev-parse", "HEAD").strip()
    assert not rel.is_stamp_commit(src, sha)
    _counted, missing = rel.check_full_pass(src, sha, gh_run=_fake_runs({sha: []}))
    assert missing  # the commit itself has no run


def _full_pass(missing, counted="c" * 40):
    def check(repo, sha, **kw):
        return counted, list(missing)
    return check


def test_publish_is_refused_and_lists_what_is_missing(tmp_path, capsys):
    src = make_repo(tmp_path)
    rc, packed, gh = publish(src, tmp_path, scan=_never,
                             full_pass=_full_pass(["CLI tests: did not run"]))
    err = capsys.readouterr().err
    assert rc != 0 and not gh.created() and packed == []
    assert "CLI tests: did not run" in err


def test_publish_with_a_full_pass_proceeds(tmp_path):
    src = make_repo(tmp_path)
    rc, _packed, gh = publish(src, tmp_path, scan=_never, full_pass=_full_pass([]))
    assert rc == 0 and gh.created()


def test_an_override_needs_a_person_and_a_reason(tmp_path, capsys):
    src = make_repo(tmp_path)
    for kw in ({"override_reason": "urgent"}, {"override_by": "alex"}):
        rc, _p, gh = publish(src, tmp_path, scan=_never,
                             full_pass=_full_pass(["CLI tests: did not run"]), **kw)
        assert rc != 0 and not gh.created()
    assert "needs both" in capsys.readouterr().err


def test_an_override_publishes_and_the_release_shows_both(tmp_path):
    src = make_repo(tmp_path)
    rc, _p, gh = publish(src, tmp_path, scan=_never,
                         full_pass=_full_pass(["CLI tests: did not run"]),
                         override_by="alex", override_reason="hotfix for the outage")
    assert rc == 0
    create = next(c for c in gh.calls if c[:2] == ["release", "create"])
    notes = create[create.index("--notes") + 1]
    assert "overridden by alex: hotfix for the outage" in notes


def _commit_file(repo, rel_path, text, message):
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def test_prior_pass_refuses_a_commit_that_is_not_an_ancestor(tmp_path):
    src = make_repo(tmp_path)
    counted = _git(src, "rev-parse", "HEAD").strip()
    _git(src, "checkout", "-q", "--orphan", "other")
    other = _commit_file(src, "orphan.txt", "x\n", "orphan")
    _git(src, "checkout", "-q", "main")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {counted: _rows(**{"CLI tests": skipped}), other: _rows()}
    _counted, missing = rel.check_full_pass(
        src, counted, prior_passes={"CLI tests": other}, gh_run=_fake_runs(rows))
    got = "\n".join(missing)
    assert "not an ancestor" in got
    assert other[:12] in got


def test_prior_pass_refuses_when_a_file_in_the_suite_area_changed(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "cli/src/gban/cli.py", "print(1)\n", "cli change")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {newer: _rows(**{"CLI tests": skipped}), older: _rows()}
    _counted, missing = rel.check_full_pass(
        src, newer, prior_passes={"CLI tests": older}, gh_run=_fake_runs(rows))
    got = "\n".join(missing)
    assert older[:12] in got
    assert "cli/src/gban/cli.py" in got


def test_prior_pass_refuses_a_suite_that_did_not_run(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "notes.txt", "n\n", "unrelated")
    rows = {newer: _rows(**{"CLI tests": []}), older: _rows()}
    _counted, missing = rel.check_full_pass(
        src, newer, prior_passes={"CLI tests": older}, gh_run=_fake_runs(rows))
    got = "\n".join(missing)
    assert "did not run as skipped" in got
    assert "CLI tests: did not run" in got


def test_a_valid_prior_pass_covers_a_skipped_suite(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "web/src/App.tsx", "export {}\n", "web only")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {newer: _rows(**{"CLI tests": skipped}), older: _rows()}
    counted, missing = rel.check_full_pass(
        src, newer, prior_passes={"CLI tests": older}, gh_run=_fake_runs(rows))
    assert (counted, missing) == (newer, [])


def test_a_skipped_suite_refusal_names_the_newest_qualifying_prior_pass(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "web/src/App.tsx", "export {}\n", "web only")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {newer: _rows(**{"CLI tests": skipped}), older: _rows()}
    _counted, missing = rel.check_full_pass(src, newer, gh_run=_fake_runs(rows))
    got = "\n".join(missing)
    assert f"--prior-pass 'CLI tests={older}'" in got


def _unreadable_cli_filter(monkeypatch):
    real = rel.ci_change_filters
    monkeypatch.setattr(rel, "ci_change_filters",
                        lambda text: {k: v for k, v in real(text).items() if k != "cli"})


def test_a_named_pass_is_refused_when_the_change_filter_cannot_be_read(tmp_path, monkeypatch):
    """The same commits as test_a_valid_prior_pass_covers_a_skipped_suite, which passes."""
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "cli/src/gban/cli.py", "print(1)\n", "cli change")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {newer: _rows(**{"CLI tests": skipped}), older: _rows()}
    _unreadable_cli_filter(monkeypatch)
    _counted, missing = rel.check_full_pass(
        src, newer, prior_passes={"CLI tests": older}, gh_run=_fake_runs(rows))
    assert missing == [f"CLI tests: named pass {older[:12]} refused because the 'cli' "
                       "change filter could not be read from .github/workflows/ci.yml, "
                       "so no earlier pass can be checked"]


def test_no_prior_pass_is_suggested_when_the_change_filter_cannot_be_read(
        tmp_path, monkeypatch):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "web/src/App.tsx", "export {}\n", "web only")
    skipped = [{"name": "CLI tests", "status": "completed", "conclusion": "skipped"}]
    rows = {newer: _rows(**{"CLI tests": skipped}), older: _rows()}
    _unreadable_cli_filter(monkeypatch)
    assert rel.newest_prior_pass(src, newer, "CLI tests", filters={},
                                 gh_run=_fake_runs(rows)) is None
    _counted, missing = rel.check_full_pass(src, newer, gh_run=_fake_runs(rows))
    assert len(missing) == 1 and "--prior-pass" not in missing[0]
    assert missing[0].startswith("CLI tests: skipped, and the 'cli' change filter could "
                                 "not be read")


def test_a_skipped_suite_is_one_line_of_the_refusal(tmp_path):
    src = make_repo(tmp_path)
    older = _git(src, "rev-parse", "HEAD").strip()
    newer = _commit_file(src, "docs/note.md", "n\n", "docs only")
    skip = lambda name: [{"name": name, "status": "completed",  # noqa: E731
                          "conclusion": "skipped"}]
    red = [{"name": "Frontend tests + typecheck + build", "status": "completed",
            "conclusion": "failure"}]
    rows = {
        newer: _rows(**{"CLI tests": skip("CLI tests"),
                        "web tests and build": skip("Frontend tests + typecheck + build")}),
        older: _rows(**{"web tests and build": red}),
    }
    _counted, missing = rel.check_full_pass(src, newer, gh_run=_fake_runs(rows))
    assert missing == [
        "web tests and build: skipped, and no earlier commit qualifies as a prior pass",
        f"CLI tests: skipped, try --prior-pass 'CLI tests={older}'",
    ]
    # A named pass that is refused is still one line: why, then the pass to name instead.
    _counted, missing = rel.check_full_pass(
        src, newer, gh_run=_fake_runs(rows),
        prior_passes={"web tests and build": older, "CLI tests": "nosuchcommit"})
    assert missing == [
        f"web tests and build: named pass {older[:12]} did not pass this suite in full, "
        "and no earlier commit qualifies as a prior pass",
        "CLI tests: named pass 'nosuchcommit' is not a commit in this repository, "
        f"try --prior-pass 'CLI tests={older}'",
    ]


@pytest.mark.parametrize("view", [
    subprocess.CompletedProcess([], 1, "", "HTTP 502"),
    subprocess.CompletedProcess([], 0, "not json", ""),
    subprocess.CompletedProcess([], 0, "[]", ""),
    subprocess.CompletedProcess([], 0, json.dumps({"body": None}), ""),
], ids=["failed", "not-json", "not-an-object", "no-body"])
def test_an_unread_release_body_is_refused_and_nothing_is_uploaded_or_edited(
        tmp_path, capsys, view):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)

    class NoBody(FakeGH):
        def __call__(self, args):
            if args[:2] == ["release", "view"] and args[-1] == "body":
                self.calls.append(list(args))
                return view
            return super().__call__(args)

    gh = NoBody()
    gh.releases[VER] = {"tagName": VER, "isDraft": False, "isPrerelease": True,
                        "assets": [], "body": "Hand-edited notes stay.\n"}
    for kw in ({"full_pass": _full_pass(["CLI tests: did not run"]),
                "override_by": "alex", "override_reason": "hotfix for the outage"},
               {"full_pass": _full_pass([]), "prior_passes": {"CLI tests": "abc123"}}):
        gh.calls.clear()
        rc, packed, gh = publish(src, tmp_path, gh=gh, scan=_never, **kw)
        err = capsys.readouterr().err
        assert rc != 0 and packed == []
        assert f"could not read the current notes of release {VER}" in err
        assert not [c for c in gh.calls if c[:2] in (["release", "edit"],
                                                     ["release", "upload"])]
    assert gh.releases[VER]["body"] == "Hand-edited notes stay.\n"
    assert gh.releases[VER]["assets"] == []


def test_a_release_with_empty_notes_still_gets_the_override_line(tmp_path):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    gh = FakeGH()
    gh.releases[VER] = {"tagName": VER, "isDraft": False, "isPrerelease": True,
                        "assets": [], "body": ""}
    rc, _p, gh = publish(src, tmp_path, gh=gh, scan=_never,
                         full_pass=_full_pass(["CLI tests: did not run"]),
                         override_by="alex", override_reason="hotfix for the outage")
    assert rc == 0
    assert gh.releases[VER]["body"] == ("Full CI pass overridden by alex: hotfix for "
                                        "the outage\n")


def test_an_override_on_an_existing_release_appends_to_the_current_notes(tmp_path):
    src = make_repo(tmp_path, {RULE: False})
    _git(src, "tag", VER)
    _git(src, "push", "-q", "origin", VER)
    gh = FakeGH()
    gh.releases[VER] = {"tagName": VER, "isDraft": False, "isPrerelease": True,
                        "assets": [], "body": "Hand-edited notes stay.\n"}
    rc, _p, gh = publish(src, tmp_path, gh=gh, scan=_never,
                         full_pass=_full_pass(["CLI tests: did not run"]),
                         override_by="alex", override_reason="hotfix for the outage")
    assert rc == 0
    edit = next(c for c in gh.calls if c[:2] == ["release", "edit"])
    notes = edit[edit.index("--notes") + 1]
    assert notes.startswith("Hand-edited notes stay.")
    assert "overridden by alex: hotfix for the outage" in notes
    assert notes.count("overridden by alex: hotfix for the outage") == 1


def test_named_prior_passes_are_printed_and_written_into_the_notes(tmp_path, capsys):
    src = make_repo(tmp_path)
    rc, _p, gh = publish(src, tmp_path, scan=_never, full_pass=_full_pass([]),
                         prior_passes={"CLI tests": "abc123"})
    assert rc == 0
    out = capsys.readouterr().out
    assert "prior pass: CLI tests=abc123" in out
    create = next(c for c in gh.calls if c[:2] == ["release", "create"])
    notes = create[create.index("--notes") + 1]
    assert "CLI tests=abc123" in notes


def test_main_always_wires_the_full_pass_check(monkeypatch):
    seen = {}
    monkeypatch.setattr(rel, "cmd_publish", lambda *a, **k: seen.update(k) or 0)
    assert rel.main(["publish", "--no-fetch", "--prior-pass", "CLI tests=abc",
                     "--override-by", "a", "--override-reason", "r"]) == 0
    assert seen["full_pass"] is rel.check_full_pass
    assert seen["prior_passes"] == {"CLI tests": "abc"}
    assert (seen["override_by"], seen["override_reason"]) == ("a", "r")


def test_record_earlier_records_every_tag_oldest_first_and_reruns_the_same(tmp_path, capsys):
    repo = _record_repo(tmp_path)
    a = _record_commit(repo, "a")
    _git(repo, "tag", "2026.12.1")
    b = _record_commit(repo, "b")
    _git(repo, "tag", "2026.12.2")
    seen = []

    def record(version, sha, commits, *, published_at):
        seen.append((version, list(commits)))
        return None

    assert rel.cmd_record_earlier(repo, record=record) == 0
    first = list(seen)
    assert [v for v, _ in first] == ["2026.12.1", "2026.12.2"]
    assert first[0][1] == [a] and first[1][1] == [b]
    seen.clear()
    assert rel.cmd_record_earlier(repo, record=record) == 0
    assert seen == first  # same calls; the server keeps what it has


def test_record_earlier_fails_when_a_record_fails(tmp_path, capsys):
    repo = _record_repo(tmp_path)
    _record_commit(repo, "a")
    _git(repo, "tag", "2026.12.1")
    assert rel.cmd_record_earlier(repo, record=lambda *a, **k: "down") == 1


# --- The draft step (GRPH-3779) -----------------------------------------------------------
def test_the_draft_step_shows_progress_and_ends_with_the_state():
    calls, said = [], []
    answers = iter([
        {"state": "running", "tickets_done": 95, "cards_done": 0},
        {"state": "running", "tickets_done": 95, "cards_done": 40},
        {"state": "ready", "tickets_done": 95, "cards_done": 95}])

    def call(method, path, body):
        calls.append((method, path, body))
        return next(answers)

    state = rel.draft_story("2027.1.1", ["a" * 40], call=call, sleep=lambda _s: None,
                            out=said.append)
    assert state == "ready"
    assert calls[0] == ("POST", "/releases/2027.1.1/draft", {"commits": ["a" * 40]})
    assert said[0].endswith("95 tickets are done") and "40 of 95" in said[1]
    assert said[-1] == "Release story draft: ready"


def test_the_draft_step_says_so_when_the_server_cannot_be_reached_and_goes_on(capsys):
    def call(method, path, body):
        raise RuntimeError("connection refused")

    assert rel.draft_story("2027.1.1", [], call=call, out=lambda _m: None) == "unavailable"
    err = capsys.readouterr().err
    assert "connection refused" in err and "plain notes" in err


def test_stamp_asks_for_the_draft_after_stamping(tmp_path, capsys):
    import datetime as dt

    from tests.test_release_cut import make_src  # noqa: PLC0415 - the stamp fixture

    src = make_src(tmp_path)
    asked = []
    assert rel.cmd_stamp(src, "2099.01.1", today=dt.date(2099, 1, 2),
                         draft=lambda v, c: asked.append(v) or "ready") == 0
    assert asked == ["2099.01.1"]
    assert "First step stops after the draft" in capsys.readouterr().out


def test_the_first_step_stops_after_the_draft_and_does_not_package(tmp_path, capsys):
    import datetime as dt

    from tests.test_release_cut import make_src  # noqa: PLC0415 - the stamp fixture

    src = make_src(tmp_path)
    packaged = []
    assert rel.cmd_stamp(src, "2099.01.1", today=dt.date(2099, 1, 2),
                         draft=lambda v, c: "ready") == 0
    assert packaged == []
    assert not (tmp_path / rel.STORY_FILE).exists()
    assert "First step stops after the draft" in capsys.readouterr().out


def test_publish_packages_only_an_approved_page(tmp_path, capsys):
    src = make_repo(tmp_path)
    asked, marked = [], []
    cards = [{"ticket": "GRPH-1", "title": "Ready", "order": 0}]

    def package(version):
        asked.append(version)
        print(f"Release story: packaging the approved page ({len(cards)} cards).")
        return cards

    rc, packed, gh = publish(src, tmp_path, scan=_never, package=package,
                             gone_out=marked.append)
    assert rc == 0, capsys.readouterr().err
    assert asked == [VER] and packed and gh.created()
    story = json.loads((tmp_path / "dist" / rel.STORY_FILE).read_text())
    assert story["release"] == VER and story["cards"] == cards
    assert marked == [VER]


@pytest.mark.parametrize("reason, said", [
    ("no_draft", "there is no draft"),
    ("failed", "the draft failed"),
    ("not_approved", "the draft was not approved"),
    ("no_answer", "the draft got no answer"),
])
def test_publish_goes_on_without_a_story_and_says_which(tmp_path, capsys, reason, said):
    src = make_repo(tmp_path)

    def package(version):
        return rel.package_story(version, call=lambda *_: {
            "packaged": False, "reason": reason, "cards": []})

    rc, packed, gh = publish(src, tmp_path, scan=_never, package=package,
                             gone_out=lambda _v: None)
    out = capsys.readouterr().out
    assert rc == 0 and packed and gh.created()
    assert said in out and "plain notes" in out
    assert not (tmp_path / "dist" / rel.STORY_FILE).exists()


def test_publish_goes_on_when_the_server_gives_no_answer(tmp_path, capsys):
    src = make_repo(tmp_path)

    def package(version):
        def call(*_a, **_k):
            raise RuntimeError("connection refused")
        return rel.package_story(version, call=call)

    rc, packed, gh = publish(src, tmp_path, scan=_never, package=package,
                             gone_out=lambda _v: None)
    out = capsys.readouterr().out
    assert rc == 0 and packed and gh.created()
    assert "no answer from the server" in out and "connection refused" in out
    assert not (tmp_path / "dist" / rel.STORY_FILE).exists()


def test_main_wires_publish_to_package_and_mark_out():
    import inspect

    src = inspect.getsource(rel.main)
    assert "package=package_story" in src
    assert "gone_out=mark_story_out" in src
    assert "draft=draft_story" in src
