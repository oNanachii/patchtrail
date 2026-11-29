"""Bounded archive inputs, wheel-only builds, per-node admission and paginated source reads."""
import gzip
import io
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import tarfile
import unittest
from unittest.mock import patch
from urllib.request import Request

from patchtrail.pytest_contract import PytestContract
from patchtrail.workspace import MAX_FILE_BYTES, MAX_READ_CHARACTERS, WorkspaceError, read_file
from scripts import dependency_repo_inputs as inputs
from scripts import dependency_repos as runs


class ArchiveTests(unittest.TestCase):
    repo, rev = "org/example", "a" * 40

    def archive(self, entries):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as tar:
            for path, content in entries:
                meta = tarfile.TarInfo(f"example-{self.rev}/" + path)
                if content is None:
                    meta.type, meta.linkname = tarfile.SYMTYPE, "code.py"
                else:
                    meta.size = len(content)
                tar.addfile(meta, io.BytesIO(content) if content is not None else None)
        return stream.getvalue()

    def test_exact_selected_bytes_and_exclusion_of_unselected_unsafe_entries(self):
        entries = [("code.py", b"score = 2\n")]
        self.assertEqual(inputs.archive_files(self.archive(entries), self.repo, self.rev, ["code.py"]),
                         dict(entries))
        for extra in [("outside", None), ("../traversal", b""), ("code.py", b"duplicate"),
                      ("too-large", b"x" * (MAX_FILE_BYTES + 1))]:
            with self.subTest(extra=extra[0]), self.assertRaises(ValueError):
                inputs.archive_files(self.archive(entries + [extra]), self.repo, self.rev, ["code.py"])
        with self.assertRaises(ValueError):
            inputs.archive_files(gzip.compress(b"x" * 3_500_000), self.repo, self.rev, [])
        with self.assertRaises(ValueError):
            inputs.archive_files(self.archive(entries), self.repo, "b" * 40, ["code.py"])

    def test_downloader_rejects_off_host_redirect_and_rechecks_cached_content(self):
        fixed = "https://codeload.github.com/org/example/tar.gz/" + self.rev
        with self.assertRaises(ValueError):
            inputs.FixedArchiveRedirect().redirect_request(Request(fixed), None, 302, "", {}, "https://example.invalid/")
        data = self.archive([("code.py", b"pass")])
        pin = {"commit": self.rev, "sha256": inputs.sha(data)}
        with TemporaryDirectory() as temp:
            cache = Path(temp).resolve()
            root = cache / "archives"
            root.mkdir()
            (root / (pin["sha256"] + ".tgz")).write_bytes(b"partial")
            class Reply(io.BytesIO):
                def geturl(self):
                    return fixed
            with patch.object(inputs, "build_opener") as opener:
                opener.return_value.open.return_value = Reply(data)
                self.assertEqual(inputs.get_archive(cache, self.repo, pin, ["code.py"]), {"code.py": b"pass"})
                inputs.get_archive(cache, self.repo, pin, ["code.py"])
                self.assertEqual(opener.return_value.open.call_count, 1)

    def test_pinned_wheel_cache_key_includes_base_lock_and_recipe(self):
        with TemporaryDirectory() as d:
            root = Path(d).resolve()
            reg = root / "registry"
            reg.mkdir()
            recipe = (inputs.REGISTRY / "Containerfile").read_bytes()
            (reg / "Containerfile").write_bytes(recipe)
            lock = reg / "example.lock"
            base = "a" * 64
            with (patch.object(inputs, "REGISTRY", reg), patch.object(inputs, "image_id", return_value="b" * 64),
                  patch.object(inputs.subprocess, "run") as run):
                run.return_value.returncode = 0
                lock.write_text("example==1.0 --hash=sha256:" + "1" * 64 + "\n")
                first = inputs.wheel_image("example", base, root / "cache")
                self.assertEqual(first, inputs.wheel_image("example", base, root / "cache"))
                builds = [c for c in run.call_args_list if c.args[0][1] == "build"]
                self.assertEqual(len(builds), 1)
                lock.write_text("example==1.1 --hash=sha256:" + "2" * 64 + "\n")
                second = inputs.wheel_image("example", base, root / "cache")
                self.assertNotEqual(first["build_key"], second["build_key"])
                lock.write_text("example @ https://example.invalid/archive.tgz\n")
                with self.assertRaises(ValueError):
                    inputs.wheel_image("example", base, root / "cache")


class ContractAndPagingTests(unittest.TestCase):
    def test_checks_exact_failure_identities_not_only_equal_totals(self):
        red, green = "tests/a.py::test_r", "tests/a.py::test_g"
        contract = PytestContract((red,), (green,))
        for state, repaired, expected in [
            ({red: "failed", green: "passed"}, False, True),
            ({red: "passed", green: "failed"}, False, False),
            ({red: "passed", green: "passed"}, True, True),
            ({red: "passed", green: "skipped"}, True, False),
        ]:
            check = SimpleNamespace(complete=True, tests_run=2, passed=repaired,
                                    completion_report={"skipped": 0, "node_outcomes": state},
                                    test_outcomes=[{"name": n, "state": v} for n, v in state.items()])
            self.assertEqual(contract.matches(check, repaired=repaired), expected)
            check.test_outcomes.reverse()
            self.assertEqual(contract.matches(check, repaired=repaired), expected)
            check.test_outcomes.pop()
            self.assertFalse(contract.matches(check, repaired=repaired))
        with self.assertRaises(ValueError):
            PytestContract((red,), (red,))

    def test_continue_large_single_line_and_start_after_first_two_hundred(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            long_line = "甲" * (MAX_READ_CHARACTERS + 137)
            (root / "large.py").write_text("short\n" * 240 + long_line + "\nlast\n")
            first = read_file(root, "large.py", start=241)
            self.assertTrue(first["truncated"])
            self.assertEqual(first["end"], 241)
            second = read_file(root, "large.py", **first["next_read"])
            self.assertEqual(first["text"][5:] + second["text"].splitlines()[0][5:], long_line)
            self.assertEqual(second["text"].splitlines()[-1], "242: last")
            self.assertIsNone(second["next_read"])
            with self.assertRaises(WorkspaceError):
                read_file(root, "large.py", start=240, column_offset=10000)

    def test_paid_requires_exact_approved_plan_and_cap_before_source_or_model_access(self):
        with TemporaryDirectory() as d:
            root = Path(d).resolve()
            plan = {"cases": [], "environment": runs.environment()}
            plan["plan_sha256"] = runs.fingerprint(plan)
            (root / "plan.json").write_text(json.dumps(plan))
            with (patch.object(runs, "prepare") as prepare, patch.object(runs, "Meter") as meter,
                  patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit)):
                runs.main(["run", "--data-dir", str(root / "run"), "--cache-dir", str(root / "cache"),
                           "--pytest-image", "local", "--plan", str(root / "plan.json"),
                           "--approve-plan-sha256", "0" * 64, "--cap-yuan", "2"])
            prepare.assert_not_called()
            meter.assert_not_called()
            self.assertFalse((root / "run").exists())
