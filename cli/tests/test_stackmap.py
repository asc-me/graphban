"""`gban stack map` — the app-topology producer (GRPH-P55 §3, GRPH-1100)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from gban import config, stackmap
from gban.cli import main
from gban.client import EXIT_REFUSED
from gban.stackmap import (
    MapError, canonical, image_ref_name, literal_hosts, load_table, match_env,
    match_image, match_sdk, parse_yaml_subset, producer_version,
)

ROOT = Path(__file__).resolve().parents[2]
REFERENCE = ROOT / "docs" / "api-reference.md"
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Graphban Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Graphban Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(_GIT_ENV)
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=env,
    )


def _commit(repo: Path) -> str:
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _table_cases() -> list[tuple[str, str, str]]:
    table = load_table(None)
    cases: list[tuple[str, str, str]] = []
    for row in table["image"]:
        for name in row["names"]:
            cases.append(("image", str(name), str(row["id"])))
    for row in table["sdk"]:
        for name in row.get("packages") or []:
            cases.append(("sdk", str(name), str(row["id"])))
        prefix = str(row.get("prefix") or "")
        if prefix:
            cases.append(("sdk", prefix + "client-probe", str(row["id"])))
    for row in table["env"]:
        for name in row["names"]:
            cases.append(("env", str(name), str(row["id"])))
    return cases


def _ids(kind: str, name: str, row_id: str) -> str:
    return f"{kind}-{name}-{row_id}".replace("/", "_")


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """A home with no server, project, or key, so a laptop's gban config cannot post."""
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, "GBFLEET_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _write_app(repo: Path) -> None:
    (repo / "compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    build: ./api\n"
        "    depends_on:\n"
        "      db:\n"
        "        condition: service_healthy\n"
        "      cache:\n"
        "        condition: service_started\n"
        "      payments:\n"
        "        condition: service_started\n"
        "    environment:\n"
        "      DATABASE_URL: postgresql+psycopg://user:super-secret-value-should-not-leak@db:5432/app\n"
        "  web:\n"
        "    build:\n"
        "      context: ./web\n"
        "    depends_on:\n"
        "      - api\n"
        "    environment:\n"
        "      - REDIS_URL=redis://cache:6379/0\n"
        "      - PLAIN_NAME\n"
        "  db:\n"
        "    image: postgres:16\n"
        "  cache:\n"
        "    image: redis:7\n"
        "  edge:\n"
        "    image: caddy:2\n"
        "  legacy:\n"
        "    image: nginx:alpine\n"
        "    external: true\n"
        "  worker:\n"
        "    extends:\n"
        "      file: other/compose.yml\n"
        "      service: worker\n",
        encoding="utf-8",
    )
    api = repo / "api"
    api.mkdir()
    (api / "requirements.txt").write_text("psycopg[binary]==3.1\nstripe==8.0\n", encoding="utf-8")
    (api / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    (api / "app.py").write_text(
        "URL = 'https://only-in-source.example/v1'\n", encoding="utf-8")
    web = repo / "web"
    web.mkdir()
    (web / "package.json").write_text(
        json.dumps({"dependencies": {"pg": "8.0.0", "@aws-sdk/client-s3": "3.0.0"}}),
        encoding="utf-8",
    )
    (repo / ".env.example").write_text(
        "STRIPE_API_URL=https://api.stripe.com/v1\n"
        "STRIPE_API_KEY=sk_live_SHOULDNOTLEAK\n"
        "OPENAI_API_KEY=sk-SHOULDNOTLEAK\n"
        "DATABASE_URL=postgres://localhost/app\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text(
        "LEAK_URL=https://only-in-dotenv-leak.example\n", encoding="utf-8")


def _node(record: dict, group: str, id_: str) -> dict:
    found = [node for node in record[group] if node["id"] == id_]
    assert found, f"no {group} node {id_}"
    return found[0]


def _edge(record: dict, src: str, dst: str, protocol: str) -> dict:
    found = [edge for edge in record["edges"]
             if edge["from"] == src and edge["to"] == dst and edge["protocol"] == protocol]
    assert found, f"no edge {src} -> {dst} ({protocol})"
    return found[0]


def test_the_fixture_record_names_services_hosts_and_no_secrets(tmp_path):
    """Acceptance §8 items 2 and 7, plus the planner note on bare hosts."""
    repo = tmp_path / "app"
    repo.mkdir()
    _write_app(repo)
    sha = _commit(repo)
    record, warnings, _coverage = stackmap.build_record(repo)
    text = canonical(record)
    again, _, _coverage_again = stackmap.build_record(repo)

    assert warnings == []
    assert canonical(again) == text
    assert record["producer_id"] == "gban"
    assert record["producer_version"] == producer_version()
    assert record["mapped_sha"] == sha
    assert "project_id" not in record

    api = _node(record, "components", "api")
    web = _node(record, "components", "web")
    assert api["dir"] == "api" and api["provenance"]["rule"] == "compose.build"
    assert web["dir"] == "web"
    db = _node(record, "infrastructure", "db")
    assert db["kind"] == "postgres"
    assert db["provenance"] == {"file": "compose.yml", "rule": "compose.image", "line": 22}
    cache = _node(record, "infrastructure", "cache")
    assert cache["kind"] == "redis"
    edge = _node(record, "infrastructure", "edge")
    assert edge["kind"] == "unclassified image"
    assert edge["label"] == "edge"
    assert "caddy" not in text

    labels = {node["label"] for node in record["unresolved"]}
    assert {"payments", "legacy", "worker"} <= labels
    # The `stripe` package and STRIPE_API_URL's api.stripe.com are one service (GRPH-1102).
    assert _node(record, "external", "stripe")["label"] == "Stripe"
    assert not [n for n in record["external"] if "stripe.com" in (n["id"] + n["label"])]
    assert [n["id"] for n in record["external"] if n["label"] == "Stripe"] == ["stripe"]
    assert _node(record, "external", "aws")["provenance"]["file"] == "web/package.json"

    depends = _edge(record, "api", "db", "postgres")
    assert depends["label"] == "depends_on"
    assert depends["provenance"]["rule"] == "compose.depends_on"
    assert depends["provenance"]["file"] == "compose.yml"
    stripe = _edge(record, "api", "stripe", "https")
    assert stripe["provenance"]["file"] == "api/requirements.txt"
    assert stripe["provenance"]["rule"] == "sdk.stripe"
    web_aws = _edge(record, "web", "aws", "https")
    assert web_aws["provenance"]["file"] == "web/package.json"
    assert web_aws["provenance"]["rule"] == "sdk.aws-sdk"
    # pg is the same postgres node compose already opened, not a second one.
    assert [node["id"] for node in record["infrastructure"] if node.get("kind") == "postgres"] == ["db"]
    assert _edge(record, "web", "db", "postgres")["provenance"]["file"] == "web/package.json"
    assert _edge(record, "web", "cache", "redis")["env"] == "REDIS_URL"
    # The env template's edge lands on the same node, so api has one https edge to Stripe.
    assert len([e for e in record["edges"] if e["from"] == "api" and e["to"] == "stripe"]) == 1

    assert "://" not in text
    for secret in (
        "https://api.stripe.com",
        "super-secret-value-should-not-leak",
        "sk_live_SHOULDNOTLEAK",
        "sk-SHOULDNOTLEAK",
        "only-in-dotenv-leak.example",
        "only-in-source.example",
        "postgresql+psycopg",
    ):
        assert secret not in text


def test_two_services_building_one_directory_keep_both_edges(tmp_path):
    repo = tmp_path / "shared"
    repo.mkdir()
    (repo / "compose.yml").write_text(
        "services:\n"
        "  a:\n"
        "    build: ./app\n"
        "    depends_on:\n"
        "      - db\n"
        "  b:\n"
        "    build: ./app\n"
        "    depends_on:\n"
        "      - cache\n"
        "  db:\n"
        "    image: postgres:16\n"
        "  cache:\n"
        "    image: redis:7\n",
        encoding="utf-8",
    )
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    assert [node["id"] for node in record["components"]] == ["a"]
    assert _edge(record, "a", "db", "postgres")
    assert _edge(record, "a", "cache", "redis")


def test_a_project_overlay_row_is_used(tmp_path):
    repo = tmp_path / "overlay"
    repo.mkdir()
    overlay = repo / ".graphban"
    overlay.mkdir()
    (overlay / "stack-sdks.toml").write_text(
        '[[sdk]]\n'
        'id = "posthog"\n'
        'packages = ["posthog"]\n'
        'node = "posthog"\n'
        'group = "external"\n'
        'label = "PostHog"\n'
        'protocol = "https"\n',
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("posthog==1\n", encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    assert _node(record, "external", "posthog")["label"] == "PostHog"
    assert match_sdk("posthog", load_table(None)["sdk"]) is None


_CASES = _table_cases()


@pytest.mark.parametrize("kind,name,row_id", _CASES, ids=[_ids(*case) for case in _CASES])
def test_every_shipped_table_row_matches(kind, name, row_id):
    table = load_table(None)
    if kind == "image":
        assert match_image(f"{name}:9", table["image"])["id"] == row_id
    elif kind == "sdk":
        assert match_sdk(name, table["sdk"])["id"] == row_id
    else:
        assert match_env(name, table["env"])["id"] == row_id


def test_image_match_is_the_name_not_a_substring():
    table = load_table(None)
    assert match_image("library/postgres:16", table["image"])["id"] == "postgres"
    assert match_image("pgvector/pgvector:pg16", table["image"])["id"] == "postgres"
    assert image_ref_name("pgvector/pgvector:pg16") == "pgvector/pgvector"
    assert match_image("notpostgres:16", table["image"]) is None
    assert match_image("my-postgres-extra:1", table["image"]) is None


def test_literal_hosts_keep_the_host_and_drop_the_url():
    assert literal_hosts(
        "postgresql+psycopg://user:super-secret-value-should-not-leak@db:5432/app"
    ) == [("postgres", "db")]
    assert literal_hosts("${OPENAI_BASE_URL:-https://api.openai.com/v1}") == [
        ("https", "api.openai.com")]
    assert literal_hosts(
        "postgresql+psycopg://${POSTGRES_USER:-agentledger}:"
        "${POSTGRES_PASSWORD:-agentledger}@db:5432/${POSTGRES_DB:-agentledger}"
    ) == [("postgres", "db")]
    assert literal_hosts("not a url") == []


def test_yaml_subset_accepts_crlf_and_does_not_expand_anchors():
    marked = parse_yaml_subset("services:\r\n  db:\r\n    image: postgres:16\r\n")
    assert marked.value["services"].value["db"].value["image"].value == "postgres:16"
    aliased = parse_yaml_subset("a: &name value\nb: *name\nmerged:\n  <<: *name\n  image: redis:7\n")
    assert aliased.value["b"].value == "*name"
    assert aliased.value["merged"].value["image"].value == "redis:7"
    assert "<<" not in aliased.value["merged"].value


def test_an_empty_or_missing_table_is_not_a_silent_empty_map(tmp_path, monkeypatch):
    missing = tmp_path / "absent.toml"
    monkeypatch.setattr(stackmap, "_shipped_path", lambda: missing)
    with pytest.raises(MapError, match="missing"):
        load_table(None)
    empty = tmp_path / "stack_sdks.toml"
    empty.write_text("# no rows\n", encoding="utf-8")
    monkeypatch.setattr(stackmap, "_shipped_path", lambda: empty)
    with pytest.raises(MapError, match="no rows"):
        load_table(None)


def test_no_commit_refuses_and_posts_nothing(isolated, monkeypatch, capsys):
    repo = isolated / "bare"
    repo.mkdir()
    (repo / "compose.yml").write_text("services:\n  db:\n    image: postgres:16\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    monkeypatch.setattr("gban.client.Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted")))
    assert main(["stack", "map", "--dry-run", "--repo", str(repo)]) == EXIT_REFUSED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no commit" in captured.err


def test_nothing_to_map_is_a_refusal(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    (repo / "README.md").write_text("nothing here\n", encoding="utf-8")
    _commit(repo)
    with pytest.raises(MapError, match="nothing to map"):
        stackmap.build_record(repo)


def test_dry_run_prints_the_record_and_does_not_construct_a_client(isolated, monkeypatch, capsys):
    repo = isolated / "app"
    repo.mkdir()
    _write_app(repo)
    _commit(repo)

    def boom(*_args, **_kwargs):
        raise AssertionError("dry-run constructed a client")

    monkeypatch.setattr("gban.client.Client", boom)
    assert main(["stack", "map", "--dry-run", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    record = json.loads(out)
    assert record["producer_id"] == "gban"
    assert "://" not in out
    assert out.endswith("\n")


def test_a_post_uses_the_documented_api_key_route(isolated, monkeypatch, capsys):
    repo = isolated / "app"
    repo.mkdir()
    _write_app(repo)
    _commit(repo)
    constructed: list[tuple] = []
    calls: list[tuple] = []

    class FakeClient:
        def __init__(self, url, token="", api_key=""):
            constructed.append((url, token, api_key))

        def call(self, method, path, body=None):
            calls.append((method, path, body))
            return {"posted_by": "server", "mapped_at": "not-part-of-the-request"}

    monkeypatch.setattr("gban.client.Client", FakeClient)
    monkeypatch.setenv("GBFLEET_API_KEY", "gb_sk_from_the_seat")
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_should_not_win")
    code = main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "map", "--repo", str(repo)])
    assert code == 0
    assert constructed == [("http://gb.invalid", "", "gb_sk_from_the_seat")]
    assert len(calls) == 1
    method, path, body = calls[0]
    assert method == "POST"
    assert path == "/api/platform/stack/app"
    assert f"`{path}`" in REFERENCE.read_text(encoding="utf-8")
    assert body["project_id"] == "demo"
    assert "://" not in canonical(body)
    out = capsys.readouterr().out
    assert "mapped_at" not in out
    assert "posted_by" not in out
    assert json.loads(out)["project_id"] == "demo"


def test_graphban_api_key_is_used_when_the_seat_key_is_absent(isolated, monkeypatch):
    repo = isolated / "app"
    repo.mkdir()
    _write_app(repo)
    _commit(repo)
    seen: list[str] = []

    class FakeClient:
        def __init__(self, url, token="", api_key=""):
            seen.append(api_key)

        def call(self, method, path, body=None):
            return {}

    monkeypatch.setattr("gban.client.Client", FakeClient)
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_graphban")
    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == 0
    assert seen == ["gb_sk_graphban"]


def test_posting_without_a_project_or_a_key_refuses(isolated, monkeypatch, capsys):
    repo = isolated / "app"
    repo.mkdir()
    _write_app(repo)
    _commit(repo)
    monkeypatch.setattr(
        "gban.client.Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted")))
    monkeypatch.setattr("gban.doctor.resolve_supervisor_key", lambda *a, **k: "")
    assert main(["--server", "http://gb.invalid", "stack", "map", "--repo", str(repo)]) == EXIT_REFUSED
    err = capsys.readouterr().err
    assert "needs a project" in err

    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == EXIT_REFUSED
    assert "API key" in capsys.readouterr().err


def test_stack_without_map_refuses(isolated, capsys):
    assert main(["stack"]) == EXIT_REFUSED
    assert "stack map" in capsys.readouterr().err


def test_stack_export_prints_the_server_body(isolated, monkeypatch, capsys):
    seen: list[tuple[str, str, str]] = []

    def fake_fetch(url, api_key, project_id, fmt):
        seen.append((url, project_id, fmt))
        if fmt == "json":
            return '{"commit": "abc", "boxes": [], "connections": []}\n'
        return "# Stack map\n\n```mermaid\nflowchart LR\n```\n"

    monkeypatch.setattr(stackmap, "fetch_export", fake_fetch)
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_graphban")
    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "export"]) == 0
    out = capsys.readouterr().out
    assert "```mermaid" in out
    assert seen == [("http://gb.invalid", "demo", "markdown")]

    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "export", "--format", "json"]) == 0
    assert '"commit": "abc"' in capsys.readouterr().out
    assert seen[-1] == ("http://gb.invalid", "demo", "json")


