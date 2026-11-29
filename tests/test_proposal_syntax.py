"""Deterministic tool-loop and fail-closed compiler receipt tests."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from patchtrail.config import Settings
from patchtrail.sandbox import CheckResult, DockerRunner, SandboxUnavailable
from patchtrail.service import RunService
from patchtrail.tasks import get_task
from patchtrail.workspace import tree_hash
from test_service import FakeProvider, FakeRunner


class SyntaxFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.task = get_task("quantity-shortfall")
        self.runner = FakeRunner()
        self.issue = {
            "path": self.task.demo_path,
            "category": "SyntaxError",
            "line": 1,
            "detail": "unterminated string literal",
        }
        self.service = RunService(
            Settings(data_dir=Path(self.root.name), api_key="fake", public_demo=False),
            runner=self.runner,
            dispatch=False,
        )
        self.addCleanup(self.service.close)

    def diagnose(self, replacements):
        self.service.provider = FakeProvider(
            [
                [
                    (
                        "propose_patch",
                        {
                            "path": self.task.demo_path,
                            "content": content,
                            "explanation": "unit test",
                        },
                    )
                ]
                for content in replacements
            ]
        )
        row = self.service.create(self.task.id, "live", "syntax-check")
        self.service.diagnose(row["id"])
        return self.service.store.get_run(row["id"])

    def test_corrects_one_error_in_original_budget_then_only_approved_patch_runs(self):
        self.service.settings.max_calls = self.service.settings.max_steps = 2
        bad = 'value = "broken\n'
        with patch.object(
            self.runner, "check_python_syntax", side_effect=[[self.issue], []]
        ) as checker:
            row = self.diagnose([bad, self.task.demo_content])
        self.assertEqual(row["state"], "awaiting_approval")
        self.assertEqual(checker.call_count, 2)
        feedback = json.loads(self.service.provider.calls[-1][-1]["content"])
        self.assertEqual(feedback["error"], "python_syntax_error")
        self.assertEqual(feedback["files"], [self.issue])
        self.assertNotIn(bad, json.dumps(feedback))
        self.assertEqual(row["proposal"]["content"], self.task.demo_content)
        self.assertEqual(
            tree_hash(Path(self.root.name) / "workspaces" / row["id"]),
            tree_hash(self.task.source_dir),
        )
        # A pre-existing pending proposal remains approvable even if the compiler is now offline.
        with patch.object(
            self.runner, "check_python_syntax", side_effect=AssertionError("unexpected recheck")
        ):
            self.service.approve(row["id"], row["proposal"]["digest"], row["version"])
            self.service.verify(row["id"])
        self.assertEqual(self.service.store.get_run(row["id"])["state"], "succeeded")
        events = self.service.store.events(row["id"])
        rejected = [e["payload"]["files"] for e in events if e["kind"] == "tool_rejected"]
        self.assertEqual(rejected, [[self.issue]])

    def test_invalid_proposal_cannot_advance_or_extend_call_budget(self):
        self.service.settings.max_calls = 1
        with patch.object(self.runner, "check_python_syntax", return_value=[self.issue]):
            row = self.diagnose(["bad syntax"])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["stop_reason"], "budget_exhausted")
        self.assertIsNone(row["proposal"])
        self.assertEqual(len(self.service.provider.calls), 1)

    def test_unavailable_compiler_stops_without_resampling(self):
        with patch.object(
            self.runner, "check_python_syntax", side_effect=SandboxUnavailable("offline")
        ):
            row = self.diagnose([self.task.demo_content])
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["stop_reason"], "proposal_syntax_unconfirmed")
        self.assertIsNone(row["proposal"])
        self.assertEqual(len(self.service.provider.calls), 1)

    def test_no_python_replacement_does_not_claim_a_compiler_check(self):
        # The product importer currently only admits Python edits. Exercise the tool's
        # file-type routing without changing the import contract.
        candidate = {"path": "notes.txt", "digest": "test-digest"}
        with (
            patch("patchtrail.service.build_proposal", return_value=candidate),
            patch.object(
                self.runner,
                "check_python_syntax",
                side_effect=AssertionError("unexpected compiler request"),
            ),
        ):
            _, proposal = self.service._tool(
                "propose_patch",
                {"path": "notes.txt", "content": "text", "explanation": "correct notes"},
                self.task,
                self.task.source_dir,
                {"baseline_check": {"exit_code": 1, "tests_run": 1}},
                "unit-check",
            )
        self.assertEqual(proposal["digest"], candidate["digest"])


class CompilerReceiptTests(unittest.TestCase):
    def test_partial_wrong_or_unrecognized_compiler_receipt_is_infrastructure_failure(self):
        data = {
            "path": "a.py",
            "content": "pass\n",
            "new_sha256": hashlib.sha256(b"pass\n").hexdigest(),
        }
        valid = {"sha256": data["new_sha256"]}
        complete = CheckResult(
            0, "", 20, False, False, "podman", "syntax", {"status": "complete", "files": [valid]}
        )
        runner = DockerRunner()
        with patch.object(runner, "_run_container", return_value=complete):
            self.assertEqual(runner.check_python_syntax([data]), [])
        for bad in (
            replace(complete, timed_out=True),
            replace(complete, truncated=True),
            replace(complete, exit_code=1),
            replace(complete, completion_report={"status": "missing"}),
            replace(complete, completion_report={"status": "complete", "files": []}),
            replace(
                complete, completion_report={"status": "complete", "files": [{"sha256": "0" * 64}]}
            ),
            replace(
                complete,
                completion_report={
                    "status": "complete",
                    "files": [
                        dict(valid, error="SyntaxError", detail="untrusted raw text", line=1)
                    ],
                },
            ),
        ):
            with (
                self.subTest(receipt=bad),
                patch.object(runner, "_run_container", return_value=bad),
            ):
                with self.assertRaises(SandboxUnavailable):
                    runner.check_python_syntax([data])
        with patch.object(
            runner, "_run_container", side_effect=subprocess.TimeoutExpired("podman", 2)
        ):
            with self.assertRaises(SandboxUnavailable):
                runner.check_python_syntax([data])
