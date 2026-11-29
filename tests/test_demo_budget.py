import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx

from patchtrail.demo_budget import DemoBilling
from patchtrail.metering import CapExceeded, MeterStopped, estimate_request
from patchtrail.providers import ProviderError
from patchtrail.tasks import get_task, list_tasks


class DemoBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.day = datetime(2026, 11, 28, tzinfo=timezone.utc)
        self.task = get_task(list_tasks()[0]["id"])
        self.calls = 0
        self.messages = [{"role": "user", "content": "fixture prompt distinctive text"}]

    def response(self, request):
        self.calls += 1
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
            "model": "deepseek-flash", "usage": {"prompt_tokens": 40, "completion_tokens": 2,
                                                  "total_tokens": 42, "prompt_cache_hit_tokens": 0}})

    def billing(self, handler=None, cap=2):
        return DemoBilling(self.root, "fixture-key-only", daily_cap_yuan=cap,
                           clock=lambda: self.day, transport=httpx.MockTransport(handler or self.response))

    def send(self, billing, run="a", call=1):
        return billing.provider_for(run * 32).complete(self.messages, self.task, call, 2)

    def test_totals_are_scoped_and_raw_contents_are_excluded(self):
        bill = self.billing()
        self.assertTrue(bill.availability()["available"])
        msg, usage = self.send(bill)
        self.assertEqual(msg["content"], "hi")
        self.assertEqual(usage["total_tokens"], 42)
        self.send(bill, run="b")
        self.assertEqual(bill.totals()["calls"], 2)
        self.assertEqual(bill.totals("a" * 32)["total_tokens"], 42)
        self.assertEqual(bill.billed_run_ids(), {"a" * 32, "b" * 32})
        raw = next(self.root.glob("*.json")).read_text()
        self.assertNotIn("fixture prompt distinctive", raw)
        self.assertNotIn("fixture-key-only", raw)
        record = json.loads(raw)["calls"][0]
        self.assertNotIn("request", record)
        self.assertNotIn("response", record)
        self.day += timedelta(days=1)
        with self.assertRaisesRegex(ProviderError, "Duplicate"):
            self.send(self.billing())
        self.assertEqual(self.calls, 2)

    def test_unknown_stays_bound_to_run_when_new_day_allows_fresh_runs(self):
        def disconnect(request):
            self.calls += 1
            raise httpx.ReadTimeout("mock disconnect")
        bill = self.billing(handler=disconnect)
        with self.assertRaises(MeterStopped):
            self.send(bill)
        self.assertEqual(bill.availability()["reason"], "unconfirmed_call")
        with self.assertRaises(MeterStopped):
            self.send(self.billing(), run="b")
        self.assertEqual(self.calls, 1)
        self.assertEqual(bill.totals()["estimated_yuan"], 0)
        self.day += timedelta(days=1)
        self.assertTrue(self.billing().availability()["available"])
        with self.assertRaises(MeterStopped):
            self.send(self.billing(), run="a", call=2)
        self.send(self.billing(), run="b")
        self.assertEqual(self.calls, 2)
        self.assertEqual(bill.totals()["unknown_calls"], 1)

    def test_active_full_reservation_is_pending_but_can_queue(self):
        payload = self.billing().provider_for("a" * 32).build_payload(self.messages)
        cap = estimate_request(payload)["reservation_peak_yuan"]
        observer = self.billing(cap=cap)

        def observe(request):
            self.assertTrue(observer.availability()["available"])
            usage = observer.totals()
            self.assertEqual((usage["confirmed_calls"], usage["pending_calls"], usage["unknown_calls"]), (0, 1, 0))
            with self.assertRaisesRegex(ProviderError, "in progress"):
                self.send(observer, run="b")
            return self.response(request)

        self.send(self.billing(handler=observe, cap=cap))
        self.assertEqual(self.calls, 1)
        self.assertEqual(observer.totals()["pending_calls"], 0)

    def test_abandoned_pending_is_unknown_even_while_a_new_day_has_a_live_sender(self):
        class SimulatedProcessExit(BaseException):
            pass

        def terminate(request):
            self.calls += 1
            raise SimulatedProcessExit()

        with self.assertRaises(SimulatedProcessExit):
            self.send(self.billing(handler=terminate))
        self.assertEqual(json.loads(next(self.root.glob("*.json")).read_bytes())["calls"][0]["status"], "pending")
        observer = self.billing()
        self.assertEqual(observer.availability()["reason"], "unconfirmed_call")
        self.assertEqual((observer.totals()["pending_calls"], observer.totals()["unknown_calls"]), (0, 1))
        with self.assertRaises(MeterStopped):
            self.send(observer, run="b")
        self.day += timedelta(days=1)
        self.assertTrue(observer.availability()["available"])

        def next_day(request):
            stats = observer.totals()
            self.assertEqual((stats["calls"], stats["pending_calls"], stats["unknown_calls"]), (2, 1, 1))
            self.assertEqual(observer.totals("a" * 32)["unknown_calls"], 1)
            self.assertEqual(observer.totals("b" * 32)["pending_calls"], 1)
            return self.response(request)

        self.send(self.billing(handler=next_day), run="b")
        with self.assertRaises(MeterStopped):
            self.send(observer, call=2)
        self.assertEqual(self.calls, 2)

    def test_over_cap_and_concurrent_calls_do_not_reach_the_network(self):
        too_small = self.billing(cap=0.000001)
        with self.assertRaises(CapExceeded):
            self.send(too_small)
        self.assertEqual(too_small.availability()["reason"], "daily_budget_exhausted")
        self.day += timedelta(days=1)
        def first_request(request):
            with self.assertRaisesRegex(ProviderError, "in progress"):
                self.send(self.billing(), run="b")
            return self.response(request)
        self.send(self.billing(handler=first_request))
        self.assertEqual(self.calls, 1)

    def test_unknown_task_and_absent_credentials_refuse_before_dispatch(self):
        class Unknown:
            id = "project-private"
        with self.assertRaisesRegex(ProviderError, "catalog"):
            self.billing().provider_for("a" * 32).complete(self.messages, Unknown(), 1, 2)
        self.assertEqual(DemoBilling(self.root, "").availability()["reason"], "model_unavailable")
        self.assertEqual(self.calls, 0)
