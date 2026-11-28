"""Regression coverage for the pinned pytest 9 terminal/recorder contract."""
from dataclasses import replace
from unittest import TestCase

from patchtrail.sandbox import CheckResult


def subtest_check(*, all_pass=False, parent_failed=False):
    unsuccessful = 0 if all_pass else 2
    messages = '' if all_pass else (
        '=========================== short test summary info ============================\n'
        'SUBFAILED(x=1) test_ex.py::T::test_number - AssertionError\n'
        'SUBFAILED(x=3) test_ex.py::T::test_number - AssertionError\n')
    if all_pass:
        footer = '1 passed, 3 subtests passed'
    elif parent_failed:
        footer = '3 failed, 1 subtests passed'
    else:
        footer = '2 failed, 1 passed, 1 subtests passed'
    sub = {'failed': unsuccessful, 'passed': 3 - unsuccessful,
           'nested_only_parents': 0 if all_pass or parent_failed else 1}
    code = int(not all_pass)
    report = {'status': 'complete', 'schema_version': 1, 'framework': 'pytest',
              'framework_returned': True, 'session_finished': True, 'valid': True,
              'exit_code': code, 'passed': all_pass, 'tests': 1, 'failed': code,
              'skipped': 0, 'subtests': sub, 'collected': 1, 'reported_nodes': 1}
    return CheckResult(code, f'collected 1 item\ntest_ex.py::T::test_number PASSED [100%]\nSUBFAILED(x=1) [100%]\n{messages}==== {footer} in 0.1s ====\n',
                       1, False, False, 'podman', 'pytest', report)


class SubtestResults(TestCase):
    def test_complete_fail_counts_parent_just_once(self):
        for parent_failed in (False, True):
            with self.subTest(parent_failed=parent_failed):
                result = subtest_check(parent_failed=parent_failed)
                self.assertTrue(result.complete)
                self.assertFalse(result.passed)
                self.assertEqual(result.tests_run, 1)
                self.assertEqual(result.completion_report['failed'], 1)
                self.assertEqual(result.test_outcomes, [{'name': 'test_ex.py::T::test_number', 'state': 'failed'}])

    def test_passing_subtests_do_not_inflate_test_count(self):
        result = subtest_check(all_pass=True)
        self.assertTrue(result.passed)
        self.assertEqual(result.tests_run, 1)

    def test_ambiguous_counts_do_not_confirm(self):
        result = subtest_check()
        sub = result.completion_report['subtests']
        for change in ({'failed': 1}, {'passed': 0}, {'nested_only_parents': 2}):
            report = dict(result.completion_report, subtests={**sub, **change})
            self.assertFalse(replace(result, completion_report=report).complete)
        self.assertFalse(replace(result, output=result.output.replace('collected 1 item', 'collected 2 items')).complete)
        self.assertFalse(replace(result, output=result.output.replace('SUBFAILED(x=1)', 'UNKNOWN(x=1)')).complete)
