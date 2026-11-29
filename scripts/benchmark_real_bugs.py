"""Screen ordinary upstream regressions and bind a paired run to its offline control."""
import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from patchtrail.api import create_app
from patchtrail.config import ROOT, Settings, runtime_code_hash
from patchtrail.providers import TOOL_SCHEMAS, initial_messages
from patchtrail.service import RunService
from patchtrail.workspace import WorkspaceError
from scripts.benchmark_meter import Meter, PEAK_RATES, estimate_request
from scripts.benchmark_quixbugs import (MeteredAgent, approve_http, baseline_payload, run_agent,
                                       run_baseline, save, utcnow)
from scripts.benchmark_real_bugs_paid import claim_once, classify, summarize_paid
from scripts.check_quixbugs_benchmark import verify as verify_paired

HERE = Path(__file__).resolve().parent
SCRIPTS = ('benchmark_real_bugs.py', 'benchmark_real_bugs_data.py', 'benchmark_quixbugs.py',
           'benchmark_meter.py', 'check_quixbugs_benchmark.py', 'benchmark_real_bugs_paid.py')
IDENTITY = ('name', 'repository', 'license', 'base_commit', 'fix_commit')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(',', ':')).encode())


def check_summary(check):
    completion = check.get('completion_report') or {}
    # No upstream code, captured stdout, data-directory paths or replacement contents in plan.
    return {'complete': check.get('complete', False), 'passed': check.get('passed', False),
            'exit_code': check.get('exit_code'), 'tests': check.get('tests_run', 0),
            'failed': completion.get('failed'), 'skipped': completion.get('skipped'),
            'runner': check.get('runner'), 'timed_out': check.get('timed_out', False),
            'truncated': check.get('truncated', False),
            'output_sha256': digest(check.get('output', '').encode())}


class ReferenceProvider:
    label = 'Offline upstream repair control'

    def __init__(self, replacements):
        self.replacements = replacements

    def complete(self, messages, task, call_number, remaining_seconds):
        if call_number != 1:
            raise ValueError('Reference control did not stop at its proposal')
        args = {'files': self.replacements, 'explanation': 'Pinned upstream reference repair.'}
        return {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'reference-control', 'type': 'function', 'function': {
                'name': 'propose_patch_bundle', 'arguments': json.dumps(args)}}]}, {}


def planning_estimate(task, receipt, settings, implementation_files):
    baseline = estimate_request(baseline_payload(task, receipt['check'], settings.model,
                                                 source_paths=implementation_files))
    messages = initial_messages(task) + [{'role': 'user', 'content':
        'Application baseline check: ' + json.dumps(receipt['check'])}]
    agent = estimate_request({'model': settings.model, 'messages': messages, 'tools': TOOL_SCHEMAS,
                              'max_tokens': settings.max_output_tokens})
    inputs = baseline['estimated_input_tokens'] + 8 * agent['estimated_input_tokens']
    peak = (inputs * float(PEAK_RATES['cache_miss']) + 5 * 512 * float(PEAK_RATES['output'])) / 1e6
    return {'assumed_calls': 5, 'maximum_calls': 1 + settings.max_calls,
            'baseline_request_bytes': baseline['request_utf8_bytes'],
            'agent_initial_chars': len(json.dumps(messages, ensure_ascii=False)),
            'largest_editable_bytes': max((task.source_dir / p).stat().st_size for p in task.editable_files),
            'estimated_input_tokens': inputs, 'assumed_output_tokens': 5 * 512,
            'estimated_peak_yuan': round(peak, 8),
            'baseline_reservation_yuan': baseline['reservation_peak_yuan']}


def register(service, entry):
    imported = service.catalog.import_project(Path(entry['source_dir']), entry['manifest'])
    return service.resolve_task(imported['id'])


