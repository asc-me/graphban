"""Stamp the source commit into the package, so two builds at one version differ (GRPH-2916).

`uv build` makes the wheel from the sdist, which has no git: the sdist carries the stamp in
`src/gbfleet/`, and the wheel step finds no checkout and packs that file like any other.
A build from neither gets no stamp, and gbfleet then says its source commit is unrecorded.
"""

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class SourceCommitHook(BuildHookInterface):
    _scratch = ""

    def initialize(self, version, build_data):
        if version == "editable":
            return  # runs from the checkout, which is asked directly
        package = Path(self.root) / "src" / "gbfleet"
        spec = importlib.util.spec_from_file_location(
            "_gbfleet_source_commit", package / "source_commit.py")
        module = importlib.util.module_from_spec(spec)
        wrote, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:  # a `__pycache__` left here would be a change to the tree being asked about
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = wrote
        source = module.of_checkout(package)
        if not source.commit:
            return
        self._scratch = tempfile.mkdtemp(prefix="gbfleet-build-")
        stamp = Path(self._scratch) / module.STAMP
        # The same bytes from every platform: Windows would write CRLF by default.
        stamp.write_text(module.stamp_text(source), encoding="utf-8", newline="\n")
        inside = "src/gbfleet" if self.target_name == "sdist" else "gbfleet"
        build_data["force_include"][str(stamp)] = f"{inside}/{module.STAMP}"

    def finalize(self, version, build_data, artifact_path):
        if self._scratch:
            shutil.rmtree(self._scratch, ignore_errors=True)
