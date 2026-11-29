import base64
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest

from scripts.ci_repair.github import authorized_provider, claim, inputs, publish, qualified
from scripts.ci_repair.profiles import PROFILES, project_source, splice, validate_source_delta
from scripts.ci_repair.rehearse import LocalGit, git


REPO = "oNanachii/patchtrail"
PROFILE = PROFILES[REPO]
BASE = "class ResourcePool:\n    def active_runs(self):\n        return sum(self.counts)\n"
FAILED = BASE.replace("sum(self.counts)", "0")


def packet(identity):
    return {"repository": REPO, "failed_sha": identity["head_sha"], "path": PROFILE.path, "mode": "reference",
            "branch": identity["branch"], "ci_run_id": identity["ci_run_id"], "ci_attempt": identity["ci_attempt"],
            "run_id": "1"*32, "proposal_digest": "2"*64, "approved_version": 5,
            "baseline_failed": 1, "baseline_tests": 2, "verified_tests": 2, "model_calls": 0, "estimated_yuan": 0,
            "replacement_b64": base64.b64encode(BASE.encode()).decode(),
            "source_sha256": hashlib.sha256(FAILED.encode()).hexdigest(),
            "patched_sha256": hashlib.sha256(BASE.encode()).hexdigest()}


class GithubCIRepair(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.git = LocalGit(Path(tmp.name)/"repo", REPO, BASE, FAILED)
        self.event = self.git.event()
        self.identity = qualified(self.event, REPO)

    def test_reusable_workflow_explicitly_passes_only_the_scoped_environment_secret(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/ci-repair.yml").read_text()
        listener = (root / "deploy/github/patchtrail-repair.yml.template").read_text()
        name = "PATCHTRAIL_CI_DEEPSEEK_API_KEY"
        self.assertIn("    secrets:\n      " + name + ":\n", workflow)
        self.assertIn("    environment: patchtrail-ci-repair", workflow)
        self.assertIn("    secrets:\n      " + name + ": ${{ secrets." + name + " }}\n", listener)
        self.assertNotIn("secrets: inherit", listener)

    def test_other_owners_branches_events_jobs_and_workflows_are_not_eligible(self):
        for key, value in [("head_repository", {"full_name": "other/patchtrail"}), ("event", "pull_request"),
                           ("head_branch", "main"), ("head_branch", "patchtrail-proposal/test"),
                           ("actor", {"login": "other"}), ("triggering_actor", {"login": "other"}),
                           ("path", ".github/workflows/other.yml"), ("conclusion", "success")]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                event = deepcopy(self.event)
                event["workflow_run"][key] = value
                qualified(event, REPO)
        self.git.failed_steps = False
        with self.assertRaisesRegex(ValueError, "unit test step"):
            claim(self.git, self.identity)
        self.assertIsNone(self.git.api("GET", "git/ref/heads/"+self.identity["repair_branch"], missing=True))

    def test_paid_attempt_must_match_the_exact_approved_branch_and_head(self):
        approved = self.identity["branch"] + "@" + self.identity["head_sha"]
        authorized_provider(self.identity, "deepseek", approved)
        authorized_provider(self.identity, "reference", "")
        for ref in ("", "patchtrail-ci/other@" + self.identity["head_sha"], self.identity["branch"] + "@" + "f"*40):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "registered paid attempt"):
                authorized_provider(self.identity, "deepseek", ref)

    def test_retry_can_reconcile_single_draft_without_new_model_or_dispatch(self):
        self.assertTrue(claim(self.git, self.identity))
        self.assertFalse(claim(self.git, self.identity))
        self.assertEqual(inputs(self.git, self.identity), (FAILED, BASE))
        first = publish(self.git, self.identity, packet(self.identity), "reference")
        self.assertEqual(first, publish(self.git, self.identity, packet(self.identity), "reference"))
        self.assertTrue(self.git.pr["draft"])
        self.assertEqual(git(self.git.directory, "rev-parse", "main").decode().strip(), self.git.base)
        self.assertEqual(git(self.git.directory, "rev-parse", self.git.branch).decode().strip(), self.git.head)
        self.assertEqual(git(self.git.directory, "show", first["commit"]+":"+PROFILE.path).decode(), BASE)

    def test_mismatched_digest_mode_ci_attempt_or_test_verification_reject_publish(self):
        claim(self.git, self.identity)
        for field, value in [("failed_sha", "c"*40), ("patched_sha256", "b"*64), ("ci_attempt", 2),
                             ("verified_tests", 1), ("mode", "deepseek"), ("model_calls", 1)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                publish(self.git, self.identity, {**packet(self.identity), field: value}, "reference")
        self.assertIsNone(self.git.pr)

    def test_branch_change_aborts_and_any_outside_edit_is_rejected(self):
        claim(self.git, self.identity)
        git(self.git.directory, "update-ref", "refs/heads/"+self.git.branch, self.git.base)
        with self.assertRaisesRegex(ValueError, "moved"):
            publish(self.git, self.identity, packet(self.identity), "reference")
        for other in ["# outside\n"+FAILED, FAILED.replace("active_runs(self)", "active_runs(other)")]:
            with self.assertRaises(ValueError):
                validate_source_delta(other, BASE, PROFILE)
        with self.assertRaises(ValueError):
            splice(FAILED, project_source(BASE, PROFILE)+"\ndef extra(): pass\n", PROFILE)

    def test_existing_non_repair_file_prevents_a_claim(self):
        path = self.git.directory / "other.py"
        path.write_text("# unrelated change\n")
        git(self.git.directory, "add", "other.py")
        git(self.git.directory, "commit", "-qm", "unrelated")
        self.git.head = git(self.git.directory, "rev-parse", "HEAD").decode().strip()
        with self.assertRaisesRegex(ValueError, "only change"):
            claim(self.git, qualified(self.git.event(), REPO))
