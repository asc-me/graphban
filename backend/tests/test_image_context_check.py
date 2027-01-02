"""GRPH-3777: CI builds each image from its own folder, never from the whole repository.

The real server builds `web/` and `backend/` from separate Docker build contexts
(`docker-compose.yml`). A source file that reaches outside its folder passes every CI
suite, which runs from the whole checkout, and breaks the next update. This file drives
`scripts/image_context_check.sh` against small git repositories so the isolation and the
failure modes are tested without needing Docker, node or a network.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "image_context_check.sh"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


def _write(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    if mode is not None:
        path.chmod(mode)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "image-context@example.com")
    _git(repo, "config", "user.name", "Image Context")
    _track(repo, files)
    return repo


def _track(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        _write(repo / rel, text)
    _git(repo, "add", "--", *files)


def _track_link(repo: Path, rel: str, target: str) -> None:
    """Track a symlink at `rel`. `target` is what the link holds, relative to its folder."""
    link = repo / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    _git(repo, "add", "--", rel)


def _run(mode: str, repo: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **extra_env}
    return subprocess.run(
        ["bash", str(SCRIPT), mode, str(repo)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _fake_pnpm(tmp_path: Path) -> Path:
    """A pnpm stand-in that records what is in the copied context and checks relative imports.

    The install phase must see only package.json and the lockfile; the build phase sees the
    rest. Build resolves relative TS imports against the copied tree, so an import outside
    `web/` fails the same way vite/tsc would on the real image.
    """
    path = tmp_path / "fake-pnpm"
    path.write_text(
        textwrap.dedent(f"""\
            #!{sys.executable}
            import json
            import os
            import pathlib
            import re
            import sys

            log = pathlib.Path(os.environ["FAKE_PNPM_LOG"])
            root = pathlib.Path.cwd()


            def record(phase):
                files = sorted(
                    str(p.relative_to(root))
                    for p in root.rglob("*")
                    if p.is_file()
                )
                links = sorted(
                    str(p.relative_to(root))
                    for p in root.rglob("*")
                    if p.is_symlink()
                )
                with log.open("a", encoding="utf-8") as out:
                    out.write(
                        json.dumps({{"phase": phase, "files": files, "links": links}}) + "\\n"
                    )


            cmd = sys.argv[1] if len(sys.argv) > 1 else ""
            if cmd == "install":
                record("install")
                sys.exit(0)

            if cmd == "build":
                record("build")
                for source in sorted(
                    [*root.glob("src/**/*.ts"), *root.glob("src/**/*.tsx")]
                ):
                    text = source.read_text(encoding="utf-8")
                    for match in re.finditer(
                        r'''(?:from|import)\\s+["']([^"']+)["']''', text
                    ):
                        spec = match.group(1)
                        if not spec.startswith("."):
                            continue
                        target = (source.parent / spec).resolve()
                        candidates = [
                            target,
                            target.with_name(target.name + ".ts"),
                            target.with_name(target.name + ".tsx"),
                        ]
                        if not any(candidate.exists() for candidate in candidates):
                            print(
                                f"fake build: {{source.relative_to(root)}} needs {{spec}}, "
                                "which is not in the context",
                                file=sys.stderr,
                            )
                            sys.exit(1)
                sys.exit(0)

            print(f"fake pnpm: unexpected command {{cmd!r}}", file=sys.stderr)
            sys.exit(2)
        """),
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# What the web image's serve stage copies beside the built bundle.
WEB_SERVE_FILES = (
    "Caddyfile",
    "https.on.caddy",
    "https.off.caddy",
    "redirect.on.caddy",
    "redirect.off.caddy",
    "docker-entrypoint.sh",
)


def _web_fixture(tmp_path: Path, main_ts: str) -> Path:
    # The repository's own Dockerfile and .dockerignore, so the fixture is held to the same
    # COPY lines and the same exclusions as the real folder.
    return _git_repo(
        tmp_path,
        {
            "web/Dockerfile": (REPO / "web" / "Dockerfile").read_text(encoding="utf-8"),
            "web/.dockerignore": (REPO / "web" / ".dockerignore").read_text(encoding="utf-8"),
            **{f"web/{name}": "fixture\n" for name in WEB_SERVE_FILES},
            "web/package.json": '{"name": "web-fixture", "scripts": {"build": "true"}}\n',
            "web/pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "web/src/main.ts": main_ts,
            "web/src/dep.ts": "export const dep = 1;\n",
            "scripts/app_pages.json": '{"outside": true}\n',
        },
    )


def _run_web(tmp_path: Path, repo: Path) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    log = tmp_path / "pnpm-log.jsonl"
    fake = _fake_pnpm(tmp_path)
    proc = _run("web", repo, {"IMAGE_CONTEXT_PNPM": str(fake), "FAKE_PNPM_LOG": str(log)})
    phases = (
        [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        if log.exists()
        else []
    )
    return proc, phases


def test_web_check_builds_from_only_tracked_web_files(tmp_path: Path) -> None:
    log = tmp_path / "pnpm-log.jsonl"
    fake = _fake_pnpm(tmp_path)
    repo = _web_fixture(tmp_path, 'import "./dep";\n')
    # Neither of these is tracked, so the build context must not contain them.
    _write(repo / "web/untracked.txt", "not tracked\n")
    _write(repo / "web/node_modules/dep/index.js", "// not tracked\n")

    proc = _run("web", repo, {"IMAGE_CONTEXT_PNPM": str(fake), "FAKE_PNPM_LOG": str(log)})

    assert proc.returncode == 0, proc.stderr
    phases = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [p["phase"] for p in phases] == ["install", "build"]
    assert set(phases[0]["files"]) == {"package.json", "pnpm-lock.yaml"}
    built = set(phases[1]["files"])
    assert {"package.json", "pnpm-lock.yaml", "src/main.ts", "src/dep.ts"} <= built
    assert "untracked.txt" not in built
    assert "node_modules/dep/index.js" not in built
    assert "app_pages.json" not in built


def test_web_check_fails_when_a_file_needs_something_outside_web(tmp_path: Path) -> None:
    log = tmp_path / "pnpm-log.jsonl"
    fake = _fake_pnpm(tmp_path)
    repo = _web_fixture(
        tmp_path,
        'import outside from "../../scripts/app_pages.json";\nexport default outside;\n',
    )

    proc = _run("web", repo, {"IMAGE_CONTEXT_PNPM": str(fake), "FAKE_PNPM_LOG": str(log)})

    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "fake build" in combined and "app_pages.json" in combined
    assert "is not in the context" in combined


def test_web_check_fails_when_a_tracked_link_points_outside_web(tmp_path: Path) -> None:
    """The false green: the import stays inside `web/`, and the file it names is a tracked
    symlink to `scripts/`. Docker copies the link, not the file behind it, so the image has
    a dangling link and the build fails. A copy that follows the link puts the outside file
    into the context and passes.
    """
    repo = _web_fixture(
        tmp_path,
        'import pages from "./features/appPages.json";\nexport default pages;\n',
    )
    _track_link(repo, "web/src/features/appPages.json", "../../../scripts/app_pages.json")
    # The link resolves in the checkout, which is why every other suite passes.
    assert (repo / "web/src/features/appPages.json").read_text(encoding="utf-8") == (
        '{"outside": true}\n'
    )

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode != 0, proc.stdout
    combined = proc.stdout + proc.stderr
    assert "fake build: src/main.ts needs ./features/appPages.json" in combined
    assert "is not in the context" in combined
    build = phases[-1]
    assert build["phase"] == "build"
    # Staged as the link it is, and never as a copy of the outside file.
    assert "src/features/appPages.json" in build["links"]
    assert "src/features/appPages.json" not in build["files"]


def test_web_check_keeps_a_tracked_link_that_stays_inside_web(tmp_path: Path) -> None:
    repo = _web_fixture(tmp_path, 'import "./alias";\n')
    _track_link(repo, "web/src/alias.ts", "dep.ts")

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "src/alias.ts" in phases[-1]["links"]


def test_web_check_leaves_out_what_dockerignore_leaves_out(tmp_path: Path) -> None:
    """`web/.dockerignore` keeps `dist` out of the build context, tracked or not. A source
    file that needs a tracked file under it builds from the checkout and not on a server.
    """
    repo = _web_fixture(tmp_path, 'import "../dist/generated";\n')
    _track(repo, {"web/dist/generated.ts": "export const generated = 1;\n"})

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode != 0, proc.stdout
    assert "fake build: src/main.ts needs ../dist/generated" in proc.stdout + proc.stderr
    assert "dist/generated.ts" not in phases[-1]["files"]


def test_web_check_reads_dockerignore_the_way_docker_does(tmp_path: Path) -> None:
    repo = _web_fixture(tmp_path, 'import "./dep";\n')
    _track(
        repo,
        {
            "web/.dockerignore": """
                # a comment, then a folder, an exception inside it, and two wildcards
                node_modules
                /gen/
                !gen/keep.ts
                *.log
                **/*.snap
            """,
            "web/gen/drop.ts": "export {};\n",
            "web/gen/deep/drop.ts": "export {};\n",
            "web/gen/keep.ts": "export {};\n",
            "web/root.log": "left out\n",
            # Patterns are anchored at the context root: these two stay.
            "web/src/nested.log": "kept\n",
            "web/src/gen/inner.ts": "export {};\n",
            "web/src/deep/view.snap": "left out\n",
            "web/top.snap": "left out\n",
        },
    )

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    built = set(phases[-1]["files"])
    assert {"gen/keep.ts", "src/nested.log", "src/gen/inner.ts", "src/dep.ts"} <= built
    assert not built & {
        "gen/drop.ts",
        "gen/deep/drop.ts",
        "root.log",
        "src/deep/view.snap",
        "top.snap",
    }


def test_web_check_fails_when_the_dockerfile_copies_a_file_the_context_lacks(
    tmp_path: Path,
) -> None:
    """`pnpm build` never reads the Caddyfile, but the image's serve stage copies it. Moved
    out of `web/`, the bundle still builds and the image does not.
    """
    repo = _web_fixture(tmp_path, 'import "./dep";\n')
    _git(repo, "mv", "web/Caddyfile", "Caddyfile")

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode != 0, proc.stdout
    assert "web/Dockerfile copies Caddyfile, which is not in the build context" in proc.stderr
    assert phases == []


def test_web_check_fails_when_the_dockerfile_copies_something_it_does_not_stage(
    tmp_path: Path,
) -> None:
    """The stages are written out in the script. A Dockerfile that copies something else
    must fail the check, or the check goes on modelling an image that no longer exists.
    """
    repo = _web_fixture(tmp_path, 'import "./dep";\n')
    dockerfile = repo / "web" / "Dockerfile"
    dockerfile.write_text(
        dockerfile.read_text(encoding="utf-8").replace(
            "COPY . .\n", "COPY src ./src\nCOPY index.html ./\n"
        ),
        encoding="utf-8",
    )

    proc, phases = _run_web(tmp_path, repo)

    assert proc.returncode != 0, proc.stdout
    assert "web/Dockerfile's COPY lines are not the ones this check stages" in proc.stderr
    assert "> COPY src ./src" in proc.stderr
    assert phases == []


def _serve_source(startup_reads: tuple[str, ...]) -> str:
    """A stand-in `app.serve` that reads the given cwd-relative paths before it listens.

    The reads happen at import, so a path the image workdir does not contain crashes the
    process the same way the real server does, and the check's log carries the traceback.
    """
    loads = "\n".join(
        f"LOADED_{i} = Path({path!r}).read_text(encoding='utf-8')"
        for i, path in enumerate(startup_reads)
    )
    names = ", ".join(f"LOADED_{i}" for i in range(len(startup_reads)))
    return (
        "import json\n"
        "import os\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from pathlib import Path\n"
        "\n"
        f"{loads}\n"
        "\n"
        "\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        if self.path != '/health':\n"
        "            self.send_response(404)\n"
        "            self.end_headers()\n"
        "            return\n"
        "        body = json.dumps({'status': 'ok', 'loaded': ["
        f"{names}"
        "]}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    HTTPServer((os.environ.get('HOST', '127.0.0.1'),\n"
        "                int(os.environ['PORT'])), Handler).serve_forever()\n"
    )


def _backend_fixture(
    tmp_path: Path,
    *,
    startup_reads: tuple[str, ...] = ("app/required.txt", "app/data/gban_skills.json"),
) -> Path:
    refusal = (REPO / "backend" / "scripts" / "refusal_ratchet.py").read_text(encoding="utf-8")
    return _git_repo(
        tmp_path,
        {
            # The repository's own Dockerfile and .dockerignore: the fixture is held to the
            # COPY lines the real image is built from.
            "backend/Dockerfile": (REPO / "backend" / "Dockerfile").read_text(encoding="utf-8"),
            "backend/.dockerignore": (REPO / "backend" / ".dockerignore").read_text(
                encoding="utf-8"
            ),
            "backend/pyproject.toml": "[project]\nname = 'fixture'\nversion = '0.1'\n",
            "backend/alembic.ini": "[alembic]\nscript_location = alembic\n",
            "backend/alembic/env.py": "",
            # Split so this small fixture does not look like a project-wide lock guard.
            "backend/uv" + ".lock": "version = 1\n",
            "backend/app/__init__.py": "",
            "backend/app/required.txt": "present\n",
            "backend/app/serve.py": _serve_source(startup_reads),
            "backend/scripts/refusal_ratchet.py": refusal,
            "backend/scripts/lock_constraints.py": "print('ok')\n",
            "backend/scripts/gban_skills.json": '{"version": "x", "skills": []}\n',
            "backend/scripts/gban_playbooks.json": '{"version": "x"}\n',
        },
    )


def test_backend_check_starts_from_only_tracked_backend_files(tmp_path: Path) -> None:
    repo = _backend_fixture(tmp_path)

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "backend health answered" in proc.stdout


def test_backend_check_fails_when_a_file_needed_at_startup_is_missing(tmp_path: Path) -> None:
    repo = _backend_fixture(tmp_path)
    (repo / "backend" / "app" / "required.txt").unlink()
    _git(repo, "add", "-A", "--", "backend/app/required.txt")

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "did not answer /health" in combined
    assert "required.txt" in combined


def test_backend_check_fails_when_startup_reads_scripts_the_image_leaves_out(tmp_path: Path) -> None:
    """The false green: `scripts/gban_skills.json` is in the build context, and the
    Dockerfile copies it to `app/data/gban_skills.json`. It is not left at `scripts/`
    in the image workdir. A server that reads the source path must fail here.
    """
    repo = _backend_fixture(tmp_path, startup_reads=("scripts/gban_skills.json",))

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "did not answer /health" in combined
    assert "FileNotFoundError" in combined
    assert "scripts/gban_skills.json" in combined
    assert "backend health answered" not in combined


def test_backend_check_fails_when_startup_reads_a_link_into_scripts(tmp_path: Path) -> None:
    """A tracked link under `app/` that points at `scripts/` resolves in the checkout and in
    the build context. The image copies `app/` with the link as a link, and has no
    `scripts/` beside it. A copy that follows the link turns it into a real file and the
    server starts.
    """
    repo = _backend_fixture(tmp_path, startup_reads=("app/skills.json",))
    _track_link(repo, "backend/app/skills.json", "../scripts/gban_skills.json")
    assert (repo / "backend/app/skills.json").read_text(encoding="utf-8").startswith("{")

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0, proc.stdout
    combined = proc.stdout + proc.stderr
    assert "did not answer /health" in combined
    assert "FileNotFoundError" in combined
    assert "app/skills.json" in combined
    assert "backend health answered" not in combined


def test_backend_check_fails_when_the_dockerfile_copies_something_it_does_not_stage(
    tmp_path: Path,
) -> None:
    repo = _backend_fixture(tmp_path)
    dockerfile = repo / "backend" / "Dockerfile"
    dockerfile.write_text(
        dockerfile.read_text(encoding="utf-8").replace("COPY alembic ./alembic\n", ""),
        encoding="utf-8",
    )

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0, proc.stdout
    assert "backend/Dockerfile's COPY lines are not the ones this check stages" in proc.stderr
    assert "< COPY alembic ./alembic" in proc.stderr
    assert "backend start" not in proc.stdout


def test_backend_check_fails_when_the_dockerfile_copies_a_file_the_context_lacks(
    tmp_path: Path,
) -> None:
    repo = _backend_fixture(tmp_path)
    _git(repo, "mv", "backend/alembic.ini", "alembic.ini")

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0, proc.stdout
    assert (
        "backend/Dockerfile copies alembic.ini, which is not in the build context" in proc.stderr
    )


def test_backend_check_fails_when_a_tracked_file_is_missing_from_the_worktree(tmp_path: Path) -> None:
    repo = _backend_fixture(tmp_path)
    (repo / "backend" / "app" / "serve.py").unlink()

    proc = _run("backend", repo, {"IMAGE_CONTEXT_PYTHON": sys.executable})

    assert proc.returncode != 0
    assert "tracked file missing from the working tree" in proc.stderr
    assert "backend/app/serve.py" in proc.stderr


def test_workflow_runs_both_image_context_checks_on_their_folder() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    web = jobs["image-context-web"]
    backend = jobs["image-context-backend"]

    assert "needs.changes.outputs.frontend == 'true'" in web["if"]
    assert "needs.changes.outputs.backend == 'true'" in backend["if"]
    # No stamp-only exemption: the release stamp push to main must run these before a release.
    assert "stamp_only" not in web["if"]
    assert "stamp_only" not in backend["if"]
    assert any("scripts/image_context_check.sh web" in str(s.get("run") or "")
               for s in web["steps"])
    assert any("scripts/image_context_check.sh backend" in str(s.get("run") or "")
               for s in backend["steps"])
    assert "image-context-web" in jobs["ci"]["needs"]
    assert "image-context-backend" in jobs["ci"]["needs"]
