"""scripts/area_links.py on small made-up trees (GRPH-3601)."""
import importlib.util
import pathlib

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "area_links.py"
spec = importlib.util.spec_from_file_location("area_links", SCRIPT)
al = importlib.util.module_from_spec(spec)
spec.loader.exec_module(al)


def tree(tmp_path, files: dict, lst: str = ""):
    svc = tmp_path / "app" / "services"
    svc.mkdir(parents=True)
    for name, body in files.items():
        (svc / f"{name}.py").write_text(body)
    lf = tmp_path / "area_links.txt"
    lf.write_text(lst)
    return ["--root", str(tmp_path / "app"), "--list", str(lf)], lf


def mod(area, body=""):
    return f'"""doc."""\n# area: {area}\n{body}'


def run(capsys, cmd, args):
    code = al.main([cmd, *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_clean_tree_passes(tmp_path, capsys):
    args, _ = tree(tmp_path, {"a": mod("core", "import app.services.b\n"), "b": mod("core")})
    assert run(capsys, "check", args)[0] == 0


def test_no_area_and_unknown_area(tmp_path, capsys):
    args, _ = tree(tmp_path, {"a": '"""doc."""\nx = 1\n', "b": mod("bogus")})
    code, _, err = run(capsys, "check", args)
    assert code == 1
    assert "a.py:2: no area" in err and "b.py:2: area 'bogus'" in err


def test_shared_must_be_listed(tmp_path, capsys):
    args, _ = tree(tmp_path, {"s": mod("shared")})
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "s.py:2" in err and "[shared]" in err
    args, _ = tree(tmp_path / "ok", {"s": mod("shared")}, "[shared]\ns | ids\n")
    assert run(capsys, "check", args)[0] == 0


import pytest


@pytest.mark.parametrize("body,line", [
    ("import app.services.b\n", 3),
    ("def f():\n    from app.services import b\n", 4),
    ("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from .b import X\n", 5),
])
def test_new_link_names_file_and_line(tmp_path, capsys, body, line):
    args, _ = tree(tmp_path, {"a": mod("core", body), "b": mod("fleet", "X = 1\n")})
    code, _, err = run(capsys, "check", args)
    assert code == 1
    assert f"a.py:{line}" in err and "a -> b" in err and "add the link" in err


def test_listed_link_passes_and_private_use_needs_listing(tmp_path, capsys):
    files = {"a": mod("core", "from app.services.b import _hidden\n"), "b": mod("fleet", "_hidden = 1\n")}
    args, lf = tree(tmp_path, files, "[links]\na -> b | needed\n")
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "a.py:3" in err and "private use" in err
    lf.write_text("[links]\na -> b | needed\n[private]\na -> b._hidden | needed\n")
    assert run(capsys, "check", args)[0] == 0


def test_private_attribute_use(tmp_path, capsys):
    files = {"a": mod("core", "from app.services import b\nb._x()\n"), "b": mod("fleet")}
    args, _ = tree(tmp_path, files, "[links]\na -> b | r\n")
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "a.py:4" in err and "a -> b._x" in err


def test_private_dotted_import_use(tmp_path, capsys):
    files = {"a": mod("core", "import app.services.b\napp.services.b._x()\n"), "b": mod("fleet")}
    args, _ = tree(tmp_path, files, "[links]\na -> b | needed\n")
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "a.py:4" in err and "a -> b._x" in err


def test_entry_without_reason(tmp_path, capsys):
    args, _ = tree(tmp_path, {"a": mod("core"), "b": mod("fleet")}, "[links]\na -> b\n")
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "area_links.txt:2" in err and "no reason" in err


def test_shared_module_using_another_area_fails_even_if_listed(tmp_path, capsys):
    files = {"s": mod("shared", "import app.services.a\n"), "a": mod("core")}
    args, _ = tree(tmp_path, files, "[shared]\ns | ids\n[links]\ns -> a | listed\n")
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "s.py:3" in err and "shared module" in err


@pytest.mark.parametrize("body", [
    "import importlib\nimportlib.import_module('x')\n",
    "__import__('x')\n",
])
def test_loading_by_name_fails(tmp_path, capsys, body):
    args, _ = tree(tmp_path, {"a": mod("core", body)})
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "a.py:" in err and "by name" in err


def test_unreadable_file(tmp_path, capsys):
    args, _ = tree(tmp_path, {"a": "def (:\n"})
    code, _, err = run(capsys, "check", args)
    assert code == 1 and "a.py:1" in err and "cannot read or parse" in err


def test_unused_entry_warns_and_prune_removes_only_it(tmp_path, capsys):
    files = {"a": mod("core", "import app.services.b\n"), "b": mod("fleet"), "c": mod("rules")}
    lst = "[links]\na -> b | keep\na -> c | gone\n"
    args, lf = tree(tmp_path, files, lst)
    code, out, _ = run(capsys, "check", args)
    assert code == 0 and "unused [links] entry 'a -> c'" in out
    assert run(capsys, "prune", args)[0] == 0
    assert lf.read_text() == "[links]\na -> b | keep\n"
    assert run(capsys, "check", args)[2] == ""


def test_report_counts(tmp_path, capsys):
    files = {"a": mod("core", "import app.services.b\nimport app.services.c\n"),
             "b": mod("fleet"), "c": mod("fleet")}
    args, _ = tree(tmp_path, files)
    code, out, _ = run(capsys, "report", args)
    assert code == 0 and "core -> fleet: 2" in out
