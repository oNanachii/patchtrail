"""Paid scoring and single-operator dispatch registration for frozen real-bug plans."""
from dataclasses import fields
import json
import os
from pathlib import Path

from patchtrail.sandbox import CheckResult
from scripts.benchmark_quixbugs import summarize


def claim_once(plan_id, directory):
    # Private, per-OS-user state, independent of the path of a copied plan or data run.
    root = Path.home() / '.local/state/patchtrail/real-bugs-paid'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(root / (plan_id + '.json'), 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as marker:
        json.dump({'plan_sha256': plan_id, 'private_data_directory': str(directory.resolve())}, marker)
        marker.flush()
        os.fsync(marker.fileno())
    dir_fd = os.open(root, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def classify(row, frozen):
    row['runtime_status'] = row['status']
    if row['status'] != 'succeeded':
        return row
    raw = row['verification'] if row['method'] == 'baseline' else row['run']['result']
    result = CheckResult(**{field.name: raw[field.name] for field in fields(CheckResult)})
    expected = frozen['after']
    if (not result.passed or result.tests_run != expected['tests']
            or result.completion_report['skipped'] != expected['skipped']):
        row.update(status='failed', failure_category='changed_test_suite')
    return row


def summarize_paid(record):
    result = summarize(record)
    cases = record['cases']
    for method in ('baseline', 'agent'):
        attempts = [case[method] for case in cases if method in case]
        summary = result[method]
        summary['dispatched_tasks'] = sum(row['model_calls'] > 0 for row in attempts)
        summary['zero_dispatch_tasks'] = len(attempts) - summary['dispatched_tasks']
        summary['unknown_tasks'] = sum(row['unknown_calls'] > 0 for row in attempts)
        summary['cost_per_frozen_task_yuan'] = summary['total_tariff_yuan'] / len(cases) if cases else None
    paired = [case for case in cases if all(
        method in case and case[method]['model_calls'] > 0 and case[method]['unknown_calls'] == 0
        for method in ('baseline', 'agent'))]
    result['paired'] = summarize({'cases': paired})['paired']
    result['paired']['incomplete_or_unrun'] = len(cases) - len(paired)
    return result