def screen(service, app, entry):
    case = {key: entry[key] for key in IDENTITY}
    case['eligible'] = False
    try:
        task = register(service, entry)
    except (ValueError, WorkspaceError) as exc:
        return dict(case, reason='import_rejected', detail=str(exc))
    implementation = entry['implementation_files']
    if (not set(task.editable_files) <= set(implementation)
            or not set(implementation) <= set(entry['manifest']['files'])
            or implementation != sorted(set(implementation))):
        raise ValueError('Baseline must contain only registered implementation files, including the editors')
    case.update(task_id=task.id, title=task.title, source_hash=task.source_hash,
                implementation_files=implementation,
                test_paths=list(task.test_paths), manifest_sha256=fingerprint(entry['manifest']))
    receipt = service.preflight(task.id)
    evidence = service.settings.data_dir.parent / 'controls' / task.id
    save(evidence / 'preflight.json', receipt)
    case['before'] = check_summary(receipt['check'])
    if not receipt['eligible']:
        return dict(case, reason='preflight_' + receipt['status'])
    replacements = [{'path': path, 'content': Path(filename).read_bytes().decode('utf-8')}
                    for path, filename in sorted(entry['gold_files'].items())]
    if set(entry['gold_files']) != set(task.editable_files):
        raise ValueError('Reference repair must replace exactly the pinned editable files')
    service.provider = ReferenceProvider(replacements)
    row = service.create(task.id, 'live', 'reference-' + uuid.uuid4().hex, receipt['preflight_id'])
    service.diagnose(row['id'])
    row = service.store.get_run(row['id'])
    if row['state'] != 'awaiting_approval':
        save(evidence / 'rejected.json', row)
        return dict(case, reason='reference_proposal_' + str(row.get('stop_reason') or row['state']))
    approval = approve_http(app, service.settings.admin_token, row)
    service.verify(row['id'])
    final = service.store.get_run(row['id'])
    save(evidence / 'verification.json', {'approval': approval, 'result': final['result'],
                                           'state': final['state'], 'stop_reason': final['stop_reason']})
    case.update(reference_sha256={item['path']: digest(item['content'].encode())
                                  for item in replacements},
                approval=approval, after=check_summary(final['result'] or {}))
    if final['state'] != 'succeeded' or not case['after']['passed']:
        return dict(case, reason='reference_' + str(final.get('stop_reason') or final['state']))
    if case['before']['tests'] != case['after']['tests']:
        return dict(case, reason='collection_changed')
    if case['before']['skipped'] != case['after']['skipped']:
        return dict(case, reason='skip_count_changed')
    return dict(case, eligible=True, estimate=planning_estimate(task, receipt, service.settings, implementation))


def environment(settings):
    return {'runtime_sha256': runtime_code_hash(), 'scripts_sha256': {
        name: digest((HERE / name).read_bytes()) for name in SCRIPTS},
        'candidate_manifest_sha256': digest((ROOT / 'artifacts/real-bugs-candidates.json').read_bytes()),
        'image': settings.pytest_image, 'container_binary': settings.container_binary,
        'model': settings.model, 'limits': settings.limits}


def freeze(service, app, dataset, frozen_environment):
    rows = []
    for entry in sorted(dataset['tasks'], key=lambda row: row['name']):
        case = screen(service, app, entry)
        rows.append(case)
        print(case['name'], 'eligible' if case['eligible'] else case['reason'], flush=True)
    for excluded in dataset['skipped']:
        rows.append({**excluded, 'eligible': False})
    rows.sort(key=lambda row: row['name'])
    if environment(service.settings) != frozen_environment:
        raise ValueError('Benchmark code or candidate manifest changed during the dry run')
    plan = {'schema_version': 1, 'kind': 'real-bugs-offline-plan', 'created_at_utc': utcnow(),
            'external_model_calls': 0, 'environment': frozen_environment,
            'estimate_assumptions': {'price_rechecked': '2026-11-28', 'peak_yuan_per_million': PEAK_RATES,
                'baseline_calls': 1, 'agent_calls': 4, 'agent_context_multiple_of_initial': 2,
                'output_tokens_per_call': 512, 'cache_hit_assumption': 0}, 'cases': rows}
    plan['plan_sha256'] = fingerprint(plan)
    verify_plan(plan)
    return plan


