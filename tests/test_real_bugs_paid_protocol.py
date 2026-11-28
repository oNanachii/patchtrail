from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts.benchmark_real_bugs_paid import claim_once, classify, summarize_paid
from test_pytest_subtests import subtest_check


class PaidProtocolTests(TestCase):
    def test_single_claim_across_private_run_directories(self):
        with TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            first = Path(tmp) / 'first-copy' / 'private-run'
            second = Path(tmp) / 'second-copy' / 'different-private-run'
            claim_once('f' * 64, first)
            with self.assertRaises(FileExistsError):
                claim_once('f' * 64, second)

    def test_number_of_tests_and_skips_are_frozen_effectiveness_constraints(self):
        for method in ('baseline', 'agent'):
            for expected, outcome in (({'tests': 1, 'skipped': 0}, 'succeeded'),
                                      ({'tests': 2, 'skipped': 0}, 'failed'),
                                      ({'tests': 1, 'skipped': 1}, 'failed')):
                raw = subtest_check(all_pass=True).to_dict()
                row = {'status': 'succeeded', 'method': method}
                if method == 'agent':
                    row['run'] = {'result': raw}
                else:
                    row['verification'] = raw
                classify(row, {'after': expected})
                self.assertEqual(row['runtime_status'], 'succeeded')
                self.assertEqual(row['status'], outcome)
                if outcome == 'failed':
                    self.assertEqual(row['failure_category'], 'changed_test_suite')

    def test_unknown_and_zero_dispatch_are_not_decided_pairs(self):
        ok = {'status': 'succeeded', 'model_calls': 1, 'unknown_calls': 0,
              'usage': {}, 'tariff_yuan': 0.03, 'elapsed_seconds': 1, 'failure_category': None}
        zero = dict(ok, status='failed', model_calls=0, tariff_yuan=0, failure_category='cost_cap')
        unknown = dict(ok, status='failed', unknown_calls=1, tariff_yuan=0, failure_category='unknown_model_outcome')
        cases = [{'eligible': True, 'baseline': ok, 'agent': agent} for agent in (ok, zero, unknown)]
        result = summarize_paid({'cases': cases})
        self.assertEqual(result['paired']['tasks'], 1)
        self.assertEqual(result['paired']['incomplete_or_unrun'], 2)
        self.assertEqual(result['agent']['repair_rate'], 1/3)
        self.assertEqual(result['agent']['unknown_tasks'], 1)
        self.assertEqual(result['agent']['zero_dispatch_tasks'], 1)
        self.assertEqual(result['agent']['cost_per_frozen_task_yuan'], 0.01)
