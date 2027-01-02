from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from gbfleet import cli
from gbfleet.bench import harvest as H
from gbfleet.client import Graphban, ObservationRefused

PYTEST = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider"
CMDS = {"py": PYTEST}
FLAKY = (
    "import os\n\n\ndef test_flaky():\n"
    "    p = os.environ['GB_COUNTER']\n"
    "    n = (int(open(p).read()) if os.path.exists(p) else 0) + 1\n"
    "    open(p, 'w').write(str(n))\n"
    "    import flakymod\n    assert flakymod.ok()\n    assert n != 5\n"
)


def git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "PATH": __import__("os").environ["PATH"], "HOME": str(repo)}
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env)
    return done.stdout.strip()


def merge(repo: Path, name: str, files: dict[str, str]) -> None:
    git(repo, "checkout", "-q", "-b", name, "main")
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"work {name}")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", f"Merge {name} GRPH-{len(name)}", name)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GB_COUNTER", str(tmp_path / "counter"))
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "README").write_text("x")
    (r / "passing.py").write_text("")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    merge(r, "good", {"goodmod.py": "def ok():\n    return True\n",
                      "tests/test_good.py": "import goodmod\n\n\ndef test_it():\n    assert goodmod.ok()\n"})
    merge(r, "greenparent", {"tests/test_green.py": "def test_it():\n    assert True\n"})
    merge(r, "notests", {"src_only.py": "x = 1\n"})
    merge(r, "flaky", {"flakymod.py": "def ok():\n    return True\n", "tests/test_flaky.py": FLAKY})
    return r


def run(repo, **kw):
    return H.harvest(repo, since="", commands=CMDS, **kw)


def by_reason(found):
    return {d.title.split()[1]: d.reason for d in found.dropped}


def test_red_to_green_merge_is_proposed_and_the_rest_dropped(repo):
    found = run(repo)
    assert [c.title.split()[1] for c in found.candidates] == ["good"]
    c = found.candidates[0]
    merge_sha = git(repo, "log", "--merges", "--first-parent", "--grep=Merge good", "--format=%H")
    assert c.merge_sha == merge_sha
    assert c.base_sha == git(repo, "rev-parse", f"{merge_sha}^1")
    assert c.tests == ["tests/test_good.py"] and c.touchpoints == ["goodmod.py"]
    assert by_reason(found) == {"greenparent": "green_at_parent", "notests": "no_tests",
                                "flaky": "flaky"}


def test_a_check_run_once_lets_the_flaky_merge_through(repo):
    """Sabotage: running the check once instead of 3 times proposes the flaky merge."""
    found = run(repo, runs=1)
    assert "flaky" in [c.title.split()[1] for c in found.candidates]


def test_harvest_writes_nothing_to_the_server(repo, monkeypatch):
    calls = []

    class Fake:
        def __init__(self, *a, **k):
            calls.append("init")

        def __getattr__(self, name):
            calls.append(name)
            raise AssertionError(name)

    monkeypatch.setattr(cli, "Graphban", Fake)
    monkeypatch.setattr(H, "PY_COMMAND", PYTEST)
    assert cli.main(["bench", "harvest", "--repo", str(repo), "--since", ""]) == 0
    assert calls == []
    assert "good" in H.load_candidates(repo)["h-" + git(
        repo, "log", "--merges", "--first-parent", "--grep=Merge good", "--format=%H")[:10]].title


def test_test_pattern_mirrors_the_backend():
    text = (Path(__file__).resolve().parents[2] / "backend/app/services/harness.py").read_text()
    m = re.search(r'_TEST_RE = re\.compile\(\s*((?:r?"[^"]*"\s*)+),', text)
    body = "".join(re.findall(r'r?"([^"]*)"', m.group(1)))
    assert body == H.TEST_RE_SOURCE


class AdoptFake:
    allowed = frozenset()

    def __init__(self, *a, **k):
        self.sent = None

    def call(self, tool, **k):
        return {"description": "Do it.\n\n## Acceptance\n- it works\n"}

    def get_suite(self, project_id):
        return {"version": 4, "tasks": []}

    def adopt_suite(self, *, expected_version, tasks):
        self.sent = (expected_version, tasks)
        raise ObservationRefused("HTTP 409", status=409,
                                 body=json.dumps({"current_version": 7}))