def verify_plan(plan):
    if (plan['schema_version'] != 1 or plan['kind'] != 'real-bugs-offline-plan'
            or plan['external_model_calls'] != 0 or plan['plan_sha256'] != fingerprint(
                {k: v for k, v in plan.items() if k != 'plan_sha256'})):
        raise ValueError('Plan integrity check failed')
    cases = plan['cases']
    names = [case['name'] for case in cases]
    if names != sorted(set(names)):
        raise ValueError('Cases must have unique names in fixed order')
    for case in cases:
        if not case['eligible']:
            if not case.get('reason'):
                raise ValueError('Missing exclusion reason')
            continue
        before, after, approval = case['before'], case['after'], case['approval']
        if not (before['complete'] and before['exit_code'] == 1 and not before['passed']
                and before['failed'] > 0 and after['complete'] and after['passed']
                and after['exit_code'] == 0 and after['failed'] == 0 and before['tests'] > 0
                and before['tests'] == after['tests'] and before['skipped'] == after['skipped']
                and not any(row['truncated'] or row['timed_out'] for row in (before, after))
                and before['runner'] == after['runner'] == Path(plan['environment']['container_binary']).name
                and approval['http_status'] == 200 and approval['human_review'] is False
                and DIGEST.fullmatch(approval['proposal_digest']) and DIGEST.fullmatch(case['source_hash'])
                and 1 <= len(case['reference_sha256']) <= 3
                and all(DIGEST.fullmatch(value) for value in case['reference_sha256'].values())):
            raise ValueError('Invalid regression control for ' + case['name'])
    return [case for case in cases if case['eligible']]


def paired_preflight(service, task, frozen):
    receipt = service.preflight(task.id)
    actual = check_summary(receipt['check'])
    if (not receipt['eligible'] or receipt['source_hash'] != frozen['source_hash']
            or any(actual[k] != frozen['before'][k] for k in ('tests', 'failed', 'skipped'))):
        raise ValueError('Preflight differs from frozen plan; stopping before model dispatch')
    return receipt


def start_paired(service, app, dataset, plan, directory, cap):
    eligible = verify_plan(plan)
    if not eligible or plan['environment'] != environment(service.settings):
        raise ValueError('Paid run requires eligible cases and the frozen environment')
    entries = {entry['name']: entry for entry in dataset['tasks']}
    tasks, cases = {}, []
    for case in eligible:
        entry = entries[case['name']]
        task = register(service, entry)
        if (task.id != case['task_id'] or task.source_hash != case['source_hash']
                or fingerprint(entry['manifest']) != case['manifest_sha256']
                or entry['implementation_files'] != case['implementation_files']
                or any(entry[key] != case[key] for key in IDENTITY)):
            raise ValueError('Source or task identity differs from frozen plan')
        tasks[case['name']] = task
        cases.append({'name': case['name'], 'source_hash': case['source_hash'], 'eligible': True,
                      'preflight': paired_preflight(service, task, case)})
    meter = Meter(directory / 'calls.json', service.settings.api_key, cap_yuan=cap)
    service.provider = MeteredAgent(service.settings, meter)
    record = {'state': 'running', 'plan_sha256': plan['plan_sha256'], 'environment': plan['environment'],
              'calls_artifact': 'calls.json', 'cap_yuan': cap, 'cases': cases}
    claim_once(plan['plan_sha256'], directory)
    record['paid_protocol_sha256'] = digest((HERE / 'benchmark_real_bugs_paid.py').read_bytes())
    artifact = directory / 'paired.json'
    save(artifact, record)
    try:
        for index, (case, frozen) in enumerate(zip(cases, eligible, strict=True)):
            task = tasks[case['name']]
            order = ('baseline', 'agent') if index % 2 == 0 else ('agent', 'baseline')
            case['order'] = list(order)
            for method in order:
                receipt = paired_preflight(service, task, frozen)
                case.update(preflight=receipt, pending_method=method)
                save(artifact, record)
                if method == 'baseline':
                    case[method] = run_baseline(service, task, receipt, meter,
                                                source_paths=frozen['implementation_files'])
                else:
                    case[method] = run_agent(service, app, task, receipt, meter)
                classify(case[method], frozen)
                case.pop('pending_method')
                record.update(cost=meter.summary(), summary=summarize_paid(record))
                save(artifact, record)
                if meter.stopped:
                    break
            if meter.stopped:
                break
        record['state'] = 'stopped' if meter.stopped else 'completed'
    except BaseException:
        record['state'] = 'interrupted'
        raise
    finally:
        record.update(cost=meter.summary(), summary=summarize_paid(record))
        save(artifact, record)
    return artifact