def test_stack_export_without_a_key_refuses(isolated, monkeypatch, capsys):
    monkeypatch.setattr(
        stackmap, "fetch_export",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched")))
    monkeypatch.setattr("gban.doctor.resolve_supervisor_key", lambda *a, **k: "")
    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "export"]) == EXIT_REFUSED
    assert "API key" in capsys.readouterr().err


def test_stack_snapshot_prints_the_saved_document(isolated, monkeypatch, capsys):
    seen: list[tuple[str, str, str]] = []

    def fake_post(url, api_key, project_id):
        seen.append((url, api_key, project_id))
        return {"slug": "stack", "spec_version": "1.0"}

    monkeypatch.setattr(stackmap, "post_snapshot", fake_post)
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gb_sk_graphban")
    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "snapshot"]) == 0
    out = capsys.readouterr().out
    assert '"spec_version": "1.0"' in out
    assert seen == [("http://gb.invalid", "gb_sk_graphban", "demo")]


def test_stack_snapshot_without_a_key_refuses(isolated, monkeypatch, capsys):
    monkeypatch.setattr(
        stackmap, "post_snapshot",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted")))
    monkeypatch.setattr("gban.doctor.resolve_supervisor_key", lambda *a, **k: "")
    assert main(["--server", "http://gb.invalid", "--project", "demo",
                 "stack", "snapshot"]) == EXIT_REFUSED
    assert "API key" in capsys.readouterr().err


def test_this_repo_compose_maps_without_leaking_defaults():
    """The checkout this command will actually be run against."""
    record, _warnings, _coverage = stackmap.build_record(ROOT)
    text = canonical(record)
    assert _node(record, "infrastructure", "db")["kind"] == "postgres"
    assert _node(record, "components", "api")["dir"] == "backend"
    assert _node(record, "components", "web")["dir"] == "web"
    db_edge = _edge(record, "api", "db", "postgres")
    assert db_edge["provenance"]["rule"] == "compose.depends_on"
    assert db_edge["env"] == "DATABASE_URL"
    assert _edge(record, "web", "api", "depends_on")
    assert "://" not in text
    assert "https://api.openai.com" not in text
    assert "http://host.docker.internal" not in text
    # api.openai.com is the openai row's domain; host.docker.internal is this machine.
    assert _node(record, "external", "openai")["label"] == "OpenAI"
    assert not [n for n in record["external"] + record["unresolved"]
                if n["id"] in {"api.openai.com", "host.docker.internal"}]
    assert _node(record, "infrastructure", stackmap.LOCAL_NODE)["kind"] == "local"
    assert _edge(record, "api", stackmap.LOCAL_NODE, "https")["env"] == "OLLAMA_BASE_URL"
    # Only tracked files: ignored build output (dist-release/, …) never draws a deployable.
    # package.json is a component even with no known SDK, so the capture tool is here too,
    # and so are the published Python packages no compose file builds (GRPH-2178).
    assert sorted(n["dir"] for n in record["components"]) == [
        "backend", "cli", "fleet", "scripts/design-capture", "web",
    ]
    for secret in (
        "dev-secret-change-me",
        "POSTGRES_PASSWORD",
        "JWT_SECRET",
        "super-secret",
        "sk_live_",
        "sk-",
    ):
        assert secret not in text
    assert canonical(record) == canonical(stackmap.build_record(ROOT)[0])


def _local_repo(tmp_path, env_example: str):
    repo = tmp_path / "local"
    repo.mkdir()
    (repo / "compose.yml").write_text(
        "services:\n  app:\n    build: ./app\n", encoding="utf-8")
    (repo / "app").mkdir()
    (repo / "app" / "requirements.txt").write_text("httpx==0.27\n", encoding="utf-8")
    (repo / ".env.example").write_text(env_example, encoding="utf-8")
    _commit(repo)
    return repo


def test_every_local_host_is_this_machine_not_a_service(tmp_path):
    """GRPH-1102: host.docker.internal was external while localhost was unresolved."""
    repo = _local_repo(tmp_path,
        "OLLAMA_BASE_URL=http://host.docker.internal:11434\n"
        "API_URL=http://localhost:8000\n"
        "LOOP_URL=http://127.0.0.1:9000\n"
        "BIND_URL=http://0.0.0.0:7000\n")
    record, _, _coverage = stackmap.build_record(repo)
    assert record["external"] == []
    assert record["unresolved"] == []
    assert [n["id"] for n in record["infrastructure"]] == [stackmap.LOCAL_NODE]
    local = [e for e in record["edges"] if e["to"] == stackmap.LOCAL_NODE]
    assert {e["from"] for e in local} == {"app"}


def test_a_local_host_still_names_the_row_its_variable_belongs_to(tmp_path):
    repo = _local_repo(tmp_path, "DATABASE_URL=postgres://localhost/app\n")
    record, _, _coverage = stackmap.build_record(repo)
    assert [(n["id"], n["kind"]) for n in record["infrastructure"]] == [("postgres", "postgres")]


_DOMAIN_ROWS = [row for row in load_table(None)["sdk"] if row.get("domains")]


@pytest.mark.parametrize("row", _DOMAIN_ROWS, ids=[r["id"] for r in _DOMAIN_ROWS])
def test_every_domain_row_claims_its_hosts(row):
    from gban.stackmap import match_domain
    rows = load_table(None)["sdk"]
    for domain in row["domains"]:
        assert match_domain(f"api.{domain}", rows)["node"] == row["node"]
        assert match_domain(domain, rows)["node"] == row["node"]
    assert match_domain(f"not{row['domains'][0]}", rows) is None


def test_every_external_sdk_row_declares_its_domains():
    missing = [r["id"] for r in load_table(None)["sdk"]
               if r.get("group") == "external" and not r.get("domains")]
    assert missing == []


def test_ignored_and_untracked_files_are_not_mapped(tmp_path):
    repo = tmp_path / "tracked"
    repo.mkdir()
    (repo / ".gitignore").write_text("dist-release/\n", encoding="utf-8")
    (repo / "app").mkdir()
    (repo / "app" / "Dockerfile").write_text("FROM node:22\n", encoding="utf-8")
    _commit(repo)
    for stray in ("dist-release/pkg-1/backend", "scratch"):
        (repo / stray).mkdir(parents=True)
        (repo / stray / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    record, _, _coverage = stackmap.build_record(repo)
    assert [n["dir"] for n in record["components"]] == ["app"]


def test_map_reads_the_stamped_commit_not_the_working_tree(tmp_path):
    """GRPH-2176: an uncommitted edit is not the topology of the commit stamped."""
    repo = tmp_path / "dirty"
    repo.mkdir()
    (repo / "compose.yml").write_text(
        "services:\n  api:\n    image: node:22\n", encoding="utf-8")
    sha = _commit(repo)
    committed, _, _ = stackmap.build_record(repo)
    (repo / "compose.yml").write_text(
        "services:\n  api:\n    image: node:22\n  cache:\n    image: redis:7\n",
        encoding="utf-8")
    _git(repo, "add", "compose.yml")  # staged is not committed either
    record, _, _ = stackmap.build_record(repo)
    assert record["mapped_sha"] == sha
    assert canonical(record) == canonical(committed)
    assert "redis" not in canonical(record)
    (repo / "compose.yml").unlink()  # deleted on disk, still in the commit
    assert canonical(stackmap.build_record(repo)[0]) == canonical(committed)


def test_untracked_files_are_never_read(tmp_path, monkeypatch):
    repo = tmp_path / "untracked"
    repo.mkdir()
    (repo / "app").mkdir()
    (repo / "app" / "Dockerfile").write_text("FROM node:22\n", encoding="utf-8")
    _commit(repo)
    (repo / "compose.yml").write_text(
        "services:\n  db:\n    image: postgres:16\n", encoding="utf-8")
    (repo / "app" / "package.json").write_text(
        '{"name": "app", "dependencies": {"stripe": "1"}}', encoding="utf-8")
    opened: list[str] = []
    real = Path.read_text

    def spy(self, *args, **kwargs):
        opened.append(str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    record, _, _ = stackmap.build_record(repo)
    assert not [p for p in opened if str(repo.resolve()) in str(Path(p).resolve())]
    text = canonical(record)
    assert "postgres" not in text and "stripe" not in text
    assert "compose.yml" not in record["coverage"]["files_read"]
    assert record["coverage"]["files_read"] == ["app/Dockerfile"]


def test_the_sdk_overlay_is_read_at_the_stamped_commit(tmp_path):
    repo = tmp_path / "overlay-dirty"
    repo.mkdir()
    (repo / "requirements.txt").write_text("posthog==1\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    _commit(repo)
    overlay = repo / ".graphban"
    overlay.mkdir()
    (overlay / "stack-sdks.toml").write_text(
        '[[sdk]]\nid = "posthog"\npackages = ["posthog"]\nnode = "posthog"\n'
        'group = "external"\nlabel = "PostHog"\nprotocol = "https"\n',
        encoding="utf-8",
    )
    record, _, _ = stackmap.build_record(repo)
    assert not any(n["id"] == "posthog" for n in record["external"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "overlay")
    record, _, _ = stackmap.build_record(repo)
    assert _node(record, "external", "posthog")["label"] == "PostHog"


def _root_template_repo(tmp_path, compose: str | None) -> Path:
    repo = tmp_path / "rooted"
    repo.mkdir()
    for name in ("api", "web"):
        (repo / name).mkdir()
        (repo / name / "requirements.txt").write_text("stripe==8.0\n", encoding="utf-8")
    if compose is not None:
        (repo / "compose.yml").write_text(compose, encoding="utf-8")
    (repo / ".env.example").write_text("OPENAI_API_KEY=\n", encoding="utf-8")
    _commit(repo)
    return repo


def test_a_root_template_name_goes_to_the_service_that_declares_it(tmp_path):
    """GRPH-1104: a root .env.example drew web -> openai when only api reads it."""
    repo = _root_template_repo(tmp_path,
        "services:\n"
        "  api:\n"
        "    build: ./api\n"
        "    environment:\n"
        "      - OPENAI_API_KEY\n"
        "  web:\n"
        "    build: ./web\n")
    record, warnings, _coverage = stackmap.build_record(repo)
    to_openai = [(e["from"], e["to"]) for e in record["edges"] if e["to"] == "openai"]
    assert to_openai == [("api", "openai")]
    assert not [e for e in record["edges"] if e["from"] == "web" and e["to"] != "stripe"]
    assert warnings == []
    assert canonical(record) == canonical(stackmap.build_record(repo)[0])


def test_a_root_template_with_no_compose_goes_to_every_component_and_says_so(tmp_path):
    repo = _root_template_repo(tmp_path, None)
    record, warnings, _coverage = stackmap.build_record(repo)
    assert sorted(n["id"] for n in record["components"]) == ["api", "web"]
    assert sorted(e["from"] for e in record["edges"] if e["to"] == "openai") == ["api", "web"]
    assert [w for w in warnings if ".env.example" in w]


def test_a_root_template_read_through_env_file_goes_to_its_reader(tmp_path):
    repo = _root_template_repo(tmp_path,
        "services:\n"
        "  api:\n"
        "    build: ./api\n"
        "  web:\n"
        "    build: ./web\n"
        "    env_file: .env.example\n")
    record, warnings, _coverage = stackmap.build_record(repo)
    assert [e["from"] for e in record["edges"] if e["to"] == "openai"] == ["web"]
    assert warnings == []


@pytest.mark.parametrize("worker_env", [
    "    environment:\n      - OPENAI_API_KEY\n",
    "    env_file: .env.example\n",
])
def test_a_root_template_named_only_by_an_image_service_is_not_every_component(
        tmp_path, worker_env):
    """GRPH-1104 bounce: a service that builds nothing still counts as compose naming it."""
    repo = tmp_path / "imaged"
    repo.mkdir()
    for name in ("api", "web"):
        (repo / name).mkdir()
        (repo / name / "requirements.txt").write_text("stripe==8.0\n", encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    build: ./api\n"
        "  web:\n"
        "    build: ./web\n"
        "  worker:\n"
        "    image: alpine\n" + worker_env, encoding="utf-8")
    (repo / ".env.example").write_text("OPENAI_API_KEY=\nANTHROPIC_API_KEY=\n",
                                       encoding="utf-8")
    _commit(repo)
    record, warnings, _coverage = stackmap.build_record(repo)
    assert not [e for e in record["edges"]
                if e["from"] in ("api", "web") and e["to"] in ("openai", "anthropic")]
    assert [e["from"] for e in record["edges"] if e["to"] == "openai"] == ["worker"]
    assert not [w for w in warnings if ".env.example" in w]
    assert {"openai", "anthropic"} <= {n["id"] for n in record["external"]}


def test_this_repo_root_template_draws_no_web_edge_to_a_model_provider():
    record, _, _coverage = stackmap.build_record(ROOT)
    providers = {"anthropic", "openai", stackmap.LOCAL_NODE}
    assert not [e for e in record["edges"] if e["from"] == "web" and e["to"] in providers]
    assert _edge(record, "web", "api", "depends_on")
    ids = {n["id"] for n in record["external"] + record["infrastructure"]}
    assert providers <= ids


def test_a_monorepo_keeps_packages_comments_and_every_provenance(tmp_path):
    """A package with no shipped SDK is still a component, and a comment is not silence.

    The root template is attributed to the root package, not to every crate. A
    URL that exists only in source stays out. Two rules for one edge both stay.
    """
    repo = tmp_path / "super"
    repo.mkdir()
    (repo / "compose.yml").write_text(
        "services:\n  db:\n    image: pgvector/pgvector:pg16\n", encoding="utf-8")
    (repo / "package.json").write_text(json.dumps({
        "name": "super-arc",
        "dependencies": {
            "pg": "8.0.0",
            "@anthropic-ai/sdk": "0.1.0",
            "resend": "1.0.0",
            "@vercel/functions": "1.0.0",
        },
    }), encoding="utf-8")
    scribe = repo / "apps" / "scribe"
    scribe.mkdir(parents=True)
    (scribe / "package.json").write_text(json.dumps({
        "name": "@super-arc/scribe-desktop",
        "dependencies": {"@super-arc/desktop-updater": "file:../../packages/updater"},
    }), encoding="utf-8")
    updater = repo / "packages" / "updater"
    updater.mkdir(parents=True)
    (updater / "package.json").write_text(
        json.dumps({"name": "@super-arc/desktop-updater"}), encoding="utf-8")
    crate = scribe / "src-tauri"
    crate.mkdir()
    (crate / "Cargo.toml").write_text(
        "[package]\nname = \"super-arc-scribe\"\nversion = \"0.1.0\"\n"
        "[dependencies]\nsuperarc-build-info = { path = \"../../../packages/build-info\" }\n",
        encoding="utf-8")
    info = repo / "packages" / "build-info"
    info.mkdir()
    (info / "Cargo.toml").write_text(
        "[package]\nname = \"superarc-build-info\"\nversion = \"0.1.0\"\n",
        encoding="utf-8")
    (repo / "vercel.json").write_text("{}\n", encoding="utf-8")
    (repo / "notes").mkdir()
    (repo / "notes" / "requirements.txt").write_text("requests==2.0\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "chat.py").write_text(
        "URL = 'wss://irc-ws.chat.twitch.tv'\n"
        "YT = 'rtmp://a.rtmp.youtube.com/live2'\n"
        "MARKER = 'only-in-source'\n",
        encoding="utf-8")
    (repo / ".env.example").write_text(
        "DATABASE_URL=postgresql://sagaforge:sagaforge-password@localhost:5434/app\n"
        "AUTH_SECRET=generate-with-openssl-rand-base64-32\n"
        "# ENCRYPTION_KEY=generate-with-openssl-rand-base64-32\n"
        "# XAI_API_KEY=\n"
        "# XAI_MODEL=grok-4\n"
        "# OLLAMA_BASE_URL=http://localhost:11434/v1\n"
        "# VOYAGE_API_KEY=\n"
        "# GOOGLE_CLIENT_ID=\n"
        "# GOOGLE_CLIENT_SECRET=\n"
        "# DESKTOP_GITHUB_TOKEN=\n"
        "# talks to https://test-api.creem.io and https://api.creem.io\n"
        "# CREEM_API_KEY=\n"
        "# CREEM_WEBHOOK_SECRET=\n"
        "# CREEM_API_BASE=\n"
        "# SSO_ISSUER=\n"
        "# RESEND_API_KEY=\n",
        encoding="utf-8")
    _commit(repo)
    record, warnings, coverage = stackmap.build_record(repo)
    text = canonical(record)

    by_dir = {node["dir"]: node for node in record["components"]}
    assert by_dir[""]["label"] == "super-arc"
    assert by_dir[""]["id"] == "super-arc"
    assert by_dir["apps/scribe"]["label"] == "@super-arc/scribe-desktop"
    assert by_dir["packages/updater"]["id"] == "@super-arc/desktop-updater"
    assert by_dir["apps/scribe/src-tauri"]["label"] == "super-arc-scribe"
    assert by_dir["packages/build-info"]["label"] == "superarc-build-info"
    assert "notes" not in by_dir

    updater_edge = _edge(record, "@super-arc/scribe-desktop", "@super-arc/desktop-updater", "internal")
    assert updater_edge["provenance"]["rule"] == "manifest.file"
    crate_edge = _edge(record, "super-arc-scribe", "superarc-build-info", "internal")
    assert crate_edge["provenance"]["rule"] == "manifest.file"
    assert _node(record, "external", "resend")["label"] == "Resend"
    assert _node(record, "external", "vercel")["label"] == "Vercel"
    vercel = _edge(record, "super-arc", "vercel", "https")
    assert {item["file"] for item in vercel["provenances"]} == {"package.json", "vercel.json"}
    assert vercel["state"] == "set"

    db = _edge(record, "super-arc", "db", "postgres")
    assert {item["file"] for item in db["provenances"]} == {"package.json", ".env.example"}
    assert db["provenance"]["file"] == "package.json"
    assert db["state"] == "set"

    xai = _edge(record, "super-arc", "xai", "https")
    assert xai["state"] == "documented"
    assert xai["provenance"]["file"] == ".env.example"
    assert _node(record, "external", "xai")["label"] == "xAI"
    assert _node(record, "external", "github")["label"] == "GitHub"
    assert _edge(record, "super-arc", "google", "https")["state"] == "documented"
    ollama = _edge(record, "super-arc", stackmap.LOCAL_NODE, "https")
    assert ollama["state"] == "documented"
    assert ollama["env"] == "OLLAMA_BASE_URL"
    creem = _node(record, "external", "creem")
    assert creem["label"] == "Creem"
    assert not [n for n in record["external"] if "creem.io" in n["id"]]
    creem_edge = _edge(record, "super-arc", "creem", "https")
    assert creem_edge["state"] == "documented"
    assert any(item["rule"] == "env.comment" for item in creem_edge["provenances"])

    assert not [e for e in record["edges"] if e["from"] != "super-arc" and e["protocol"] != "internal"]
    assert any("root component" in warning for warning in warnings)
    assert "1 produced nothing" in coverage
    assert "5 commented template keys skipped" in coverage
    assert "source files scanned for raw HTTP calls" in coverage
    for secret in (
        "sagaforge-password", "://", "generate-with-openssl", "AUTH_SECRET",
        "ENCRYPTION_KEY", "CREEM_WEBHOOK_SECRET", "XAI_MODEL", "SSO_ISSUER",
        "irc-ws.chat.twitch.tv", "rtmp.youtube.com", "only-in-source",
    ):
        assert secret not in text


def test_a_dockerfile_uses_the_package_name_and_keeps_its_image(tmp_path):
    """A Dockerfile must not name the component, and must not hang FROM on the parent."""
    repo = tmp_path / "pkg"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "rootpkg"}), encoding="utf-8")
    web = repo / "web"
    web.mkdir()
    (web / "package.json").write_text(json.dumps({"name": "@acme/web"}), encoding="utf-8")
    (web / "Dockerfile").write_text("FROM postgres:16\n", encoding="utf-8")
    (repo / "ops").mkdir()
    (repo / "ops" / "Dockerfile").write_text("FROM redis:7\n", encoding="utf-8")
    api = repo / "api"
    api.mkdir()
    (api / "package.json").write_text(json.dumps({"name": "@acme/api"}), encoding="utf-8")
    (api / "Dockerfile").write_text("FROM nginx:alpine\n", encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n"
        "  app:\n"
        "    build: .\n"
        "  api:\n"
        "    image: nginx:alpine\n",
        encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    by_dir = {node["dir"]: node["id"] for node in record["components"]}
    assert by_dir["web"] == "@acme/web"
    assert by_dir["api"] == "@acme/api"
    assert by_dir["ops"] == "ops"
    assert "unresolved-api" not in by_dir.values()
    assert _edge(record, "@acme/web", "postgres", "postgres")["provenance"]["file"] == "web/Dockerfile"
    assert not [e for e in record["edges"] if e["from"] == "app" and e["to"] == "postgres"]
    assert _edge(record, "ops", "redis", "redis")


def test_python_and_go_packages_are_components_with_no_compose_or_dockerfile(tmp_path):
    """GRPH-2178: shaped like this repo — cli/ and fleet/ are published Python packages
    that no compose file or Dockerfile builds. They are on the map, not absent."""
    repo = tmp_path / "mono"
    repo.mkdir()
    (repo / "backend").mkdir()
    (repo / "backend" / "pyproject.toml").write_text(
        '[project]\nname = "agentledger-backend"\n', encoding="utf-8")
    (repo / "compose.yml").write_text(
        "services:\n  api:\n    build: ./backend\n", encoding="utf-8")
    (repo / "cli").mkdir()
    (repo / "cli" / "pyproject.toml").write_text(
        '[project]\nname = "graphban-cli"\ndependencies = ["httpx>=0.27"]\n', encoding="utf-8")
    (repo / "fleet").mkdir()
    (repo / "fleet" / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "graphban-fleet"\n', encoding="utf-8")
    (repo / "svc").mkdir()
    (repo / "svc" / "go.mod").write_text(
        "// the service\nmodule github.com/acme/svc\n\ngo 1.22\n", encoding="utf-8")
    # A tool-config-only pyproject (ruff, pytest) names no package and is not a component.
    (repo / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    by_dir = {node["dir"]: node["id"] for node in record["components"]}
    assert by_dir == {
        "backend": "api",
        "cli": "graphban-cli",
        "fleet": "graphban-fleet",
        "svc": "github.com/acme/svc",
    }
    cli = _node(record, "components", "graphban-cli")
    assert cli["provenance"] == {"file": "cli/pyproject.toml", "rule": "manifest", "line": 2}
    assert _node(record, "components", "github.com/acme/svc")["provenance"]["line"] == 2


def test_a_test_fixture_manifest_is_not_a_component(tmp_path):
    """A scanner fixture shaped like another repo draws nothing on this repo's map."""
    repo = tmp_path / "fixtured"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "solo"\n', encoding="utf-8")
    for sub in ("tests/fixtures/go", "pkg/testdata/mod"):
        (repo / sub).mkdir(parents=True)
        (repo / sub / "go.mod").write_text("module example.com/fixture\n", encoding="utf-8")
    (repo / "tests" / "fixtures" / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    assert [n["dir"] for n in record["components"]] == [""]
    assert not record["coverage"]["unread"]


def test_a_root_package_is_a_component_keyed_to_the_root(tmp_path):
    repo = tmp_path / "single"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "solo"\n', encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    assert [(n["id"], n["dir"]) for n in record["components"]] == [("solo", "")]


def test_a_comment_url_survives_a_later_equals_and_reaches_the_reader(tmp_path):
    repo = tmp_path / "commented"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "rootpkg"}), encoding="utf-8")
    (repo / "api").mkdir()
    (repo / "compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    build: ./api\n"
        "    env_file: .env.example\n",
        encoding="utf-8")
    (repo / ".env.example").write_text(
        "OPENAI_API_KEY=\n"
        "# Stripe dashboard https://dashboard.stripe.com/test (api version=2024)\n",
        encoding="utf-8")
    _commit(repo)
    record, _, _coverage = stackmap.build_record(repo)
    edge = _edge(record, "api", "stripe", "https")
    assert edge["state"] == "documented"
    assert edge["provenance"]["rule"] == "env.comment"
    assert not [e for e in record["edges"] if e["from"] == "rootpkg" and e["to"] == "stripe"]


def test_a_path_outside_the_repo_is_not_an_internal_edge(tmp_path):
    repo = tmp_path / "links"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({
        "name": "app",
        "dependencies": {
            "up": "file:../outside",
            "abs": "file:/etc/passwd",
            "url": "file:https://evil.example/pkg.tgz",
            "missing": "file:./missing",
        },
    }), encoding="utf-8")
    crate = repo / "crate"
    crate.mkdir()
    (crate / "Cargo.toml").write_text(
        "[package]\nname = \"crate-a\"\nversion = \"0.1.0\"\n"
        "[dependencies]\n"
        "up = { path = \"../../outside\" }\n"
        "renamed = { package = \"crate-b\", workspace = true }\n",
        encoding="utf-8")
    other = repo / "crate-b"
    other.mkdir()
    (other / "Cargo.toml").write_text(
        "[package]\nname = \"crate-b\"\nversion = \"0.1.0\"\n", encoding="utf-8")
    _commit(repo)
    record, warnings, _coverage = stackmap.build_record(repo)
    internal = [e for e in record["edges"] if e["protocol"] == "internal"]
    renamed = _edge(record, "crate-a", "crate-b", "internal")
    assert renamed["label"] == "renamed"
    assert {e["label"] for e in internal} == {"renamed", "missing"}
    labels = {n["label"] for n in record["unresolved"]}
    assert "up" not in labels and "abs" not in labels and "url" not in labels
    assert "missing" in labels
    assert any("points outside the repo" in warning for warning in warnings)


# ---- what a post says it did (GRPH-1103) ----------------------------------------------------
# A real HTTP server on loopback, so the confirmation and the refusal go through the same
# transport and error parsing a person's post does.


@pytest.fixture()
def fake_server():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"requests": [], "status": 200, "reply": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state["requests"].append((self.path, self.headers.get("X-API-Key"), json.loads(raw)))
            reply = state["reply"](json.loads(raw)) if callable(state["reply"]) else state["reply"]
            data = json.dumps(reply).encode()
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def _mapped_app(isolated, monkeypatch) -> tuple[Path, str]:
    repo = isolated / "app"
    repo.mkdir()
    _write_app(repo)
    sha = _commit(repo)
    monkeypatch.setenv("GBFLEET_API_KEY", "gb_sk_seat")
    return repo, sha


def test_a_real_post_says_it_posted_and_where(isolated, monkeypatch, capsys, fake_server):
    repo, sha = _mapped_app(isolated, monkeypatch)
    fake_server["reply"] = lambda body: {**body, "mapped_at": "2026-10-23T10:00:00Z",
                                         "posted_by": "seat-1"}
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == 0
    assert len(fake_server["requests"]) == 1
    captured = capsys.readouterr()
    assert captured.out == canonical(fake_server["requests"][0][2])
    assert (f"gban: posted demo app map at {sha[:7]} to {fake_server['url']}"
            in captured.err)
    assert "posted_by seat-1" in captured.err
    assert "dry run" not in captured.err


def test_dry_run_says_nothing_was_posted(isolated, monkeypatch, capsys, fake_server):
    repo, _ = _mapped_app(isolated, monkeypatch)
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--dry-run", "--repo", str(repo)]) == 0
    captured = capsys.readouterr()
    assert fake_server["requests"] == []
    assert "gban: dry run, nothing posted" in captured.err
    assert "source files scanned for raw HTTP calls" in captured.err
    assert "files read" in captured.err
    assert "posted demo" not in captured.err
    assert json.loads(captured.out)["project_id"] == "demo"


def test_a_refused_post_prints_the_reasons_and_not_the_record(isolated, monkeypatch, capsys,
                                                              fake_server):
    repo, _ = _mapped_app(isolated, monkeypatch)
    fake_server["status"] = 422
    fake_server["reply"] = {"detail": [{"path": "edges[2].to", "reason": "unresolved node"},
                                       {"path": "mapped_sha", "reason": "unknown is not a commit"}]}
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == EXIT_REFUSED
    assert len(fake_server["requests"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "edges[2].to: unresolved node" in captured.err
    assert "mapped_sha: unknown is not a commit" in captured.err
    assert "posted demo" not in captured.err


# ---- raw HTTP calls in source (GRPH-1464) ----------------------------------------------------

def _raw_http_app(root: Path) -> Path:
    repo = root / "rawapp"
    (repo / "api" / "app").mkdir(parents=True)
    (repo / "api" / "tests").mkdir()
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "api" / "pyproject.toml").write_text(
        '[project]\nname = "api"\ndependencies = ["stripe>=5"]\n', encoding="utf-8")
    (repo / "api" / ".env.example").write_text(
        "BILLING_URL=https://billing.partner.io/v1\n", encoding="utf-8")
    (repo / "web" / "package.json").write_text(
        '{"name": "web", "dependencies": {}}\n', encoding="utf-8")
    (repo / "api" / "app" / "geo.py").write_text(
        "import requests\n"
        "API = 'https://docs.not-a-call.io/readme'\n"
        "def where(ip):\n"
        "    return requests.get(f'https://ipinfo.io/{ip}/json?token=x', timeout=5)\n"
        "def pay():\n"
        "    return requests.post('https://api.stripe.com/v1/charges')\n"
        "def bill():\n"
        "    return requests.post('https://billing.partner.io/v1/invoices')\n"
        "# requests.get('https://commented.out.io/')\n"
        "def demo():\n"
        "    return requests.get('https://api.example.com/x')\n",
        encoding="utf-8")
    (repo / "api" / "tests" / "test_geo.py").write_text(
        "requests.get('https://only-in-tests.io/')\n", encoding="utf-8")
    (repo / "web" / "src" / "weather.ts").write_text(
        "export const w = () => fetch(`https://api.weather.dev/today`);\n"
        "export const again = () => fetch('https://ipinfo.io/me');\n",
        encoding="utf-8")
    _commit(repo)
    return repo


def test_a_raw_http_call_the_table_does_not_match_is_an_edge_naming_its_file(tmp_path):
    repo = _raw_http_app(tmp_path)
    record, _warnings, coverage = stackmap.build_record(repo)

    ipinfo = _edge(record, "api", "ipinfo.io", "https")
    assert ipinfo["label"] == stackmap.RAW_HTTP_LABEL
    assert ipinfo["provenance"] == {"file": "api/app/geo.py",
                                    "rule": stackmap.RAW_HTTP_RULE, "line": 4}
    assert _node(record, "external", "ipinfo.io")["provenance"]["file"] == "api/app/geo.py"
    weather = _edge(record, "web", "api.weather.dev", "https")
    assert weather["provenance"]["file"] == "web/src/weather.ts"
    # The same host from a second deployable is a second edge, not a merged one.
    assert _edge(record, "web", "ipinfo.io", "https")["provenance"]["line"] == 2

    hosts = {n["id"] for n in record["external"] + record["unresolved"]}
    # Not calls, or not the app's: a constant, a comment, an example host, a test file.
    for host in ("docs.not-a-call.io", "commented.out.io", "api.example.com",
                 "only-in-tests.io"):
        assert host not in hosts, host
    text = canonical(record)
    assert "://" not in text and "token=x" not in text and "/charges" not in text
    assert "2 source files scanned for raw HTTP calls, 3 call(s) mapped" in coverage


def test_a_call_the_parser_already_maps_is_unchanged(tmp_path, monkeypatch):
    """api.stripe.com is the stripe row's domain (manifest), and billing.partner.io is the
    env template's host: neither gains a node, an edge, or a provenance from the source."""
    repo = _raw_http_app(tmp_path)
    record, _, _ = stackmap.build_record(repo)
    monkeypatch.setattr(stackmap, "_walk_source", lambda *a, **k: 0)
    parser_only, _, _ = stackmap.build_record(repo)

    raw = [e for e in record["edges"] if e["provenance"]["rule"] == stackmap.RAW_HTTP_RULE]
    rest = [e for e in record["edges"] if e not in raw]
    assert rest == parser_only["edges"], "the source pass changed an edge the parser drew"
    assert {e["to"] for e in raw} == {"ipinfo.io", "api.weather.dev"}
    for edge in rest:
        assert all(p["rule"] != stackmap.RAW_HTTP_RULE for p in edge["provenances"])
    assert "api.stripe.com" not in {n["id"] for n in record["external"]}
    assert _edge(record, "api", "billing.partner.io", "https")["provenance"]["file"] \
        == "api/.env.example"


def test_the_same_tree_gives_the_same_record_with_raw_http_calls(tmp_path):
    repo = _raw_http_app(tmp_path)
    first, _, _ = stackmap.build_record(repo)
    second, _, _ = stackmap.build_record(repo)
    assert canonical(first) == canonical(second)
    assert any(e["provenance"]["rule"] == stackmap.RAW_HTTP_RULE for e in first["edges"])


@pytest.mark.parametrize("line,host", [
    ("r = httpx.get('https://a.svc.io/x')", "a.svc.io"),
    ("const r = await axios.post(\"https://b.svc.io/y\", body)", "b.svc.io"),
    ("resp, err := http.Get(\"https://c.svc.io/z\")", "c.svc.io"),
    ("req, _ := http.NewRequest(\"POST\", \"https://d.svc.io/\", nil)", "d.svc.io"),
    ("res = Net::HTTP.get(URI(\"https://e.svc.io/\"))", "e.svc.io"),
    ("urllib.request.urlopen('http://f.svc.io/')", "f.svc.io"),
])
def test_raw_http_calls_reads_each_language_shape(line, host):
    assert [h for _, _, h in stackmap.raw_http_calls(line)] == [host]


@pytest.mark.parametrize("line", [
    "BASE = 'https://g.svc.io/'",
    "requests.get(f'https://{host}/x')",
    "fetch(`https://${base}/x`)",
    "requests.get('http://localhost:8000/')",
    "// fetch('https://h.svc.io/')",
])
def test_raw_http_calls_skips_what_is_not_a_call_to_a_named_host(line):
    assert stackmap.raw_http_calls(line) == []


# ---- coverage: unread files and the posted field (GRPH-2171) ---------------------------------

_UNSUPPORTED_FIXTURE = {
    "java/pom.xml": "<project><groupId>g</groupId></project>\n",
    "legacy/setup.py": "from setuptools import setup\nsetup(name='legacy')\n",
    "pipenv/Pipfile": "[packages]\nrequests = '*'\n",
    ".env.sample": "STRIPE_SECRET_KEY=\n",
    ".env.template": "DATABASE_URL=\n",
}


def _unsupported_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "web").mkdir(parents=True)
    (repo / "web" / "package.json").write_text('{"name": "web"}\n')
    (repo / "gradle").mkdir()
    (repo / "gradle" / "build.gradle").write_text("plugins { id 'java' }\n")
    (repo / "gradlekts").mkdir()
    (repo / "gradlekts" / "build.gradle.kts").write_text("plugins { java }\n")
    (repo / "php").mkdir()
    (repo / "php" / "composer.json").write_text(
        '{"name": "acme/php", "require": {"stripe/stripe-php": "^10"}}\n')
    for rel, text in _UNSUPPORTED_FIXTURE.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    # Not recognised as configuration: a plain YAML file and a workflow are not unread.
    (repo / "docs.yml").write_text("title: docs\n")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("on: push\njobs: {}\n")
    _commit(repo)
    return repo


def test_recognised_but_unsupported_files_are_unread_with_a_reason(tmp_path):
    repo = _unsupported_repo(tmp_path)
    record, _warnings, line = stackmap.build_record(repo)
    unread = {entry["path"]: entry["reason"] for entry in record["coverage"]["unread"]}
    assert set(unread) == set(_UNSUPPORTED_FIXTURE)
    assert "php/composer.json" not in unread  # Composer is parsed (GRPH-2195)
    assert all(reason for reason in unread.values())
    assert ".env.example" in unread[".env.sample"]
    # The files a parser did read are not unread, and the stderr line names each unread.
    assert record["coverage"]["files_read"] == [
        "gradle/build.gradle", "gradlekts/build.gradle.kts", "php/composer.json",
        "web/package.json"]
    assert f"{len(_UNSUPPORTED_FIXTURE)} unread" in line
    for rel in _UNSUPPORTED_FIXTURE:
        assert f"unread {rel}: " in line


def test_the_record_carries_the_coverage_as_a_field(tmp_path):
    repo = _unsupported_repo(tmp_path)
    record, _, _ = stackmap.build_record(repo)
    coverage = record["coverage"]
    assert set(coverage) == {
        "files_read", "produced_nothing", "unread", "commented_template_keys_skipped",
        "sources_scanned", "raw_http_calls_mapped",
    }
    assert coverage["produced_nothing"] == []
    assert [e["path"] for e in coverage["unread"]] == sorted(_UNSUPPORTED_FIXTURE)
    # Deterministic: the same tree is the same record, coverage included.
    assert canonical(stackmap.build_record(repo)[0]) == canonical(record)


def test_only_supported_files_report_nothing_unread(tmp_path):
    repo = tmp_path / "app"
    repo.mkdir()
    _write_app(repo)
    _commit(repo)
    record, _, line = stackmap.build_record(repo)
    assert record["coverage"]["unread"] == []
    assert record["coverage"]["files_read"]
    assert " 0 unread" in line
    assert "\n  unread" not in line


def test_an_unreadable_manifest_is_unread_not_read(tmp_path):
    repo = tmp_path / "app"
    (repo / "web").mkdir(parents=True)
    (repo / "web" / "package.json").write_text('{"name": "web"}\n')
    (repo / "api").mkdir()
    (repo / "api" / "package.json").write_bytes(b'{"name": "\xff\xfe"}\n')
    _commit(repo)
    record, warnings, _ = stackmap.build_record(repo)
    assert "skipped unreadable api/package.json" in warnings
    assert "api/package.json" not in record["coverage"]["files_read"]
    assert [e["path"] for e in record["coverage"]["unread"]] == ["api/package.json"]


def test_a_post_sends_the_coverage(isolated, monkeypatch, capsys, fake_server):
    repo, _ = _mapped_app(isolated, monkeypatch)
    (repo / "pom.xml").write_text("<project/>\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "pom")
    fake_server["reply"] = lambda body: body
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == 0
    sent = fake_server["requests"][0][2]
    assert sent["coverage"]["unread"] == [{"path": "pom.xml",
                                           "reason": "Maven manifest: no artifactId of its own"}]
    assert "does not store coverage" not in capsys.readouterr().err


def test_a_server_without_coverage_gets_the_record_without_it_and_says_so(
        isolated, monkeypatch, capsys, fake_server):
    repo, _ = _mapped_app(isolated, monkeypatch)

    def reply(body):
        if "coverage" in body:
            fake_server["status"] = 422
            return {"detail": [{"path": "coverage", "reason": "unknown field"}]}
        fake_server["status"] = 200
        return body

    fake_server["reply"] = reply
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == 0
    assert len(fake_server["requests"]) == 2
    retried = fake_server["requests"][1][2]
    assert "coverage" not in retried
    captured = capsys.readouterr()
    assert captured.out == canonical(retried)
    assert "does not store coverage" in captured.err


def test_a_refusal_naming_more_than_coverage_is_not_retried(isolated, monkeypatch, capsys,
                                                            fake_server):
    repo, _ = _mapped_app(isolated, monkeypatch)
    fake_server["status"] = 422
    fake_server["reply"] = {"detail": [{"path": "coverage", "reason": "unknown field"},
                                       {"path": "edges[0].to", "reason": "unresolved node"}]}
    assert main(["--server", fake_server["url"], "--project", "demo",
                 "stack", "map", "--repo", str(repo)]) == EXIT_REFUSED
    assert len(fake_server["requests"]) == 1


def test_go_workspace_modules_are_components_and_cite_their_files(tmp_path):
    """GRPH-2193: every module go.work lists is a component named by its go.mod path."""
    repo = tmp_path / "gows"
    shutil.copytree(Path(__file__).parent / "fixtures" / "go-workspace", repo)
    _commit(repo)
    record, _, coverage = stackmap.build_record(repo)
    by_dir = {node["dir"]: node["id"] for node in record["components"]}
    assert by_dir["worker"] == "github.com/acme/platform/worker"
    assert by_dir["libs/shared"] == "github.com/acme/platform/shared"
    assert by_dir["api"] == "api"  # compose named it first
    shared = _node(record, "components", "github.com/acme/platform/shared")
    assert shared["provenance"] == {"file": "libs/shared/go.mod", "rule": "manifest", "line": 1}
    assert _node(record, "infrastructure", "db")["provenance"]["file"] == "compose.yml"
    assert "go.work" in record["coverage"]["files_read"]
    assert "go.work" not in record["coverage"]["produced_nothing"]
    assert "go.work" not in coverage


def test_go_work_use_directives_parse_single_and_block_forms():
    """GRPH-2193: `use ./x`, a `use (...)` block, comments and quotes all name directories."""
    text = ('go 1.22\n'
            'use ./tools // codegen\n'
            'use (\n'
            '\t./api\n'
            '\t"./worker"\n'
            '\t// ./disabled\n'
            ')\n'
            'replace example.com/x => ./x\n')
    assert stackmap._gowork_uses(text) == [("./tools", 2), ("./api", 4), ('./worker', 5)]


def test_a_go_work_listing_no_mapped_module_produced_nothing(tmp_path):
    """A go.work whose `use` targets have no go.mod declares nothing and says so."""
    repo = tmp_path / "gows"
    (repo / "ghost").mkdir(parents=True)
    (repo / "go.work").write_text("go 1.22\nuse ./ghost\nuse ../outside\n", encoding="utf-8")
    (repo / "ghost" / "main.go").write_text("package main\n", encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "package.json").write_text('{"name": "web"}\n', encoding="utf-8")
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    assert [n["dir"] for n in record["components"]] == ["web"]
    assert record["coverage"]["produced_nothing"] == ["go.work"]


def test_test_fixture_manifests_are_not_components(tmp_path):
    """A fixture repo under tests/ (a yarn workspace, a pom.xml) is test data, not a
    deployable of the repo that carries it: no component, no unread row (GRPH-2185)."""
    repo = tmp_path / "carrier"
    repo.mkdir()
    (repo / "app").mkdir()
    (repo / "app" / "package.json").write_text('{"name": "app"}\n', encoding="utf-8")
    fixture = repo / "cli" / "tests" / "fixtures" / "yarn"
    (fixture / "packages" / "web").mkdir(parents=True)
    (fixture / "package.json").write_text('{"name": "fx", "workspaces": ["packages/*"]}\n',
                                          encoding="utf-8")
    (fixture / "packages" / "web" / "package.json").write_text('{"name": "web"}\n',
                                                               encoding="utf-8")
    (fixture / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    _commit(repo)
    record, _, coverage = stackmap.build_record(repo)
    assert [n["dir"] for n in record["components"]] == ["app"]
    assert "fixtures" not in canonical(record)
    assert "fixtures" not in json.dumps(coverage)


def test_composer_manifests_are_components_named_by_name_field(tmp_path):
    """GRPH-2195: each composer.json is a component named by its `name`, citing the file."""
    repo = tmp_path / "php"
    shutil.copytree(Path(__file__).parent / "fixtures" / "php", repo)
    _commit(repo)
    record, _, coverage = stackmap.build_record(repo)
    web = _node(record, "components", "acme/web")
    assert web["dir"] == "app"
    assert web["provenance"] == {"file": "app/composer.json", "rule": "manifest", "line": 2}
    worker = _node(record, "components", "acme/worker")
    assert worker["provenance"]["file"] == "worker/composer.json"
    assert _node(record, "infrastructure", "db")["provenance"]["file"] == "compose.yml"
    assert "app/composer.json" in record["coverage"]["files_read"]
    assert "app/composer.json" not in record["coverage"]["unread"]
    assert "composer.json" not in coverage


def test_a_gemfile_alone_is_a_component_named_by_its_directory(isolated, capsys):
    """GRPH-2272: a Ruby repo with no Dockerfile or compose file still maps its Gemfile."""
    repo = isolated / "rubyapp"
    repo.mkdir()
    (repo / "Gemfile").write_text('source "https://rubygems.org"\ngem "rack"\n',
                                  encoding="utf-8")
    (repo / "Gemfile.lock").write_text("GEM\n  specs:\n    rack (3.0.0)\n", encoding="utf-8")
    (repo / "lib").mkdir()
    (repo / "lib" / "app.rb").write_text("module App; end\n", encoding="utf-8")
    _commit(repo)
    assert main(["stack", "map", "--dry-run", "--repo", str(repo)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert [(n["id"], n["dir"], n["provenance"]) for n in record["components"]] == [
        ("rubyapp", "", {"file": "Gemfile", "rule": "manifest", "line": 1})]
    assert "Gemfile" in record["coverage"]["files_read"]


def test_a_gemfile_is_named_by_the_gemspec_beside_it(tmp_path):
    """GRPH-2272: `spec.name` or `Gem::Specification.new "name"` names the component."""
    repo = tmp_path / "gems"
    (repo / "core").mkdir(parents=True)
    (repo / "Gemfile").write_text('source "https://rubygems.org"\ngemspec\n', encoding="utf-8")
    (repo / "sinatra.gemspec").write_text(
        "Gem::Specification.new 'sinatra', Sinatra::VERSION do |s|\n  s.summary = 'x'\nend\n",
        encoding="utf-8")
    (repo / "core" / "Gemfile").write_text('gem "rack"\n', encoding="utf-8")
    (repo / "core" / "core.gemspec").write_text(
        'Gem::Specification.new do |spec|\n  spec.name = "rack-protection"\nend\n',
        encoding="utf-8")
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    got = {n["id"]: (n["dir"], n["provenance"]["file"]) for n in record["components"]}
    assert got == {"sinatra": ("", "Gemfile"), "rack-protection": ("core", "core/Gemfile")}


def test_composer_packages_skip_php_and_extensions():
    text = '{"require": {"php": "^8", "ext-json": "*", "a/b": "1"}, "require-dev": {"c/d": "2"}}'
    names = [n for n, _ in stackmap.packages_in(Path("composer.json"), text)]
    assert names == ["a/b", "c/d"]


def test_maven_and_gradle_fixture_maps_components_and_infra(tmp_path):
    """GRPH-2194: pom.xml, modules, Gradle builds and settings includes are components."""
    repo = tmp_path / "jvm"
    shutil.copytree(Path(__file__).parent / "fixtures" / "jvm", repo)
    (repo / "osv-scanner.json").unlink()
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    got = {n["id"]: (n["dir"], n["provenance"]["file"]) for n in record["components"]}
    assert got == {
        "acme-parent": ("", "pom.xml"),
        "app": ("app", "app/pom.xml"),
        "acme-lib": ("lib", "lib/pom.xml"),
        "kotlin-service": ("kotlin-service", "kotlin-service/settings.gradle.kts"),
        "api": ("kotlin-service/api", "kotlin-service/settings.gradle.kts"),
        "worker": ("kotlin-service/worker", "kotlin-service/settings.gradle.kts"),
    }
    assert _node(record, "infrastructure", "db")["provenance"]["file"] == "compose.yml"
    unread = {e["path"] for e in record["coverage"]["unread"]}
    assert not {p for p in unread if p.endswith(("pom.xml", ".gradle", ".kts"))}
    assert "kotlin-service/api/build.gradle.kts" in record["coverage"]["files_read"]


def test_pom_fields_ignore_parent_and_dependency_artifact_ids():
    text = ("<project><parent><artifactId>p</artifactId></parent><!-- <artifactId>c</artifactId> -->"
            "<artifactId>own</artifactId><packaging>war</packaging>"
            "<modules><module>a</module></modules>"
            "<dependencies><dependency><artifactId>d</artifactId></dependency></dependencies>"
            "</project>")
    assert stackmap._pom_fields(text) == ("own", "war", [("a", 1)])
    assert stackmap._pom_fields("<project><parent><artifactId>p</artifactId></parent></project>")[0] is None


def test_gradle_settings_reads_root_name_and_includes():
    text = "rootProject.name = 'r'\ninclude 'a', ':b:c'\n// include 'x'\nincludeBuild('y')\n"
    assert stackmap._gradle_settings(text) == ("r", [("a", 2), (":b:c", 2)])


def test_dotnet_projects_are_components_and_sln_lists_them(tmp_path):
    """GRPH-2196: each *.csproj is a component citing itself; ProjectReference is an edge."""
    repo = tmp_path / "dotnet"
    shutil.copytree(Path(__file__).parent / "fixtures" / "dotnet", repo)
    _commit(repo)
    record, _, _line = stackmap.build_record(repo)
    app = _node(record, "components", "App")
    assert app["provenance"] == {"file": "App/App.csproj", "rule": "manifest", "line": 1}
    lib = _node(record, "components", "Acme.Lib")
    assert lib["provenance"]["file"] == "Lib/Acme.Lib.csproj"
    internal = [e for e in record["edges"] if e["protocol"] == "internal"]
    assert [(e["from"], e["to"]) for e in internal] == [("App", "Acme.Lib")]
    assert internal[0]["provenance"]["file"] == "App/App.csproj"
    files_read = record["coverage"]["files_read"]
    assert {"Acme.sln", "App/App.csproj", "Lib/Acme.Lib.csproj"} <= set(files_read)
    assert not record["coverage"]["unread"]


def test_sln_declares_projects_without_a_project_file_read(tmp_path):
    repo = tmp_path / "sln"
    repo.mkdir()
    (repo / "X.sln").write_text(
        'Project("{FAE04EC0-301F-11D3-BF4B-00C04F79EFBC}") = "Svc", "src\\Svc\\Svc.csproj", "{1}"\n')
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    node = _node(record, "components", "Svc")
    assert node["dir"] == "src/Svc"
    assert node["provenance"]["file"] == "X.sln"


def test_kubernetes_and_helm_fixture_maps_infra_and_chart(tmp_path):
    """GRPH-2197: Deployment, Service, Ingress are infra nodes; a chart is a component."""
    repo = tmp_path / "k8s"
    shutil.copytree(Path(__file__).parent / "fixtures" / "k8s", repo)
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    dep = _node(record, "infrastructure", "deployment-api")
    assert dep["provenance"] == {"file": "manifests/app.yaml", "rule": "k8s.deployment", "line": 2}
    svc = _node(record, "infrastructure", "service-api")
    assert svc["provenance"]["file"] == "manifests/app.yaml" and svc["provenance"]["line"] == 13
    ing = _node(record, "infrastructure", "ingress-web")
    assert ing["provenance"]["line"] == 21
    assert any(e["from"] == "ingress-web" and e["to"] == "service-api" for e in record["edges"])
    chart = _node(record, "components", "shop")
    assert chart["provenance"] == {"file": "chart/Chart.yaml", "rule": "helm.chart", "line": 2}
    # The unrendered template is not read as a manifest.
    assert not [n for n in record["infrastructure"] if "Release" in n["label"]]
    files_read = record["coverage"]["files_read"]
    assert {"manifests/app.yaml", "chart/Chart.yaml", "chart/values.yaml"} <= set(files_read)
    assert not record["coverage"]["unread"]


def test_terraform_fixture_maps_databases_queues_and_buckets(tmp_path):
    """GRPH-2198: Terraform resources become infra nodes by type, each citing file and line."""
    repo = tmp_path / "tf"
    shutil.copytree(Path(__file__).parent / "fixtures" / "terraform", repo)
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    db = _node(record, "infrastructure", "aws_db_instance-orders")
    assert db["kind"] == "database"
    assert db["provenance"] == {"file": "main.tf", "rule": "terraform.aws_db_instance", "line": 1}
    bucket = _node(record, "infrastructure", "aws_s3_bucket-uploads")
    assert bucket["kind"] == "bucket" and bucket["provenance"]["line"] == 5
    queue = _node(record, "infrastructure", "aws_sqs_queue-jobs")
    assert queue["kind"] == "queue"
    assert queue["provenance"]["file"] == "modules/queue/queue.tf"
    assert not [n for n in record["infrastructure"] if n["label"] == "ignored"]
    comp = _node(record, "components", "queue")
    assert comp["dir"] == "modules/queue"
    assert comp["provenance"]["rule"] == "terraform.module"
    assert not record["coverage"]["unread"]


def test_uv_workspace_members_are_components_and_cite_their_files(tmp_path):
    """GRPH-2200: workspace membership decides the components and each cites its rule."""
    repo = tmp_path / "uvws"
    shutil.copytree(Path(__file__).parent / "fixtures" / "uv-workspace", repo)
    _commit(repo)
    record, _, coverage = stackmap.build_record(repo)
    by_dir = {node["dir"]: node for node in record["components"]}
    for directory, name in (("packages/core", "acme-core"), ("packages/api", "acme-api"),
                            ("tools/cli", "acme-cli")):
        assert by_dir[directory]["id"] == name
        assert by_dir[directory]["provenance"] == {
            "file": f"{directory}/pyproject.toml", "rule": "uv.workspace", "line": 2}
    # `exclude = ["packages/legacy"]` keeps that package off the map.
    assert "packages/legacy" not in by_dir
    assert "acme-legacy" not in {node["id"] for node in record["components"]}
    assert "packages/legacy/pyproject.toml" in record["coverage"]["produced_nothing"]
    # A pyproject the globs neither include nor exclude is a standalone project.
    assert by_dir["scripts"]["provenance"]["rule"] == "manifest"
    assert set(by_dir) == {"packages/core", "packages/api", "tools/cli", "scripts"}
    assert _node(record, "infrastructure", "cache")["provenance"]["file"] == "compose.yml"
    assert "pyproject.toml" in record["coverage"]["files_read"]
    assert "pyproject.toml" not in record["coverage"]["produced_nothing"]
    assert "pyproject.toml" not in coverage


def test_uv_workspace_without_members_declares_nothing():
    assert stackmap._uv_workspace("[project]\nname = 'x'\n") is None
    assert stackmap._uv_workspace(
        '[tool.uv.workspace]\nmembers = ["a/*"]\nexclude = ["a/b"]\n') == (["a/*"], ["a/b"])


def test_procfile_and_serverless_fixture_maps_components(tmp_path):
    """GRPH-2199: each Procfile process type and serverless function is a component."""
    repo = tmp_path / "procfile"
    shutil.copytree(Path(__file__).parent / "fixtures" / "procfile", repo)
    _commit(repo)
    record, _, _ = stackmap.build_record(repo)
    web = _node(record, "components", "web")
    assert web["provenance"] == {"file": "Procfile", "rule": "procfile.process", "line": 1}
    assert _node(record, "components", "worker")["provenance"]["line"] == 2
    assert _node(record, "components", "release")["provenance"]["line"] == 3
    hello = _node(record, "components", "hello")
    assert hello["provenance"] == {"file": "api/serverless.yml",
                                   "rule": "serverless.function", "line": 7}
    assert _node(record, "components", "cleanup")["provenance"]["line"] == 9
    aws = _node(record, "infrastructure", "provider-aws")
    assert aws["provenance"] == {"file": "api/serverless.yml",
                                 "rule": "serverless.provider", "line": 3}
    assert {"Procfile", "api/serverless.yml"} <= set(record["coverage"]["files_read"])
    assert not record["coverage"]["unread"]


def test_env_example_variants_are_read_and_cite_their_file(tmp_path):
    """GRPH-2201: a staging/local example variant contributes names like .env.example."""
    repo = tmp_path / "repo"
    shutil.copytree(Path(__file__).parent / "fixtures" / "env-variants", repo)
    _commit(repo)
    record, _warnings, _line = stackmap.build_record(repo)
    assert {c["dir"] for c in record["components"]} == {"api", "web"}
    files = set(record["coverage"]["files_read"])
    assert {"api/.env.example", "api/.env.staging.example",
            "web/.env.example.local"} <= files
    assert not record["coverage"]["unread"]
    cited = {e["provenance"]["file"] for e in record["external"]}
    cited |= {e["provenance"]["file"] for e in record["edges"]}
    assert {"api/.env.example", "api/.env.staging.example",
            "web/.env.example.local"} <= cited
    assert {"openai", "anthropic", "sendgrid"} <= {n["id"] for n in record["external"]}


# ---- GRPH-3457: a spec's accepted commit is checked in the repository ----

def test_check_commit_reports_verified_not_found_and_not_on_default(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.txt").write_text("a")
    on_main = _commit(repo)
    _git(repo, "checkout", "-b", "side")
    (repo / "b.txt").write_text("b")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "side")
    off_main = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert stackmap.check_commit(repo, on_main, "main") == ("verified", "")
    assert stackmap.check_commit(repo, off_main, "main")[0] == "not_on_default"
    assert stackmap.check_commit(repo, "0" * 40, "main")[0] == "not_found"
    assert stackmap.check_commit(repo, "--output=x", "main")[0] == "not_found"
    assert stackmap.check_commit(repo, "", "main")[0] == "not_found"


def test_verify_spec_commits_posts_each_result_and_needs_a_default_branch(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.txt").write_text("a")
    good = _commit(repo)
    calls = []

    class FakeClient:
        def __init__(self, url, api_key=None):
            pass

        def call(self, method, path, body=None, **kw):
            calls.append((method, path, body))
            if method == "GET":
                return {"specs": [
                    {"slug": "auth-flow", "spec_version": "1.0", "commit": good},
                    {"slug": "made-up", "spec_version": "2.0", "commit": "f" * 40},
                    {"slug": "no-commit", "spec_version": "1.0", "commit": ""}]}
            return {}

    monkeypatch.setattr("gban.client.Client", FakeClient)
    # No origin and no origin/main: not a verdict on any commit.
    with pytest.raises(stackmap.MapError):
        stackmap.verify_spec_commits("http://x", "k", "p", repo)
    _git(repo, "update-ref", "refs/remotes/origin/main", good)
    calls.clear()
    got = stackmap.verify_spec_commits("http://x", "k", "p", repo)
    assert [(g["slug"], g["result"]) for g in got] == [
        ("auth-flow", "verified"), ("made-up", "not_found")]
    posts = [c for c in calls if c[0] == "POST"]
    assert [p[2]["result"] for p in posts] == ["verified", "not_found"]
    assert all(p[1] == "/api/specs/commit-check" for p in posts)
