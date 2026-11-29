"""Exercise the upstream control, paired freeze and ledger with offline test doubles."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from syntax_fixture import PassingSyntaxStub

from patchtrail.api import create_app
from patchtrail.config import Settings
from patchtrail.sandbox import CheckResult
from patchtrail.service import RunService
from scripts import benchmark_real_bugs as bench
from scripts.benchmark_meter import Meter
from scripts.check_real_bug_controls import verify_output


class FixtureRunner(PassingSyntaxStub):
    def available(self):
        return True

    def run(self, workspace, command, run_id):
        fixed = (workspace / 'score.py').read_text() == 'score = 2\n'
        status = 'passed' if fixed else 'failed'
        code = int(not fixed)
        completion = {'status': 'complete', 'schema_version': 1, 'framework': 'pytest', 'framework_returned': True,
                      'session_finished': True, 'valid': True, 'exit_code': code,
                      'passed': fixed, 'tests': 1, 'failed': code, 'skipped': 0}
        return CheckResult(code, f'collected 1 item\n==== 1 {status} in 0.1s ====\n',
                           1, False, False, 'fixture', 'pytest', completion)


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        source = self.root / 'source'
        source.mkdir()
        (source / 'score.py').write_text('score = 1\n')
        (source / 'test_score.py').write_text('from score import score\ndef test_value(): assert score == 2\n')
        gold = self.root / 'reference.py'
        gold.write_text('score = 2\n')
        (source / 'fixture_support.py').write_text('EXPECTED = 2\n')
        manifest = {'schema_version': 1, 'project_name': 'regression-case', 'title': 'Regression case',
                    'description': 'Repair the observed numeric regression.', 'files': ['score.py', 'test_score.py', 'fixture_support.py'],
                    'editable_files': ['score.py'], 'check_profile': 'pytest', 'test_paths': ['test_score.py'],
                    'tags': ['benchmark'], 'provenance': 'Local unit test fixture.'}
        self.dataset = {'tasks': [{'name': 'score', 'repository': 'fictional/example', 'license': 'MIT',
                         'base_commit': '1' * 40, 'fix_commit': '2' * 40, 'manifest': manifest,
                         'source_dir': str(source), 'implementation_files': ['score.py'], 'gold_files': {'score.py': str(gold)}}], 'skipped': []}
        settings = Settings(data_dir=self.root / 'runtime', api_key='dummy-example', public_demo=False,
                            admin_token='unit-test-operator', container_binary='fixture', pytest_image='fixture')
        self.service = RunService(settings, runner=FixtureRunner(), dispatch=False)
        self.addCleanup(self.service.close)
        self.app = create_app(self.service, load_project_env=False)
        # This test has no dependency on the checked-in upstream dataset.
        patcher = patch.object(bench, 'environment', return_value={'model': 'deepseek-flash',
                              'image': 'fixture', 'container_binary': 'fixture'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self):
        return bench.freeze(self.service, self.app, self.dataset, bench.environment(self.service.settings))

    def test_control_approval_inventory_and_tampering(self):
        plan = self.plan()
        approved, = bench.verify_plan(plan)
        self.assertEqual((approved['before']['failed'], approved['after']['failed']), (1, 0))
        self.assertFalse(approved['approval']['human_review'])
        self.assertNotIn('score = 2', json.dumps(plan))
        self.assertNotIn(str(self.root), json.dumps(plan))
        self.assertEqual(bench.report(plan)['assumed_paired_calls'], 5)
        approved['before']['failed'] = 0
        with self.assertRaisesRegex(ValueError, 'integrity'):
            bench.verify_plan(plan)
        plan['plan_sha256'] = bench.fingerprint({k: v for k, v in plan.items() if k != 'plan_sha256'})
        with self.assertRaisesRegex(ValueError, 'Invalid regression'):
            bench.verify_plan(plan)

    def test_raw_receipt_reconciliation_detects_altered_output(self):
        case = self.plan()['cases'][0]
        raw = json.loads((self.root / 'controls' / case['task_id'] / 'preflight.json').read_text())['check']
        verify_output(raw, case['before'])
        with self.assertRaisesRegex(ValueError, 'Raw OCI result'):
            verify_output(dict(raw, output='different output'), case['before'])

    def test_rejects_unfixed_reference(self):
        (self.root / 'reference.py').write_text('score = 3\n')
        plan = self.plan()
        self.assertEqual(bench.verify_plan(plan), [])
        self.assertEqual(plan['cases'][0]['reason'], 'reference_verifier_failed')

    def run_pair(self, cap):
        plan = self.plan()
        output = self.root / 'paid'
        output.mkdir()
        files = [{'path': 'score.py', 'content': 'score = 2\n'}]

        def respond(request):
            body = json.loads(request.content)
            message = {'role': 'assistant', 'content': json.dumps({'files': files})}
            if not body.get('tools'):
                inputs = json.loads(body['messages'][-1]['content'])
                self.assertEqual(set(inputs['source_files']), {'score.py'})
            if body.get('tools'):
                message = {'role': 'assistant', 'content': None, 'tool_calls': [{
                    'id': 'case-proposal', 'type': 'function', 'function': {
                        'name': 'propose_patch_bundle', 'arguments': json.dumps({
                            'files': files, 'explanation': 'Fix the test example.'})}}]}
            return httpx.Response(200, json={'model': body['model'], 'choices': [
                {'finish_reason': 'tool_calls' if body.get('tools') else 'stop', 'message': message}],
                'usage': {'prompt_tokens': 70, 'completion_tokens': 10, 'total_tokens': 80,
                          'prompt_cache_hit_tokens': 0}})

        def fake_meter(*args, **kwargs):
            return Meter(*args, **kwargs, transport=httpx.MockTransport(respond))

        with patch.object(bench, 'Meter', side_effect=fake_meter), patch.object(Path, 'home', return_value=self.root):
            artifact = bench.start_paired(self.service, self.app, self.dataset, plan, output, cap)
            with self.assertRaises(FileExistsError):
                bench.start_paired(self.service, self.app, self.dataset, plan, output, cap)
        return bench.report(plan, artifact)

    def test_both_methods_pair_and_offline_reconciliation(self):
        result = self.run_pair(1)
        self.assertEqual(result['paired_summary']['paired']['both_fixed'], 1)
        self.assertEqual(result['paid_audit']['checked_calls'], 2)

    def test_first_reservation_exceeds_cap_records_no_dispatch(self):
        result = self.run_pair(0.00001)
        self.assertEqual(result['paid_audit']['checked_calls'], 0)
        self.assertEqual(result['paired_summary']['agent']['not_run_tasks'], 1)