def report(plan, paired_path=None):
    cases = verify_plan(plan)
    result = {'plan_sha256': plan['plan_sha256'], 'candidates': len(plan['cases']),
              'eligible': len(cases), 'eligible_repositories': sorted({c['repository'] for c in cases}),
              'offline_external_calls': 0,
              'assumed_paired_calls': sum(c['estimate']['assumed_calls'] for c in cases),
              'maximum_paired_calls': sum(c['estimate']['maximum_calls'] for c in cases),
              'estimated_peak_yuan': round(sum(c['estimate']['estimated_peak_yuan'] for c in cases), 6)}
    if paired_path:
        record = json.loads(paired_path.read_bytes())
        if (record['plan_sha256'] != plan['plan_sha256'] or record['environment'] != plan['environment']
                or record.get('paid_protocol_sha256') != digest((HERE / 'benchmark_real_bugs_paid.py').read_bytes())
                or [c['name'] for c in record['cases']] != [c['name'] for c in cases]
                or any(c['source_hash'] != f['source_hash'] for c, f in zip(record['cases'], cases))):
            raise ValueError('Result does not match frozen plan')
        result['paid_audit'] = verify_paired(paired_path, task_titles={c['name']: c['title'] for c in cases}, frozen_cases=cases)
        if not result['paid_audit']['passed']:
            raise ValueError(result['paid_audit']['errors'])
        result['paired_summary'] = record['summary']
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('dry-run', 'run', 'report'):
        cmd = sub.add_parser(action)
        cmd.add_argument('--plan', type=Path, required=True)
        if action == 'report':
            cmd.add_argument('--paired', type=Path)
            continue
        cmd.add_argument('--data-dir', type=Path, required=True, help='New directory outside the checkout')
        cmd.add_argument('--cache-dir', type=Path)
        cmd.add_argument('--container-bin', default='podman')
        cmd.add_argument('--pytest-image', required=True)
        if action == 'run':
            cmd.add_argument('--cap-yuan', type=float, required=True)
    args = parser.parse_args(argv)
    plan = None if args.action == 'dry-run' else json.loads(args.plan.read_bytes())
    if args.action == 'report':
        print(json.dumps(report(plan, args.paired), ensure_ascii=False, indent=2))
        return
    if args.action == 'dry-run' and args.plan.exists():
        parser.error('use a new plan path')
    directory = args.data_dir.resolve()
    if directory.is_relative_to(ROOT) or directory.exists():
        parser.error('use a new isolated data directory outside the checkout')
    key = 'offline-reference-provider'
    if args.action == 'run':
        key = os.environ.get('DEEPSEEK_API_KEY', '')
        if not key or not math.isfinite(args.cap_yuan) or not 0 < args.cap_yuan <= 8:
            parser.error('set DEEPSEEK_API_KEY and an explicitly approved cap of at most CNY 8')
    image = subprocess.check_output([args.container_bin, 'image', 'inspect', '--format',
                                     '{{.Id}}', args.pytest_image], text=True, timeout=15).strip()
    if not DIGEST.fullmatch(image.removeprefix('sha256:')):
        parser.error('immutable local image unavailable')
    from scripts.benchmark_real_bugs_data import prepare_dataset
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    settings = Settings(data_dir=directory / 'runtime', api_key=key, admin_token=uuid.uuid4().hex,
                        model='deepseek-flash', provider_kind='deepseek', compatible_api_key='',
                        base_url='https://api.deepseek.com', model_options={}, public_demo=False,
                        container_binary=args.container_bin, pytest_image=image)
    frozen_environment = environment(settings)
    dataset = prepare_dataset(directory, cache_dir=args.cache_dir)
    with closing(RunService(settings, dispatch=False)) as service:
        app = create_app(service, load_project_env=False)
        if args.action == 'dry-run':
            plan = freeze(service, app, dataset, frozen_environment)
            args.plan.parent.mkdir(parents=True, exist_ok=True)
            with args.plan.open('x', encoding='utf-8') as output:
                json.dump(plan, output, ensure_ascii=False, indent=2)
                output.write('\n')
            print(json.dumps(report(plan), ensure_ascii=False))
        else:
            artifact = start_paired(service, app, dataset, plan, directory, args.cap_yuan)
            print(json.dumps(report(plan, artifact), ensure_ascii=False))


if __name__ == '__main__':
    main()
