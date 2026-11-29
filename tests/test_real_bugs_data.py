"""Confirm the task fixture has the parent code, immutable new tests and no reference fix."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import benchmark_real_bugs_data as data


class PinnedConversionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "upstream"
        self.repo.mkdir()
        self.git("init", "--quiet")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "src").mkdir()
        (self.repo / "src/plus.py").write_text("VALUE = 1\n")
        (self.repo / "LICENSE").write_text("test fixture license\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_sum.py").write_text("assert True\n")
        self.git("add", ".")
        self.git("commit", "-qm", "parent")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "src/plus.py").write_text("VALUE = 2\n")
        (self.repo / "tests/test_sum.py").write_text("from plus import VALUE\nassert VALUE == 2\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fix")
        fix = self.git("rev-parse", "HEAD")
        self.row = dict(repository="fixture/plus", name="plus-unit", base_commit=base, fix_commit=fix)
        self.layout = dict(license="MIT", source=["src"], tests=["tests"], selectors=["tests"],
                           support=["LICENSE"], strip="src/", map={}, omit=[])
        self.catalog = self.root / "catalog.json"
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.git("clone", "--quiet", "--bare", str(self.repo), str(self.cache / "fixture--plus.git"))
        patch = mock.patch.object(data, "CATALOG", self.catalog)
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True).strip()

    def convert(self):
        self.catalog.write_text(json.dumps({"repositories": {"fixture/plus": self.layout},
                                            "candidates": [self.row]}))
        return data.prepare_dataset(self.root / "data", self.cache)

    def test_parent_test_overlay_and_reference_are_reproducible_and_separate(self):
        record = self.convert()["tasks"][0]
        self.assertEqual(self.convert()["tasks"], [record])
        workspace = Path(record["source_dir"])
        self.assertEqual(record["implementation_files"], ["plus.py"])
        self.assertEqual(record["manifest"]["editable_files"], ["plus.py"])
        self.assertEqual((workspace / "plus.py").read_text(), "VALUE = 1\n")
        self.assertEqual((workspace / "tests/test_sum.py").read_text(),
                         (self.repo / "tests/test_sum.py").read_text())
        reference = Path(record["gold_files"]["plus.py"])
        self.assertFalse(reference.is_relative_to(workspace))
        self.assertEqual(reference.read_text(), "VALUE = 2\n")
        self.assertEqual(set(record["files_sha256"]), {"LICENSE", "plus.py", "tests/test_sum.py"})

    def test_invalid_parent_breaks_the_freeze(self):
        self.row["base_commit"] = self.row["fix_commit"]
        with self.assertRaisesRegex(ValueError, "single-parent"):
            self.convert()

    def test_oversized_upstream_test_is_excluded_instead_of_trimmed(self):
        with mock.patch.object(data, "MAX_FILE_BYTES", 25):
            result = self.convert()
        self.assertEqual(result["tasks"], [])
        self.assertIn("tests/test_sum.py", result["skipped"][0]["reason"])
