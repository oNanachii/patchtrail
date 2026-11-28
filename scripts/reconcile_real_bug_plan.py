"""Re-freeze disjoint cohorts by replaying their original, tree-bound OCI receipts."""
import argparse
from contextlib import closing
from dataclasses import fields
import json
from pathlib import Path
import sqlite3
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from patchtrail.api import create_app
from patchtrail.check_profiles import build_check_command
from patchtrail.config import Settings
from patchtrail.sandbox import CheckResult
from patchtrail.service import RunService
from patchtrail.workspace import tree_hash
from scripts import benchmark_real_bugs as benchmark
from scripts.benchmark_real_bugs_data import prepare_dataset
from scripts.check_real_bug_controls import read, verify as verify_original


class ReceiptReplay:
    """Only return a saved result for the exact previously verified workspace and command."""

    def __init__(self, command, results):
        self.command = command
        self.results = results

    def available(self):
        return True

    def run(self, workspace, command, run_id):
        key = tree_hash(workspace)
        if command != self.command or key not in self.results:
            raise ValueError('No original OCI receipt for this test command and workspace digest')
        raw = self.results.pop(key)
        result = CheckResult(**{field.name: raw[field.name] for field in fields(CheckResult)})
        if result.to_dict() != raw:
            raise ValueError('Original captured output and completion footer no longer yield the saved verdict')
        return result


def load_receipts(data_dir, cases):
    collected = {}
    database = data_dir / 'runtime/runs.sqlite3'
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        for case in cases:
            if 'before' not in case:
                continue
            task_id = case['task_id']
            folder = data_dir / 'controls' / task_id
            original = read(folder / 'preflight.json')
            if original['task_id'] != task_id or original['source_hash'] != case['source_hash']:
                raise ValueError('Preflight identity drift')
            results = {original['source_hash']: original['check']}
            if 'after' in case:
                verification = read(folder / 'verification.json')
                rows = conn.execute('SELECT events.payload, runs.result FROM events JOIN runs ON '
                                    'runs.id=events.run_id WHERE runs.task_id=? AND events.kind=?',
                                    (task_id, 'verification_started')).fetchall()
                if len(rows) != 1:
                    raise ValueError('Missing or ambiguous executed reference workspace')
                started, actual = map(json.loads, rows[0])
                if (started['proposal_digest'] != verification['approval']['proposal_digest']
                        or verification['result'] != actual):
                    raise ValueError('Reference repair differs from the recorded SQLite verification')
                results[started['workspace_hash']] = actual
            manifest = read(data_dir / 'real-bugs/candidates' / case['name'] / 'manifest.json')
            command = build_check_command(manifest['check_profile'], manifest['test_paths'])
            collected[task_id] = ReceiptReplay(command, results)
    return collected


def reconcile(inputs, directory, cache_dir):
    original = {}
    runners = {}
    provenance = []
    frozen_environment = None
    for path, data_dir in inputs:
        cohort = read(path)
        verify_original(cohort, data_dir)
        env = cohort['environment']
        if frozen_environment:
            for name in ('image', 'model', 'limits', 'runtime_sha256', 'container_binary'):
                if frozen_environment[name] != env[name]:
                    raise ValueError('Cohorts use different runtime controls: ' + name)
        frozen_environment = env
        rows = {row['name']: row for row in cohort['cases']}
        if rows.keys() & original.keys():
            raise ValueError('Overlapping cohorts')
        original.update(rows)
        runners.update(load_receipts(data_dir, cohort['cases']))
        provenance.append({'screening_plan_sha256': cohort['plan_sha256'],
                           'candidate_manifest_sha256': env['candidate_manifest_sha256'],
                           'screening_scripts_sha256': env['scripts_sha256'], 'candidates': len(rows)})
    if not frozen_environment:
        raise ValueError('Supply at least one original cohort')
    settings = Settings(data_dir=directory / 'runtime', api_key='offline-reference-provider',
                        admin_token=uuid.uuid4().hex, model=frozen_environment['model'],
                        provider_kind='deepseek', compatible_api_key='', model_options={},
                        public_demo=False, pytest_image=frozen_environment['image'],
                        container_binary=frozen_environment['container_binary'])
    current = benchmark.environment(settings)
    if current['runtime_sha256'] != frozen_environment['runtime_sha256'] or current['limits'] != frozen_environment['limits']:
        raise ValueError('A changed product runtime requires fresh OCI controls')
    for source in provenance:
        for name in ('benchmark_real_bugs_data.py', 'benchmark_quixbugs.py', 'benchmark_meter.py'):
            if source['screening_scripts_sha256'][name] != current['scripts_sha256'][name]:
                raise ValueError('Changed upstream conversion, model input or pricing requires fresh controls')
    dataset = prepare_dataset(directory, cache_dir)
    with closing(RunService(settings, dispatch=False)) as service:
        service._runner_for = lambda task, remaining=None: runners[task.id]
        app = create_app(service, load_project_env=False)
        plan = benchmark.freeze(service, app, dataset, current)
    if any(runner.results for runner in runners.values()):
        raise ValueError('Some recorded checks were never consumed')
    if {case['name']: case for case in plan['cases']} != original:
        raise ValueError('Replayed cases differ from original decisions, approvals, checks, or estimates')
    plan.update(oci_evidence='Reconciliation of prior OCI executions; no new container or model calls',
                cohorts=provenance)
    plan.pop('plan_sha256')
    plan['plan_sha256'] = benchmark.fingerprint(plan)
    verify_original(plan, directory)
    return plan


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', nargs=2, type=Path, action='append', required=True,
                        metavar=('ORIGINAL_PLAN', 'PRIVATE_CONTROL_DIR'))
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--plan', type=Path, required=True)
    args = parser.parse_args()
    if args.data_dir.resolve().is_relative_to(benchmark.ROOT) or args.plan.exists():
        parser.error('Use a fresh private directory outside the checkout and a new plan path')
    args.data_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    plan = reconcile(args.cohort, args.data_dir, args.cache_dir)
    with args.plan.open('x') as output:
        json.dump(plan, output, ensure_ascii=False, indent=2)
        output.write('\n')
    print(json.dumps(benchmark.report(plan)))
