"""Public curated mode with fake billing, fake model output and an inspection-only runner."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock

import httpx
from fastapi.testclient import TestClient

from patchtrail.api import create_app
from patchtrail.config import Settings
from patchtrail.demo_budget import DemoBilling
from patchtrail.demo_quota import PublicDemoIPQuota
from patchtrail.providers import ProviderError, ScriptedProvider
from patchtrail.sandbox import CheckResult
from patchtrail.service import RunService, ServiceError
from patchtrail.tasks import get_task
from test_service import FakeRunner, TASK


class FakeBilling:
    def __init__(self):
        self.reason = None
        self.calls = {}
        self.unknown = False
        self.entered = None
        self.release = None

    def availability(self):
        return {"available": self.reason is None, "reason": self.reason}

    def provider_for(self, run_id):
        billing = self

        class LocalFake:
            label = "Local fake sponsoring provider"

            def complete(self, messages, task, call_number, remaining_seconds):
                billing.calls[run_id] = billing.calls.get(run_id, 0) + 1
                if billing.entered is not None:
                    billing.entered.set()
                    if not billing.release.wait(4):
                        raise AssertionError("Test worker timed out")
                if billing.unknown:
                    billing.reason = "unconfirmed_call"
                    raise ProviderError("private diagnostic must not be public", uncertain=True)
                return ScriptedProvider().complete(messages, task, call_number, remaining_seconds)
        return LocalFake()

    def billed_run_ids(self):
        return set(self.calls)

    def totals(self, run_id=None):
        count = sum(self.calls.values()) if run_id is None else self.calls.get(run_id, 0)
        unknown = int(self.unknown and count > 0)
        return {"calls": count, "confirmed_calls": count - unknown, "unknown_calls": unknown,
                "total_tokens": (count - unknown) * 10, "estimated_yuan": (count - unknown) * 0.01}


class PublicDemoTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.billing = FakeBilling()
        self.limiter = Mock(return_value=True)
        self.runner = FakeRunner()
        self.service = RunService(
            Settings(data_dir=Path(temp.name), api_key="", admin_token="local-test-only"),
            runner=self.runner, billing=self.billing, demo_limiter=self.limiter, dispatch=False,
        )
        self.addCleanup(self.service.close)
        self.app = create_app(self.service)
        self.client = TestClient(self.app, base_url="https://testserver")
        self.addCleanup(self.client.close)

    def post(self, key="curated-request", mode="curated", task=TASK, **body):
        return self.client.post("/api/runs", json={"task_id": task, "mode": mode, **body},
                                headers={"Idempotency-Key": key, "X-Forwarded-For": "spoofed"})

    def row(self, row):
        return self.client.get("/api/runs/" + row["id"]).json()

    def stats(self):
        return self.client.get("/api/demo/stats").json()

    def test_off_by_default_reuses_fallback_even_if_billing_is_later_available(self):
        self.service.demo_limiter = None
        self.assertFalse(self.client.get("/api/health").json()["curated_demo"]["available"])
        row = self.post().json()
        self.assertEqual((row["mode"], row["fallback_reason"]), ("demo", "daily_limiter_unavailable"))
        self.assertEqual(row["public_demo_kind"], "curated_fallback")
        self.service.demo_limiter = self.limiter
        self.assertEqual(self.post().json()["id"], row["id"])
        self.limiter.assert_not_called()
        self.service.diagnose(row["id"])
        self.assertEqual(self.row(row)["state"], "awaiting_approval")
        self.assertEqual(self.stats()["real_runs"], 0)
        self.assertFalse(self.billing.calls)
        regular = self.post("default-script", "demo").json()
        self.assertNotIn("public_demo_kind", regular)

    def test_limit_and_out_of_budget_choose_scripted_without_billing(self):
        self.billing.reason = "daily_budget_exhausted"
        self.assertEqual(self.post().json()["fallback_reason"], "daily_budget_exhausted")
        self.limiter.assert_not_called()
        self.billing.reason = None
        self.limiter.return_value = False
        self.assertEqual(self.post("limit-denied").json()["fallback_reason"], "daily_ip_limit")
        self.limiter.assert_called_once_with("testclient")
        self.limiter.side_effect = RuntimeError("private data")
        self.assertEqual(self.post("limiter-broken").json()["fallback_reason"], "daily_limiter_unavailable")

    def test_persistent_quota_uses_peer_and_charges_only_real_run_creation(self):
        self.service.demo_limiter = PublicDemoIPQuota(1)
        with (TestClient(self.app, base_url="https://testserver", client=("192.0.2.5", 1000)) as first,
              TestClient(self.app, base_url="https://testserver", client=("::ffff:192.0.2.5", 2000)) as second,
              TestClient(self.app, base_url="https://testserver", client=("192.0.2.6", 3000)) as separate):
            def create(client, key, hint):
                return client.post("/api/runs", json={"task_id": TASK, "mode": "curated"},
                                   headers={"Idempotency-Key": key, "X-Forwarded-For": hint}).json()
            self.billing.reason = "daily_budget_exhausted"
            self.assertEqual(create(first, "budget-fallback", "198.51.100.1")["mode"], "demo")
            self.billing.reason = None
            admitted = create(first, "first-real", "198.51.100.1")
            self.assertEqual(admitted["mode"], "live")
            self.assertEqual(create(first, "first-real", "198.51.100.2")["id"], admitted["id"])
            denied = create(second, "another-cookie", "198.51.100.3")
            self.assertEqual((denied["mode"], denied["fallback_reason"]), ("demo", "daily_ip_limit"))
            created_event = self.service.store.events(denied["id"])[0]
            self.assertEqual(created_event["payload"]["mode"], "curated_fallback")
            self.assertEqual(create(separate, "another-peer", "198.51.100.1")["mode"], "live")
            self.assertNotIn("192.0.2.", str(denied))
        self.service.demo_limiter = None
        self.service.billing = None
        self.assertEqual(self.client.get("/api/health").json()["curated_demo"],
                         {"available": False, "reason": "curated_demo_disabled"})

    def test_public_model_baseline_exact_approval_and_readable_usage(self):
        row = self.post().json()
        self.assertEqual((row["mode"], row["public_demo_kind"]), ("live", "curated"))
        self.assertEqual(self.post().json()["id"], row["id"])
        self.limiter.assert_called_once_with("testclient")
        self.assertEqual(self.stats()["real_runs"], 0)
        self.service.diagnose(row["id"])
        pending = self.row(row)
        self.assertEqual(pending["state"], "awaiting_approval")
        self.assertEqual(len(self.runner.calls), 1)
        self.assertGreater(pending["public_demo_usage"]["total_tokens"], 0)
        self.assertEqual(self.stats()["real_runs"], 1)
        addr = f"/api/runs/{row['id']}/approve"
        good = {"proposal_digest": pending["proposal"]["digest"], "expected_version": pending["version"]}
        self.assertEqual(self.client.post(addr, json=good | {"proposal_digest": "0" * 64}).status_code, 409)
        self.assertEqual(self.client.post(addr, json=good | {"expected_version": 0}).status_code, 409)
        self.assertEqual(self.client.post(addr, json=good).status_code, 200)
        self.service.verify(row["id"])
        self.assertEqual(self.row(row)["state"], "succeeded")
        stats = self.stats()
        self.assertEqual((stats["passed_runs"], stats["pass_rate"]), (1, 1))
        self.assertEqual(stats["usage"], self.row(row)["public_demo_usage"])
        self.assertEqual(len(self.runner.calls), 2)

    def test_actual_meter_and_http_transport_accept_one_local_fixture_response(self):
        requests = []
        task = get_task(TASK)

        def complete(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "model": "deepseek-flash", "usage": {"prompt_tokens": 40, "completion_tokens": 10,
                    "total_tokens": 50, "prompt_cache_hit_tokens": 0},
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": "", "tool_calls": [{
                        "id": "synthetic-1", "type": "function", "function": {
                            "name": "propose_patch", "arguments": json.dumps({
                                "path": task.demo_path, "content": task.demo_content,
                                "explanation": "Synthetic response for a curated fixture.",
                            })}}]}}],
            })

        self.service.billing = DemoBilling(self.service.settings.data_dir / "test-ledger",
                                           "fake-offline-only", transport=httpx.MockTransport(complete))
        row = self.post().json()
        self.service.diagnose(row["id"])
        pending = self.row(row)
        self.assertEqual(pending["state"], "awaiting_approval")
        self.assertEqual(pending["public_demo_usage"]["calls"], 1)
        self.assertEqual(pending["public_demo_usage"]["total_tokens"], 50)
        self.assertEqual(self.stats()["real_runs"], 1)
        self.assertEqual(len(requests), 1)
        self.assertNotIn("fake-offline-only", str(requests))
        self.assertNotIn(task.demo_content, str(requests))

    def test_public_inputs_cannot_select_private_project_or_private_run(self):
        self.service.catalog.get_task = Mock(side_effect=AssertionError("private catalog touched"))
        self.assertEqual(self.post(task="unknown-task").status_code, 404)
        self.assertIn(self.post(task="project-secret").status_code, (401, 404))
        self.assertEqual(self.post(content="arbitrary uploaded content").status_code, 422)
        self.assertEqual(self.post(preflight_id="0" * 32).status_code, 403)
        self.assertEqual(self.post(mode="live").status_code, 401)
        private = self.service.store.create_run(TASK, "live", "private-request", self.service.settings.limits)
        self.assertEqual(self.post("private-request").status_code, 409)
        self.assertEqual(self.client.get("/api/runs/" + private["id"]).status_code, 401)
        self.assertNotIn(private["id"], self.client.get("/api/runs").text)
        self.assertEqual(self.stats()["real_runs"], 0)
        self.service.catalog.get_task.assert_not_called()
        self.assertFalse(self.billing.calls)

    def test_baseline_must_confirm_failure_before_any_paid_dispatch(self):
        self.runner.force_result = CheckResult(0, "Ran 4 tests in 0.001s\n\nOK\n", 1, False, False, "fake")
        row = self.post().json()
        self.service.diagnose(row["id"])
        self.assertEqual(self.row(row)["stop_reason"], "baseline_passed")
        self.assertFalse(self.billing.calls)
        self.assertEqual(self.stats()["real_runs"], 0)

    def test_unknown_call_never_replays_and_links_separate_script(self):
        self.billing.unknown = True
        row = self.post().json()
        self.service.diagnose(row["id"])
        failed = self.row(row)
        self.assertEqual(failed["stop_reason"], "unconfirmed_call")
        self.assertEqual(failed["public_demo_usage"]["unknown_calls"], 1)
        self.assertNotIn("private diagnostic", str(failed))
        self.assertEqual(failed["scripted_alternative"], {"task_id": TASK, "mode": "demo"})
        resume = self.client.post(f"/api/runs/{row['id']}/resume", json={"expected_version": failed["version"]})
        self.assertEqual(resume.status_code, 409)
        fallback = self.post("new-fallback").json()
        self.assertEqual(fallback["mode"], "demo")
        self.assertNotEqual(fallback["id"], row["id"])
        self.service.diagnose(fallback["id"])
        self.assertEqual(self.billing.calls, {row["id"]: 1})

    def test_only_initiating_visitor_or_operator_can_change_a_curated_run(self):
        row = self.post().json()
        self.assertTrue(row["can_control"])
        self.service.diagnose(row["id"])
        path = "/api/runs/" + row["id"]
        pending = self.row(row)
        approval = {"proposal_digest": pending["proposal"]["digest"], "expected_version": pending["version"]}
        token = self.client.cookies.get("__Host-patchtrail-visitor")
        owner = self.service.store.get_run(row["id"])["curated_owner_hash"]
        with TestClient(self.app, base_url="https://testserver") as visitor:
            self.assertEqual(visitor.get("/api/health").status_code, 200)
            self.assertNotEqual(token, visitor.cookies.get("__Host-patchtrail-visitor"))
            self.assertFalse(visitor.get(path).json()["can_control"])
            for endpoint in ("/api/runs", path, path + "/events", path + "/report"):
                text = visitor.get(endpoint).text
                for private in (token, owner, "curated-request"):
                    self.assertNotIn(private, text)
            self.assertFalse(visitor.get(path + "/report").json()["run"]["can_control"])
            for action, body in (("approve", approval), ("cancel", {}), ("resume", {"expected_version": pending["version"]})):
                self.assertEqual(visitor.post(path + "/" + action, json=body).status_code, 403)
            repeated = visitor.post("/api/runs", json={"task_id": TASK, "mode": "curated"},
                                    headers={"Idempotency-Key": "curated-request"})
            self.assertEqual(repeated.status_code, 409)
        self.assertEqual(self.client.post(path + "/cancel", headers={"Origin": "https://sibling.example"}).status_code, 403)
        self.assertEqual(self.post().json()["id"], row["id"])
        self.assertEqual(self.row(row)["version"], pending["version"])
        self.assertEqual(self.client.post(path + "/approve", json=approval).status_code, 200)

    def test_lost_first_cookie_handshake_creates_no_run(self):
        body = {"task_id": TASK, "mode": "curated"}
        key = {"Idempotency-Key": "browser-handshake"}
        challenge = self.client.post("/api/runs", json=body, headers=key, follow_redirects=False)
        self.assertEqual(challenge.status_code, 307)
        flags = challenge.headers["set-cookie"].lower()
        for attr in ("__host-patchtrail-visitor=", "httponly", "secure", "samesite=strict", "path=/"):
            self.assertIn(attr, flags)
        self.assertNotIn("domain=", flags)
        self.assertNotIn(self.client.cookies.get("__Host-patchtrail-visitor"), challenge.headers["location"])
        self.assertFalse(self.service.store.count_runs())
        self.assertFalse(self.billing.calls)
        self.client.cookies.clear()
        blocked = self.client.post(challenge.headers["location"], json=body, headers=key)
        self.assertEqual(blocked.status_code, 428)
        self.assertFalse(self.service.store.count_runs())
        created = self.client.post("/api/runs", json=body, headers=key)
        self.assertEqual([r.status_code for r in created.history], [307])
        self.assertTrue(created.json()["can_control"])
        self.assertEqual(self.client.post("/api/runs", json=body, headers=key).json()["id"], created.json()["id"])
        self.assertEqual(self.service.store.count_runs(), 1)
        self.limiter.assert_called_once()

    def test_local_cookie_fallback_control_and_preexisting_unowned_run(self):
        self.billing.reason = "daily_budget_exhausted"
        with TestClient(self.app, base_url="http://localhost", client=("127.0.0.1", 50200)) as local:
            setup = local.get("/api/health")
            self.assertNotIn("; Secure", setup.headers["set-cookie"])
            self.assertIn("patchtrail-local-visitor", local.cookies)
            created = local.post("/api/runs", json={"task_id": TASK, "mode": "curated"},
                                 headers={"Idempotency-Key": "fallback-retry"}).json()
            self.assertEqual(created["public_demo_kind"], "curated_fallback")
            self.assertTrue(created["can_control"])
            self.assertEqual(self.client.post("/api/runs/" + created["id"] + "/cancel").status_code, 403)
            self.assertEqual(local.post("/api/runs/" + created["id"] + "/cancel").status_code, 200)
        old = self.service.store.create_run(TASK, "curated", "before-visitor-binding", self.service.settings.limits)
        path = "/api/runs/" + old["id"]
        self.assertFalse(self.client.get(path).json()["can_control"])
        self.assertEqual(self.post("before-visitor-binding").status_code, 409)
        self.assertEqual(self.client.post(path + "/cancel").status_code, 403)
        operator = {"Authorization": "Bearer local-test-only"}
        self.assertTrue(self.client.get(path, headers=operator).json()["can_control"])
        self.assertEqual(self.client.post(path + "/cancel", headers=operator).status_code, 200)

    def test_second_visitor_queues_while_first_metered_http_response_is_pending(self):
        entered, release = threading.Event(), threading.Event()
        dispatches = []
        task = get_task(TASK)
        def complete(request):
            dispatches.append(1)
            if len(dispatches) == 1:
                entered.set()
                if not release.wait(8):
                    raise AssertionError("First test response was not released")
            proposal = {"path": task.demo_path, "content": task.demo_content, "explanation": "Recorded fixture"}
            return httpx.Response(200, json={"model": "deepseek-flash", "usage": {
                "prompt_tokens": 40, "completion_tokens": 2, "total_tokens": 42, "prompt_cache_hit_tokens": 0},
                "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                    "tool_calls": [{"id": "p1", "type": "function", "function": {
                        "name": "propose_patch", "arguments": json.dumps(proposal)}}]}}]})

        self.service.billing = DemoBilling(self.service.settings.data_dir / "visitor-queue-ledger",
                                           "fixture-only-key", transport=httpx.MockTransport(complete))
        self.service.dispatch = True
        try:
            first = self.post("visitor-one").json()
            self.assertTrue(entered.wait(4))
            with TestClient(self.app, base_url="https://testserver", client=("192.0.2.7", 9000)) as other:
                health = other.get("/api/health").json()
                self.assertTrue(health["curated_demo"]["available"])
                usage = self.row(first)["public_demo_usage"]
                self.assertEqual((usage["pending_calls"], usage["unknown_calls"]), (1, 0))
                second = other.post("/api/runs", json={"task_id": TASK, "mode": "curated"},
                                    headers={"Idempotency-Key": "visitor-two"}).json()
                self.assertEqual((second["state"], second["public_demo_kind"]), ("queued", "curated"))
                self.assertEqual(self.service.store.get_run(second["id"])["state"], "queued")
                self.assertEqual(len(dispatches), 1)
        finally:
            release.set()
            self.service.pool.executor.shutdown(wait=True)
        self.assertEqual(len(dispatches), 2)
        for row in (first, second):
            self.assertEqual(self.row(row)["state"], "awaiting_approval")
        usage = self.stats()["usage"]
        self.assertEqual((usage["confirmed_calls"], usage["pending_calls"], usage["unknown_calls"]), (2, 0, 0))

    def test_one_worker_and_bounded_queue(self):
        self.service.dispatch = True
        self.billing.entered, self.billing.release = threading.Event(), threading.Event()
        try:
            first = self.service.create(TASK, "curated", "first-run", demo_peer="local")
            self.assertTrue(self.billing.entered.wait(4))
            others = [self.service.create(TASK, "curated", f"queued-{i}", demo_peer="local")
                      for i in range(5)]
            self.assertTrue(all(row["state"] == "queued" for row in others))
            self.assertEqual(self.billing.calls, {first["id"]: 1})
            with self.assertRaisesRegex(ServiceError, "queue is full"):
                self.service.create(TASK, "curated", "overflow", demo_peer="local")
            for row in others:
                self.service.cancel(row["id"])
        finally:
            self.billing.release.set()
            self.service.pool.executor.shutdown(wait=True)
