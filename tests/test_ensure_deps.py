"""Latin-1 SDK sources are rewritten before the start script imports them."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


def _load_ensure_deps():
    path = Path(__file__).resolve().parents[1] / "packaging" / "ensure_deps.py"
    spec = importlib.util.spec_from_file_location("ensure_deps", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


ensure_deps = _load_ensure_deps()


class RewriteLatin1SourcesTests(unittest.TestCase):
    def test_latin1_comment_becomes_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "lib" / "websockets_testV2.py"
            source.parent.mkdir()
            source.write_bytes("comment = 'échec'\n".encode("latin-1"))
            cache = source.parent / "__pycache__"
            cache.mkdir()
            stale = cache / "websockets_testV2.cpython-314.pyc"
            stale.write_bytes(b"stale")

            rewritten = ensure_deps.rewrite_latin1_sources(root)

            self.assertEqual(rewritten, [source])
            self.assertEqual(source.read_text(encoding="utf-8"), "comment = 'échec'\n")
            self.assertFalse(stale.exists())
            compile(source.read_text(encoding="utf-8"), str(source), "exec")

    def test_valid_utf8_is_left_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "ok.py"
            original = "# déjà utf-8\n".encode("utf-8")
            source.write_bytes(original)

            rewritten = ensure_deps.rewrite_latin1_sources(root)

            self.assertEqual(rewritten, [])
            self.assertEqual(source.read_bytes(), original)

    def test_missing_directory_is_a_no_op(self):
        self.assertEqual(ensure_deps.rewrite_latin1_sources(Path("does-not-exist")), [])


class GitPinTests(unittest.TestCase):
    PIN = (
        "dwarf_python_api @ git+https://github.com/stevejcl/dwarf_python_api"
        "@6aef1509909beb75469bcd8dc2363865e974865e"
    )

    def test_git_pin_reads_the_commit(self):
        self.assertEqual(
            ensure_deps.git_commit_pin(self.PIN),
            "6aef1509909beb75469bcd8dc2363865e974865e",
        )
        self.assertEqual(ensure_deps.git_commit_pin("PySide6>=6.8,<7"), "")

    def test_matching_commit_needs_no_install(self):
        commit = "6aef1509909beb75469bcd8dc2363865e974865e"
        self.assertEqual(ensure_deps.vcs_pin_gap(self.PIN, commit), "")

    def test_old_commit_asks_for_the_pin(self):
        gap = ensure_deps.vcs_pin_gap(self.PIN, "b0717a12b34e693462c26b99e2273f3a328ed352")
        self.assertIn("dwarf_python_api", gap)
        self.assertIn("need 6aef1509909b", gap)

    def test_version_requirement_has_no_pin_gap(self):
        self.assertEqual(ensure_deps.vcs_pin_gap("protobuf>=7.35.1,<8", ""), "")


class PySideReleasePinTests(unittest.TestCase):
    def test_frozen_linux_build_stays_on_6_12_0(self):
        from packaging.requirements import Requirement
        from packaging.version import Version

        pins = [
            Requirement(raw)
            for raw in ensure_deps._declared_requirements()
            if Requirement(raw).name.lower() == "pyside6"
        ]
        self.assertEqual(len(pins), 1)
        spec = pins[0].specifier
        self.assertIn(Version("6.12.0"), spec)
        self.assertNotIn(Version("6.12.1"), spec)


if __name__ == "__main__":
    unittest.main()