def test_adopt_sends_expected_version_and_a_409_prints_the_current_one(repo, monkeypatch, capsys):
    monkeypatch.setattr(H, "PY_COMMAND", PYTEST)
    cli.main(["bench", "harvest", "--repo", str(repo), "--since", ""])
    cid = next(iter(H.load_candidates(repo)))
    fake = AdoptFake()
    monkeypatch.setattr(cli, "Graphban", lambda *a, **k: fake)
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    code = cli.main(["bench", "adopt", cid, "--repo", str(repo), "--server", "http://x",
                     "--project", "p"])
    assert code == 1
    assert fake.sent[0] == 4 and fake.sent[1][0]["id"] == cid
    assert "current version is 7" in capsys.readouterr().err


def test_client_adopt_posts_expected_version_and_surfaces_409_body():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(409, json={"current_version": 9})

    g = Graphban("http://x", "k", project_id="p")
    g._http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ObservationRefused) as e:
        g.adopt_suite(expected_version=3, tasks=[{"id": "a"}])
    assert seen["path"] == "/api/bench/suite/adopt" and seen["body"]["expected_version"] == 3
    assert e.value.status == 409 and json.loads(e.value.body)["current_version"] == 9


GOOD_TEST = "import goodmod\n\n\ndef test_it():\n    assert goodmod.ok()\n"


def _commit_on_main(repo: Path, files: dict[str, str], msg: str) -> str:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def test_squash_commit_with_pr_suffix_is_proposed_with_its_parent_as_base(repo):
    parent = git(repo, "rev-parse", "HEAD")
    sha = _commit_on_main(repo, {"sqmod.py": "def ok():\n    return True\n",
                                 "tests/test_sq.py": GOOD_TEST.replace("goodmod", "sqmod")}, "Add sq (#12)")
    found = run(repo)
    c = next(c for c in found.candidates if c.merge_sha == sha)
    assert c.base_sha == parent and c.tests == ["tests/test_sq.py"]


def test_single_parent_commit_without_pr_suffix_is_not_scanned(repo):
    sha = _commit_on_main(repo, {"plmod.py": "def ok():\n    return True\n",
                                 "tests/test_pl.py": GOOD_TEST.replace("goodmod", "plmod")}, "plain commit")
    found = run(repo)
    assert sha not in [c.merge_sha for c in found.candidates]
    assert sha not in [d.merge_sha for d in found.dropped]


SVC_FILES = {"svc/pyproject.toml": "[project]\nname='svc'\n", "svc/.gitignore": ".venv\n"}
SVC_MERGE = {"svc/svcmod.py": "def ok():\n    return True\n",
             "svc/tests/test_svc.py": GOOD_TEST.replace("goodmod", "svcmod")}
# `python -m pytest` puts the cwd on sys.path, so svc/tests/test_svc.py imports `svcmod`
# only when the check runs from svc/ — from the repo root it is red at the merge too.
SVC_COMMAND = "python -m pytest -q -p no:cacheprovider -p no:randomly"


def _harvest_svc(repo: Path, monkeypatch) -> list:
    _commit_on_main(repo, SVC_FILES, "component")
    _commit_on_main(repo, SVC_MERGE, "Add svc (#13)")
    monkeypatch.setattr(H, "PY_COMMAND", SVC_COMMAND)
    found = H.harvest(repo, since="")
    return [c for c in found.candidates if c.title.startswith("Add svc")]


def test_component_in_subdirectory_is_harvested_red_to_green(repo, monkeypatch):
    cand = _harvest_svc(repo, monkeypatch)
    assert cand and cand[0].tests == ["svc/tests/test_svc.py"]


