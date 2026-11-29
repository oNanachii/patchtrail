"""Count and cap public curated model calls separately from operator and member runs."""
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
from pathlib import Path
import re

from .config import Settings
from .metering import CapExceeded, Meter, MeterStopped, read_meter_activity
from .providers import DeepSeekProvider, ProviderError
from .tasks import get_task


class DemoBilling:
    def __init__(self, directory, api_key, *, daily_cap_yuan=2, transport=None, clock=None):
        self.directory = Path(directory)
        self.cap = Decimal(str(daily_cap_yuan))
        if not self.cap.is_finite() or not 0 < self.cap <= 31:
            raise ValueError("Expected a positive daily CNY cap within the meter's supported range")
        self.api_key = api_key
        self.transport = transport
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _day(self):
        return self.clock().astimezone(timezone.utc).date().isoformat()

    def _read_days(self, *, observe_senders=False):
        ledgers = {}
        try:
            for path in self.directory.glob("????-??-??.json"):
                if observe_senders:
                    ledger, sending = read_meter_activity(path)
                else:
                    ledger, sending = json.loads(path.read_bytes()), False
                if (ledger["schema_version"] != 1 or ledger["model"] != "deepseek-flash"
                        or not isinstance(ledger["calls"], list)):
                    raise ValueError("Unrecognized demo ledger")
                for call in ledger["calls"]:
                    if (not isinstance(call["context"]["run_id"], str)
                            or type(call["context"]["call"]) is not int
                            or call["status"] not in {"confirmed", "pending", "unknown"}):
                        raise ValueError("Unexpected demo record")
                pending = [call for call in ledger["calls"] if call["status"] == "pending"]
                ledger["_sending"] = bool(sending and len(pending) == 1
                                          and pending[0] is ledger["calls"][-1]
                                          and not ledger["stop_reason"])
                ledgers[path.stem] = ledger
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise ProviderError("Public demo billing records are unavailable") from exc
        return ledgers

    def _reason(self, ledgers, day):
        if not self.api_key:
            return "model_unavailable"
        today = ledgers.get(day)
        if today:
            if any(call["status"] == "unknown" or call["status"] == "pending" and not today["_sending"]
                   for call in today["calls"]):
                return "unconfirmed_call"
            if Decimal(str(today["cap_yuan"])) != self.cap:
                return "budget_configuration_changed"
            # An active reservation may settle below its ceiling before a queued
            # run starts. The dispatch path still reserves the exact next payload.
            liability = "conservative_peak_yuan" if today["_sending"] else "cap_liability_yuan"
            if today["stop_reason"] or Decimal(str(today["summary"][liability])) >= self.cap:
                return "daily_budget_exhausted"
        return None

    def availability(self):
        try:
            reason = self._reason(self._read_days(observe_senders=True), self._day())
        except (ProviderError, KeyError, ValueError, ArithmeticError, TypeError):
            reason = "billing_unavailable"
        return {"available": reason is None, "reason": reason}

    def billed_run_ids(self):
        return {call["context"]["run_id"] for ledger in self._read_days().values()
                for call in ledger["calls"]}

    def totals(self, run_id=None):
        confirmed = []
        pending = unknown = 0
        for ledger in self._read_days(observe_senders=True).values():
            for call in ledger["calls"]:
                if run_id is not None and call["context"]["run_id"] != run_id:
                    continue
                if call["status"] == "confirmed":
                    confirmed.append(call)
                elif call["status"] == "pending" and ledger["_sending"]:
                    pending += 1
                else:
                    unknown += 1
        return {"calls": len(confirmed) + pending + unknown, "confirmed_calls": len(confirmed),
                "pending_calls": pending, "unknown_calls": unknown,
                "total_tokens": sum(call["usage"]["total_tokens"] for call in confirmed),
                "estimated_yuan": float(sum(Decimal(str(call["tariff_yuan"])) for call in confirmed))}

    def provider_for(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch("[a-f0-9]{32}", run_id):
            raise ValueError("A persisted run ID is required")
        return _DemoProvider(self, run_id)

    def _dispatch(self, payload, remaining_seconds, run_id, call_number):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / "dispatch.lock").open("ab") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProviderError("Another public model call is in progress") from None
            day = self._day()
            ledgers = self._read_days()
            reason = self._reason(ledgers, day)
            if reason == "daily_budget_exhausted":
                raise CapExceeded("Public demo daily budget exhausted")
            if reason:
                raise MeterStopped("Public demo unavailable: " + reason, uncertain=reason == "unconfirmed_call")
            identity = {"run_id": run_id, "call": call_number}
            for ledger in ledgers.values():
                for call in ledger["calls"]:
                    if call["context"]["run_id"] != run_id:
                        continue
                    if call["status"] != "confirmed":
                        raise MeterStopped("Public run has an unresolved model request", uncertain=True)
                    if call["context"] == identity:
                        raise ProviderError("Duplicate public demo call was not dispatched")
            meter = Meter(self.directory / (day + ".json"), self.api_key, cap_yuan=self.cap,
                          maximum_cap_yuan=self.cap, transport=self.transport, record_content=False)
            # Meter reserves the exact product payload under its own lock before sending.
            return meter.send(payload, remaining_seconds, identity)


class _DemoProvider(DeepSeekProvider):
    label = "Public curated task · metered DeepSeek model"

    def __init__(self, billing, run_id):
        self.billing, self.run_id = billing, run_id
        super().__init__(Settings(model="deepseek-flash", api_key=billing.api_key,
                                  base_url="https://api.deepseek.com", model_options={}))

    def complete(self, messages, task, call_number, remaining_seconds):
        self.last_completion_metadata = {}
        try:
            catalog_task = get_task(task.id)
        except KeyError:
            raise ProviderError("Public model calls require a catalog fixture") from None
        if (task != catalog_task or type(call_number) is not int
                or not 1 <= call_number <= self.settings.max_calls):
            raise ProviderError("Invalid public demo task or call number")
        payload = self.build_payload(messages)
        body = self.billing._dispatch(payload, remaining_seconds, self.run_id, call_number)
        return self.parse_completion(body, self.billing.api_key)
