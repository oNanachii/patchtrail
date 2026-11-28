"""Replay synthetic paired records against the frozen cohort, order, and OCI receipts."""
from copy import deepcopy
import json
import unittest

from scripts.check_quixbugs_benchmark import verify
import test_real_bugs_benchmark as fixtures


class StrictPaidAudit(unittest.TestCase):
    def run_pair(self, cap):
        helper = fixtures.BenchmarkTests()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        self.plan = helper.plan()
        helper.plan = lambda: self.plan
        helper.run_pair(cap)
        self.path = helper.root / "paid/paired.json"
        self.record = json.loads(self.path.read_bytes())
        case = self.record["cases"][0]
        for method in ("agent", "baseline"):
            row = case.get(method)
            if row:
                row["runtime_status"] = row["status"]
            summary = self.record["summary"][method]
            count = summary["attempted_tasks"]
            summary.update(dispatched_tasks=int(bool(row and row["model_calls"])),
                           zero_dispatch_tasks=int(bool(row and not row["model_calls"])),
                           unknown_tasks=0, cost_per_frozen_task_yuan=summary["total_tariff_yuan"])
            self.assertEqual(count, summary["dispatched_tasks"] + summary["zero_dispatch_tasks"])
        self.record["summary"]["paired"]["incomplete_or_unrun"] = 1 - self.record["summary"]["paired"]["tasks"]
        return case

    def audit(self):
        self.path.write_text(json.dumps(self.record))
        return verify(self.path, frozen_cases=self.plan["cases"])

    def test_fixed_pair_and_swapped_order(self):
        case = self.run_pair(1)
        self.assertTrue(self.audit()["passed"])
        case["order"].reverse()
        self.assertIn("method order", str(self.audit()["errors"]))

    def test_changed_raw_verdict_and_removed_eligible_case_fail_audit(self):
        case = self.run_pair(0.00001)
        self.assertTrue(self.audit()["passed"])
        case["preflight"]["check"]["tests_run"] = 2
        self.assertIn("disagrees with raw output", str(self.audit()["errors"]))
        case["eligible"] = False
        self.assertIn("frozen eligible task excluded", str(self.audit()["errors"]))

    def test_same_counts_and_skips_are_required_even_when_runtime_passed(self):
        case = self.run_pair(1)
        verification = case["baseline"]["verification"]
        verification.update(output="collected 2 items\n==== 1 passed, 1 skipped in 0.1s ====\n", tests_run=2)
        verification["completion_report"].update(tests=2, skipped=1)
        self.assertIn("benchmark status", str(self.audit()["errors"]))
        case["baseline"].update(status="failed", failure_category="changed_test_suite")
        self.record["summary"]["baseline"].update(fixed_tasks=0, repair_rate=0, failures={"changed_test_suite": 1})
        self.record["summary"]["paired"].update(both_fixed=0, agent_only=1)
        audit = self.audit()
        self.assertTrue(audit["passed"], audit["errors"])

    def test_call_ledger_must_follow_alternating_method_order(self):
        case = self.run_pair(1)
        ledger_path = self.path.with_name("calls.json")
        ledger = json.loads(ledger_path.read_bytes())
        ledger["calls"].reverse()
        for index, call in enumerate(ledger["calls"], 1):
            call["index"] = index
            case[call["context"]["method"]]["call_indexes"] = [index]
        ledger_path.write_text(json.dumps(ledger))
        self.assertIn("do not follow", str(self.audit()["errors"]))

    def test_zero_dispatch_cannot_be_invented_as_a_model_failure(self):
        case = self.run_pair(0.00001)
        self.assertTrue(self.audit()["passed"])
        case["baseline"]["failure_category"] = "invalid_model_response"
        self.record["summary"]["baseline"]["failures"] = {"invalid_model_response": 1}
        self.assertIn("zero-dispatch outcome", str(self.audit()["errors"]))

    def test_missing_row_in_schedule_cannot_hide_later_execution(self):
        case = self.run_pair(1)
        del case["baseline"]
        self.record["state"] = "interrupted"
        self.assertIn("past a schedule gap", str(self.audit()["errors"]))

    def test_zero_dispatch_task_cannot_shrink_the_frozen_denominator(self):
        case = self.run_pair(0.00001)
        second = deepcopy(case)
        for field in ("order", "baseline"):
            second.pop(field, None)
        frozen = deepcopy(self.plan["cases"][0])
        frozen["name"] += "-z"
        second["name"] = frozen["name"]
        self.plan["cases"].append(frozen)
        self.record["cases"].append(second)
        self.assertIn("eligible_tasks", str(self.audit()["errors"]))