@pytest.mark.skipif(sys.platform == "win32", reason="the fake venv interpreter is a sh script")
def test_component_in_subdirectory_runs_from_its_own_venv(repo, monkeypatch, tmp_path):
    venv = repo / "svc" / ".venv" / "bin"
    venv.mkdir(parents=True)
    py = venv / "python"
    py.write_text(f"#!/bin/sh\npwd > \"$GB_CWD\"\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    py.chmod(0o755)
    monkeypatch.setenv("GB_CWD", str(tmp_path / "cwd"))
    cand = _harvest_svc(repo, monkeypatch)
    assert cand and cand[0].tests == ["svc/tests/test_svc.py"]
    assert (tmp_path / "cwd").read_text().strip().endswith("/svc")


def test_bench_toml_override_wins_over_discovery(repo):
    (repo / ".gbfleet").mkdir()
    (repo / ".gbfleet" / "bench.toml").write_text(
        f"[[check]]\nprefix = 'svc/'\ncwd = 'svc'\ncommand = '{sys.executable} -m pytest -q'\n")
    from gbfleet.bench import validate as V
    tree = repo
    argv, cwd = V.resolve_check(repo, tree, V.Check("python -m pytest -q", ("svc/tests/test_x.py",)))
    assert argv == [sys.executable, "-m", "pytest", "-q", "tests/test_x.py"] and cwd == "svc"


def test_discovery_uses_nearest_manifest_and_relative_paths(repo):
    (repo / "svc" / "tests").mkdir(parents=True)
    (repo / "svc" / "pyproject.toml").write_text("")
    from gbfleet.bench import validate as V
    argv, cwd = V.resolve_check(repo, repo, V.Check("python -m pytest -q", ("svc/tests/test_x.py",)))
    assert cwd == "svc" and argv[-1] == "tests/test_x.py" and argv[0] == sys.executable
    argv, cwd = V.resolve_check(repo, repo, V.Check("python -m pytest -q", ("tests/test_good.py",)))
    assert cwd == "" and argv[-1] == "tests/test_good.py"


def test_venv_interpreter_path_is_one_argument(tmp_path):
    # A path with a space (and, on Windows, backslashes) must reach argv unsplit.
    root = tmp_path / "my repo"
    (root / "svc" / ".venv" / "bin").mkdir(parents=True)
    (root / "svc" / "pyproject.toml").write_text("")
    interp = root / "svc" / ".venv" / "bin" / "python"
    interp.write_text("")
    from gbfleet.bench import validate as V
    argv, cwd = V.resolve_check(root, root, V.Check("python -m pytest -q", ("svc/tests/test_x.py",)))
    assert argv == [str(interp), "-m", "pytest", "-q", "tests/test_x.py"] and cwd == "svc"


def test_relative_repo_still_finds_the_component_venv(tmp_path, monkeypatch):
    # `--repo .`: the check runs from the throwaway tree, so the interpreter must be absolute.
    (tmp_path / "svc" / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "svc" / "pyproject.toml").write_text("")
    (tmp_path / "svc" / ".venv" / "bin" / "python").write_text("")
    monkeypatch.chdir(tmp_path)
    from gbfleet.bench import validate as V
    argv, _ = V.resolve_check(Path("."), tmp_path, V.Check("python -m pytest", ("svc/tests/test_x.py",)))
    assert Path(argv[0]).is_absolute() and Path(argv[0]) == (tmp_path / "svc/.venv/bin/python").resolve()


def test_src_layout_component_tests_the_tree_not_an_editable_install(tmp_path):
    from gbfleet.bench import validate as V
    (tmp_path / "src").mkdir()
    assert V.check_env(tmp_path)["PYTHONPATH"].split(__import__("os").pathsep)[0] == str(tmp_path / "src")
    assert V.check_env(tmp_path / "nosrc").get("PYTHONPATH") == __import__("os").environ.get("PYTHONPATH")


def test_a_missing_test_runner_drops_the_merge_as_check_unrunnable_not_red(repo):
    found = H.harvest(repo, since="", commands={"py": f"{sys.executable} -m no_such_runner_mod",
                                                 "js": f"{sys.executable} -m no_such_runner_mod"})
    reasons = by_reason(found)
    assert reasons["good"] == "check_unrunnable"
    assert "red_at_merge" not in reasons.values() and not found.candidates


def test_a_conftest_importing_the_new_module_is_still_a_red_to_green_candidate(repo):
    """A conftest import error at the parent is a red tree (pytest exit 4), not a missing runner."""
    merge(repo, "conftestnew", {"cnewmod.py": "def ok():\n    return True\n",
                                "cpkg/tests/conftest.py": "import cnewmod\n",
                                "cpkg/tests/test_c.py": "def test_it():\n    assert True\n"})
    found = run(repo)
    assert "conftestnew" in [c.title.split()[1] for c in found.candidates], found.dropped


def test_a_js_merge_with_no_node_modules_drops_as_check_unrunnable(repo):
    merge(repo, "jsonly", {"web/package.json": "{}", "web/src/a.test.ts": "test('x', () => {})\n"})
    assert by_reason(run(repo))["jsonly"] == "check_unrunnable"


TWO_COMPONENTS = {
    "pa/pyproject.toml": "[project]\nname='pa'\n", "pb/pyproject.toml": "[project]\nname='pb'\n",
}


def test_a_merge_with_tests_in_two_components_is_one_candidate(repo):
    _commit_on_main(repo, TWO_COMPONENTS, "components")
    merge(repo, "twocomp", {
        "pa/pamod.py": "def ok():\n    return True\n",
        "pa/tests/test_pa.py": GOOD_TEST.replace("goodmod", "pamod"),
        "pb/pbmod.py": "def ok():\n    return True\n",
        "pb/tests/test_pb.py": GOOD_TEST.replace("goodmod", "pbmod")})
    cands = {c.title.split()[1]: c for c in run(repo).candidates}
    assert cands["twocomp"].tests == ["pa/tests/test_pa.py", "pb/tests/test_pb.py"]


def test_a_two_component_merge_green_at_parent_in_one_is_dropped(repo):
    """Every component's tests must be red at the parent, not just one of them."""
    _commit_on_main(repo, dict(TWO_COMPONENTS, **{"pb/tests/test_pb.py": "def test_it():\n    pass\n"}),
                    "components")
    merge(repo, "halfgreen", {
        "pa/pamod.py": "def ok():\n    return True\n",
        "pa/tests/test_pa.py": GOOD_TEST.replace("goodmod", "pamod"),
        "pb/tests/test_pb.py": "def test_it():\n    assert 1\n"})
    found = run(repo)
    assert by_reason(found)["halfgreen"] == "green_at_parent"
    assert [d.detail for d in found.dropped if d.title.split()[1] == "halfgreen"] == ["pb"]


def _cand(**kw):
    base = dict(id="h-1", merge_sha="m", base_sha="b", title="Fix the thing (#9)", command="python -m pytest -q",
                tests=["tests/test_x.py"], touchpoints=["a.py"], item="GRPH-5", body="")
    base.update(kw)
    return H.Candidate(**base)


def test_adopt_carries_the_items_description_and_acceptance_not_the_title():
    item = {"description": "Make X retry.\n\n## Acceptance\n- retries 3 times\n- gives up after\n"}
    c = _cand()
    spec = H.resolve_spec(c, lambda i: item)
    task = H.to_task(c, "B7", spec)
    assert task["description"] == "Make X retry."
    assert task["acceptance"][:2] == ["retries 3 times", "gives up after"]
    assert "tests/test_x.py" not in " ".join(task["acceptance"])


def test_no_item_and_empty_body_is_no_spec_and_body_is_used_otherwise():
    assert H.resolve_spec(_cand(item="", body=""), lambda i: None) is None
    assert H.resolve_spec(_cand(body="Co-Authored-By: x"), lambda i: None) is None
    assert H.resolve_spec(_cand(item="", body="Do the thing."))["description"] == "Do the thing."


def test_adopt_drops_no_spec_candidate_without_posting(repo, monkeypatch, capsys):
    monkeypatch.setattr(H, "PY_COMMAND", PYTEST)
    cli.main(["bench", "harvest", "--repo", str(repo), "--since", ""])
    cid = next(iter(H.load_candidates(repo)))
    fake = AdoptFake()
    fake.call = lambda tool, **k: {}
    monkeypatch.setattr(cli, "Graphban", lambda *a, **k: fake)
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    assert cli.main(["bench", "adopt", cid, "--repo", str(repo), "--server", "http://x",
                     "--project", "p"]) == 1
    assert fake.sent is None and "no_spec" in capsys.readouterr().out


def test_web_features_merge_is_labelled_b5_not_b7():
    assert H.capabilities_for_paths(
        ["web/src/features/a.tsx", "web/src/features/a.test.tsx"]) == ["B5"]
    c = _cand(touchpoints=["web/src/features/a.tsx"])
    assert H.to_task(c, spec={"description": "d", "acceptance": []})["capabilities"] == ["B5"]
    assert H.to_task(c, "B7", {"description": "d", "acceptance": []})["capabilities"] == ["B7"]


def test_hybrid_path_keeps_every_matching_layer_leaf():
    """A path that matches two layers keeps both leaves. Sabotage: decide B leaves from
    `_layer`, which returns only the first match, and the second leaf disappears."""
    assert H.capabilities_for_paths(
        ["cli/tests/fixtures/ruby/lib/app/models/user.rb"]) == ["A4", "B4", "B7"]
    assert H.capabilities_for_paths(["web/src/lib/models/x.ts"]) == ["A4", "B4", "B5"]
    assert H.capabilities_for_paths(["fleet/src/gbfleet/services/x.py"]) == ["B3", "B7"]
    assert H.capabilities_for_paths(["web/src/features/routers/a.ts"]) == ["B1", "B5"]


def test_size_band_follows_file_count():
    def band(n):
        c = _cand(touchpoints=[f"f{i}.py" for i in range(n)])
        return H.to_task(c, spec={"description": "d", "acceptance": []})["size_band"]
    assert [band(1), band(2), band(4), band(5)] == ["S", "M", "M", "L"]


def test_harvest_drops_three_label_merge_and_keeps_two_label_merge(repo):
    def files(name, extra):
        return {f"{name}mod.py": "def ok():\n    return True\n",
                f"tests/test_{name}.py": f"import {name}mod\n\n\ndef test_it():\n    assert {name}mod.ok()\n",
                **extra}
    merge(repo, "three", files("three", {"web/src/features/a.ts": "x", "docs/three.md": "x",
                                         "backend/app/routers/r.py": ""}))
    merge(repo, "two", files("two", {"web/src/features/b.ts": "x", "docs/two.md": "x"}))
    found = run(repo)
    dropped = {d.title.split()[1]: d for d in found.dropped}
    assert dropped["three"].reason == "too_many_capabilities"
    assert all(c in dropped["three"].detail for c in ("B1", "B5", "E3"))
    assert "two" in [c.title.split()[1] for c in found.candidates]


def test_adopt_refuses_three_label_candidate_unless_capability_given(repo, monkeypatch, capsys):
    three = _cand(id="h-3", touchpoints=["backend/app/routers/x.py", "web/src/features/a.ts", "docs/x.md"])
    two = _cand(id="h-2", touchpoints=["web/src/features/a.ts", "docs/x.md"])
    monkeypatch.setattr(H, "load_candidates", lambda r: {"h-3": three, "h-2": two})
    monkeypatch.setattr(H, "resolve_spec", lambda c, f: {"description": "d", "acceptance": []})
    for cap, expect in ((None, ["h-2"]), ("B5", ["h-3", "h-2"])):
        class OkFake(AdoptFake):
            def adopt_suite(self, *, expected_version, tasks):
                self.sent = tasks
                return {"version": 5}

        fake = OkFake()
        monkeypatch.setattr(cli, "Graphban", lambda *a, **k: fake)
        monkeypatch.setenv("GBFLEET_API_KEY", "k")
        argv = ["bench", "adopt", "h-3", "h-2", "--repo", str(repo), "--server", "http://x",
                "--project", "p", "--expected-version", "1"]
        if cap:
            argv += ["--capability", cap]
        assert cli.main(argv) == 0
        assert [t["id"] for t in fake.sent] == expect
        out = capsys.readouterr().out
        assert ("too_many_capabilities" in out) == (cap is None)
        if cap:
            assert fake.sent[0]["capabilities"] == ["B5"]


# --- review tasks from send-backs (GRPH-3704) ---------------------------------------------------


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def _sendback_repo(tmp_path):
    from gbfleet.bench import review as R

    r = tmp_path / "sb"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    base = _commit(r, {"README": "x"}, "base")
    git(r, "checkout", "-q", "-b", "work")
    bad = _commit(r, {"mod.py": "def ok():\n    return False\n"}, "add mod GRPH-1")
    fixed = _commit(r, {"mod.py": "def ok():\n    return True\n",
                        "tests/test_mod.py": "import mod\n\n\ndef test_it():\n    assert mod.ok()\n"},
                    "fix mod with a test")
    untested = _commit(r, {"other.py": "y = 2\n"}, "fix without a test")
    green = _commit(r, {"tests/test_green.py": "def test_g():\n    assert True\n"}, "test already green")
    return R, r, base, bad, fixed, untested, green


def test_sendback_pair_kept_only_when_red_then_green_and_dropped_with_reason(tmp_path):
    R, r, base, bad, fixed, untested, green = _sendback_repo(tmp_path)
    pairs = [
        {"sent_back": bad, "signed_off": fixed, "item": "GRPH-1"},
        {"sent_back": fixed, "signed_off": untested},
        {"sent_back": untested, "signed_off": green},
        {"sent_back": "deadbeef", "signed_off": fixed},
        {"sent_back": fixed, "signed_off": bad},
    ]
    tasks, dropped = R.harvest_sendbacks(r, pairs, commands=CMDS)
    assert [(t["expect"], t["ref"]) for t in tasks] == [("bounce", bad), ("sign_off", fixed)]
    assert all(t["kind"] == "review" and t["base_sha"] == base for t in tasks)
    for t in tasks:  # the whole change is in the diff, and nothing gives the answer away
        assert git(r, "diff", "--name-only", t["base_sha"], t["ref"]).strip()
        assert "fix mod" not in t["title"] + t["description"]
        assert "sentback" not in t["id"] and "signedoff" not in t["id"]
    assert tasks[0]["title"] == tasks[1]["title"] and tasks[0]["description"] == tasks[1]["description"]
    assert [d.reason for d in dropped] == ["no_tests", "green_at_parent", "unknown_commit", "not_a_fix"]


def test_sendback_pair_with_a_test_that_is_green_on_the_sent_back_commit_is_dropped(tmp_path):
    """Sabotage: keeping pairs without the red check would keep this one."""
    R, r, base, bad, fixed, untested, green = _sendback_repo(tmp_path)
    tasks, dropped = R.harvest_sendbacks(r, [{"sent_back": untested, "signed_off": green}], commands=CMDS)
    assert tasks == [] and dropped[0].reason == "green_at_parent"


def test_harvest_reviews_cli_writes_tasks_and_lists_drops(tmp_path, capsys, monkeypatch):
    R, r, base, bad, fixed, untested, green = _sendback_repo(tmp_path)
    monkeypatch.setattr(H, "PY_COMMAND", PYTEST)
    pairs = tmp_path / "pairs.json"
    pairs.write_text(json.dumps([{"sent_back": bad, "signed_off": fixed},
                                 {"sent_back": fixed, "signed_off": untested}]))
    assert cli.main(["bench", "harvest", "--repo", str(r), "--reviews", str(pairs)]) == 0
    out = capsys.readouterr().out
    assert "expect=bounce" in out and "expect=sign_off" in out
    assert f"dropped {fixed[:10]}: no_tests" in out
    assert "1 pair(s) kept" in out
    assert len(json.loads((r / ".gbfleet" / "bench-review-tasks.json").read_text())) == 2


def test_sendback_main_merged_between_commits_stays_out_of_both_diffs(tmp_path):
    from gbfleet.bench import review as R

    r = tmp_path / "mm"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    _commit(r, {"README": "x"}, "base")
    git(r, "checkout", "-q", "-b", "work")
    bad = _commit(r, {"mod.py": "def ok():\n    return False\n"}, "add mod")
    git(r, "checkout", "-q", "main")
    main2 = _commit(r, {"only_main.py": "z = 1\n"}, "main moves")
    git(r, "checkout", "-q", "work")
    git(r, "merge", "-q", "--no-edit", "main")
    fixed = _commit(r, {"mod.py": "def ok():\n    return True\n",
                        "tests/test_mod.py": "import mod\n\n\ndef test_it():\n    assert mod.ok()\n"}, "fix")
    tasks, dropped = R.harvest_sendbacks(r, [{"sent_back": bad, "signed_off": fixed}], commands=CMDS)
    assert not dropped and len(tasks) == 2
    assert tasks[1]["base_sha"] == main2 and tasks[0]["base_sha"] != main2
    for t in tasks:
        assert "only_main.py" not in git(r, "diff", "--name-only", t["base_sha"], t["ref"])


def test_sendback_main_merged_between_commits_does_not_use_trunk_tests(tmp_path):
    """Trunk tests that arrived with a merge must not make a green-at-parent pair look red-then-green."""
    from gbfleet.bench import review as R

    r = tmp_path / "mm-tests"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    _commit(r, {"README": "x"}, "base")
    git(r, "checkout", "-q", "-b", "work")
    bad = _commit(r, {"mod.py": "def ok():\n    return True\n"}, "add mod")
    git(r, "checkout", "-q", "main")
    _commit(r, {"feat.py": "def feat():\n    return 1\n",
                "tests/test_feat.py": "import feat\n\n\ndef test_feat():\n    assert feat.feat() == 1\n"},
            "main adds feat")
    git(r, "checkout", "-q", "work")
    git(r, "merge", "-q", "--no-edit", "main")
    fixed = _commit(r, {"tests/test_mod.py": "import mod\n\n\ndef test_it():\n    assert mod.ok()\n"},
                    "add a test that was already green")
    tasks, dropped = R.harvest_sendbacks(r, [{"sent_back": bad, "signed_off": fixed}], commands=CMDS)
    assert tasks == [] and dropped[0].reason == "green_at_parent"


def test_sendback_on_trunk_is_dropped_as_base_not_found(tmp_path):
    R, r, base, bad, fixed, untested, green = _sendback_repo(tmp_path)
    git(r, "checkout", "-q", "main")
    git(r, "merge", "-q", "work")
    tasks, dropped = R.harvest_sendbacks(r, [{"sent_back": bad, "signed_off": fixed}], commands=CMDS)
    assert tasks == [] and dropped[0].reason == "base_not_found"


# --- pairs from the server, their words, and the repo suite (GRPH-3725) -----------------------

SPEC = "Make mod.ok true.\n\n## Acceptance\n- ok returns True\n- a test covers it\n"


def _pair(bad, fixed, **over):
    return {"sent_back": bad, "signed_off": fixed, "item": "GRPH-77", "title": "Fix GRPH-77 mod (PR #9)",
            "description": "Make mod.ok true (GRPH-77, see #9).\n\n## Acceptance\n- ok returns True\n"
                           "- a test covers it\n", "pr_number": 9, **over}


def test_both_tasks_of_a_pair_carry_the_same_ticket_words_and_no_way_to_look_it_up(tmp_path):
    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    tasks, _ = R.harvest_sendbacks(r, [_pair(bad, fixed)], commands=CMDS)
    assert [t["capabilities"] for t in tasks] == [["F1"], ["F2"]]
    a, b = tasks
    for key in ("title", "description", "acceptance"):
        assert a[key] == b[key]
    assert a["acceptance"] == ["ok returns True", "a test covers it"]
    assert "Make mod.ok true" in a["description"] and a["title"].startswith("Fix")
    blob = json.dumps([{k: v for k, v in t.items() if k not in ("pair", "pairs")} for t in tasks])
    for leak in ("GRPH-77", "#9", "fix mod with a test"):
        assert leak not in blob


WORDS = (
    "Keep UTF-8 and SHA-256, and ISO-8601 with RFC-3339.\n"
    "\n"
    "- first item\n"
    "- second item\n"
    "\n"
    "```\n"
    "x = 1\n"
    "```\n"
    "\n"
    "## Acceptance\n"
    "- ok returns True\n"
)


def test_a_description_keeps_utf8_lists_and_code_blocks_with_their_line_breaks(tmp_path):
    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    tasks, _ = R.harvest_sendbacks(r, [_pair(bad, fixed, description=WORDS)], commands=CMDS)
    a, b = tasks
    assert a["description"] == b["description"]
    for token in ("UTF-8", "SHA-256", "ISO-8601", "RFC-3339", "- first item", "- second item",
                  "```", "x = 1"):
        assert token in a["description"]
    assert "\n- first item\n- second item\n" in a["description"]
    assert "```\nx = 1\n```" in a["description"]


def test_a_commit_only_on_the_pull_requests_ref_is_fetched_and_the_clone_is_left_alone(tmp_path):
    R, origin, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    git(origin, "update-ref", "refs/pull/9/head", fixed)
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q", "-b", "main")
    git(clone, "remote", "add", "origin", str(origin))
    git(clone, "fetch", "-q", "origin", "main")
    git(clone, "checkout", "-q", "-B", "main", "origin/main")
    assert subprocess.run(["git", "-C", str(clone), "cat-file", "-e", bad]).returncode != 0
    heads, head, status = (git(clone, "for-each-ref", "refs/heads"), git(clone, "rev-parse", "HEAD"),
                           git(clone, "status", "--porcelain"))
    tasks, dropped = R.harvest_sendbacks(clone, [_pair(bad, fixed)], commands=CMDS)
    assert [t["ref"] for t in tasks] == [bad, fixed], dropped
    assert (git(clone, "for-each-ref", "refs/heads"), git(clone, "rev-parse", "HEAD"),
            git(clone, "status", "--porcelain")) == (heads, head, status)


def test_a_commit_that_cannot_be_read_is_dropped_as_unknown_commit(tmp_path):
    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    tasks, dropped = R.harvest_sendbacks(r, [_pair("0" * 40, fixed)], commands=CMDS)
    assert tasks == [] and [d.reason for d in dropped] == ["unknown_commit"]


def test_harvest_reviews_with_no_file_reads_the_servers_pairs_and_with_a_file_is_unchanged(
        tmp_path, monkeypatch):
    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    seen = {}

    class Fake:
        def __init__(self, *a, **k): pass

        def list_sendback_pairs(self, project, *, limit):
            seen["limit"] = limit
            return [_pair(bad, fixed)]

    monkeypatch.setattr(cli, "Graphban", Fake)
    monkeypatch.setattr(R.harvest_mod, "PY_COMMAND", PYTEST)
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    assert cli.main(["bench", "harvest", "--reviews", "--repo", str(r), "--server", "http://x",
                     "--project", "p", "--limit", "7"]) == 0
    assert seen["limit"] == 7
    from_server = json.loads((r / ".gbfleet" / "bench-review-tasks.json").read_text())
    assert [t["expect"] for t in from_server] == ["bounce", "sign_off"]
    path = tmp_path / "pairs.json"
    path.write_text(json.dumps([_pair(bad, fixed)]))
    assert cli.main(["bench", "harvest", "--reviews", str(path), "--repo", str(r)]) == 0
    assert json.loads((r / ".gbfleet" / "bench-review-tasks.json").read_text()) == from_server


def test_client_reads_pairs_from_the_server():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"pairs": [{"sent_back": "a", "signed_off": "b"}]})

    g = Graphban("http://x", "k", project_id="p")
    g._http = httpx.Client(transport=httpx.MockTransport(handler))
    assert g.list_sendback_pairs("p", limit=3) == [{"sent_back": "a", "signed_off": "b"}]
    assert "/api/bench/sendback-pairs" in seen["url"] and "limit=3" in seen["url"]


