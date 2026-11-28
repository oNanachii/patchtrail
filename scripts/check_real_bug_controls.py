"""Reconcile the frozen plan against private original OCI receipts, offline."""
import argparse
from dataclasses import fields
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from patchtrail.sandbox import CheckResult
from patchtrail.workspace import tree_hash
from scripts.benchmark_real_bugs import fingerprint, verify_plan


def read(path):
    return json.loads(path.read_bytes())


def verify_output(raw, expected):
    # Re-derive the framework verdict from the captured output and the normal-return
    # footer, without trusting the derived booleans that were saved in the receipt.
    result = CheckResult(**{field.name: raw[field.name] for field in fields(CheckResult)})
    actual = {'tests': result.tests_run, 'complete': result.complete, 'passed': result.passed,
              'failed': result.completion_report['failed'], 'skipped': result.completion_report['skipped'],
              'output_sha256': hashlib.sha256(result.output.encode()).hexdigest(),
              'exit_code': result.exit_code, 'runner': result.runner, 'timed_out': result.timed_out,
              'truncated': result.truncated}
    if actual != expected:
        raise ValueError('Raw OCI result differs from frozen counts or output digest')


def verify(plan, data_dir):
    eligible = verify_plan(plan)
    seen = set()
    for case in eligible:
        task_id = case['task_id']
        if task_id in seen:
            raise ValueError('Reused imported task')
        seen.add(task_id)
        folder = data_dir / 'controls' / task_id
        receipt, verification = read(folder / 'preflight.json'), read(folder / 'verification.json')
        if (receipt['task_id'] != task_id or receipt['source_hash'] != case['source_hash']
                or not receipt['eligible'] or receipt['status'] != 'ready'
                or verification['approval'] != case['approval'] or verification['state'] != 'succeeded'
                or verification['stop_reason'] != 'verifier_passed'):
            raise ValueError('Inconsistent original control for ' + case['name'])
        original = data_dir / 'real-bugs/candidates' / case['name']
        if (tree_hash(original / 'source') != case['source_hash']
                or fingerprint(read(original / 'manifest.json')) != case['manifest_sha256']):
            raise ValueError('Original task source or import manifest changed')
        reference = original / 'reference'
        recomputed = {p.relative_to(reference).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in reference.rglob('*') if p.is_file()}
        if recomputed != case['reference_sha256']:
            raise ValueError('Pinned reference repair bytes changed')
        verify_output(receipt['check'], case['before'])
        verify_output(verification['result'], case['after'])
    return {'passed': True, 'plan_sha256': plan['plan_sha256'], 'verified_eligible_cases': len(seen),
            'verified_oci_results': len(seen) * 2, 'checked_reference_files':
                sum(len(c['reference_sha256']) for c in eligible), 'external_model_calls': 0}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(verify(read(args.plan), args.data_dir), indent=2))