def test_adopting_one_review_task_adopts_both_and_again_posts_the_same_ids(tmp_path, monkeypatch, capsys):
    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    tasks, _ = R.harvest_sendbacks(r, [_pair(bad, fixed)], commands=CMDS)
    (r / ".gbfleet").mkdir()
    (r / ".gbfleet" / "bench-review-tasks.json").write_text(json.dumps(tasks))
    sent = []

    class Fake(AdoptFake):
        def adopt_suite(self, *, expected_version, tasks):
            sent.append(tasks)
            return {"version": expected_version + 1}

    monkeypatch.setattr(cli, "Graphban", Fake)
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    argv = ["bench", "adopt", tasks[0]["id"], "--repo", str(r), "--server", "http://x", "--project", "p"]
    assert cli.main(argv) == 0 and cli.main(argv) == 0
    assert "together" in capsys.readouterr().out
    for got in sent:
        assert [(t["expect"], t["capabilities"]) for t in got] == [("bounce", ["F1"]), ("sign_off", ["F2"])]
        assert all("pair" not in t and "pairs" not in t for t in got)
    assert [t["id"] for t in sent[0]] == [t["id"] for t in sent[1]]


def test_two_sendbacks_sharing_one_sign_off_save_unique_ids_and_adopt_either(
        tmp_path, monkeypatch, capsys):
    from gbfleet.bench import review as R

    r = tmp_path / "twice"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    _commit(r, {"README": "x"}, "base")
    git(r, "checkout", "-q", "-b", "work")
    bad1 = _commit(r, {"mod.py": "def ok():\n    return False\n"}, "add mod")
    bad2 = _commit(r, {"mod.py": "def ok():\n    return False  # still wrong\n"}, "still wrong")
    fixed = _commit(r, {"mod.py": "def ok():\n    return True\n",
                        "tests/test_mod.py": "import mod\n\n\ndef test_it():\n    assert mod.ok()\n"},
                    "fix")
    tasks, dropped = R.harvest_sendbacks(
        r, [_pair(bad1, fixed), _pair(bad2, fixed)], commands=CMDS)
    assert not dropped
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids)) == 3
    signed = next(t for t in tasks if t["expect"] == "sign_off")
    assert set(signed["pairs"]) == {f"{bad1[:10]}-{fixed[:10]}", f"{bad2[:10]}-{fixed[:10]}"}
    (r / ".gbfleet").mkdir()
    (r / ".gbfleet" / "bench-review-tasks.json").write_text(json.dumps(tasks))
    sent = []

    class Fake(AdoptFake):
        def adopt_suite(self, *, expected_version, tasks):
            sent.append(tasks)
            return {"version": expected_version + 1}

    monkeypatch.setattr(cli, "Graphban", Fake)
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    bounce_ids = [t["id"] for t in tasks if t["expect"] == "bounce"]
    for bid in bounce_ids:
        sent.clear()
        argv = ["bench", "adopt", bid, "--repo", str(r), "--server", "http://x", "--project", "p"]
        assert cli.main(argv) == 0
        assert "together" in capsys.readouterr().out
        got_ids = [t["id"] for t in sent[0]]
        assert bid in got_ids and signed["id"] in got_ids


def test_a_suite_review_task_whose_commits_cannot_be_fetched_is_harness_error(tmp_path):
    from gbfleet.bench import run as run_mod
    from gbfleet.bench.suite import Check, Task

    R, r, base, bad, fixed, *_ = _sendback_repo(tmp_path)
    task = Task(id="x", kind="review", base_sha=base, title="t", description="", acceptance=(),
                touchpoints=(), capabilities=("F1",), size_band="S", check=Check("true", ("t",)),
                reference="", expect="bounce", ref="1" * 40, quick=False)
    got = run_mod._run_review(task, "c", repo=r, scratch=None, start=None, limits=None,
                              clock=lambda: 0.0, sleep=lambda s: None, cut=None, stop=None,
                              reap=None, read_verdict=None, seat={})
    assert got.outcome == "harness_error" and "cannot fetch" in got.detail
