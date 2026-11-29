"""One bounded agent, explicit approval, and verifier-owned completion states."""
import copy
import hashlib
from functools import wraps
import json
import math
import time
import uuid

from .config import Settings, runtime_code_hash
from .resources import ResourcePool
from .preflight import baseline, binding
from .providers import ModelProvider, ProviderError, ScriptedProvider, create_provider, initial_messages
from .demo_quota import PublicDemoIPQuota
from .projects import ProjectCatalog
from .sandbox import DockerRunner, SandboxUnavailable
from .storage import CURATED_MODES, Store, StoreConflict, validate_replay
from .tasks import get_task, list_tasks
from .workspace import (WorkspaceError, apply_proposal, build_proposal, build_patch_bundle, prepare_workspace,
                        read_file, search_code, tree_hash)

TERMINAL = {"succeeded", "failed", "cancelled"}
SCRIPTED = {"demo", "curated_fallback"}
PUBLIC_MODES = SCRIPTED | CURATED_MODES


class ServiceError(RuntimeError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


class BudgetExceeded(RuntimeError):
    pass


class CheckUnconfirmed(RuntimeError):
    pass


def public_run(row):
    result = copy.deepcopy(row)
    result.pop("curated_owner_hash", None)
    checkpoint = result.get("checkpoint") or {}
    result["checkpoint"] = {key: checkpoint.get(key) for key in
                            ("calls", "steps", "usage", "elapsed_ms", "last_tool") if key in checkpoint}
    result["checkpoint"]["unconfirmed_model_request"] = bool(checkpoint.get("pending_model_request"))
    if result.get("proposal"):
        result["proposal"].pop("content", None)
        for file in result["proposal"].get("files", []):
            file.pop("content", None)
    result["private"] = row["task_id"].startswith("project-")
    if row["mode"] in {"curated", "curated_fallback"}:
        result["public_demo_kind"] = row["mode"]
        result["mode"] = "demo" if row["mode"] == "curated_fallback" else "live"
        if row["mode"] == "curated_fallback":
            result["fallback_reason"] = row["limits"].get("fallback_reason", "unavailable")
        elif row["state"] in {"failed", "interrupted"}:
            result["scripted_alternative"] = {"task_id": row["task_id"], "mode": "demo"}
    result["provider_label"] = (ScriptedProvider.label if row["mode"] in SCRIPTED else
                                checkpoint.get("provider_label", "DeepSeek live model"))
    result["configured_model"] = checkpoint.get("configured_model")
    result["observed_models"] = sorted({m["reported_model"] for m in checkpoint.get("provider_metadata", [])
                                       if isinstance(m.get("reported_model"), str)})
    return result


def _resource_serialized(operation):
    @wraps(operation)
    def call(self, *args, **kwargs):
        with self.pool.lock:
            return operation(self, *args, **kwargs)
    return call


class RunService:
    def __init__(self, settings: Settings, runner=None, provider: ModelProvider | None = None, dispatch=True, *, pool=None, member=False, credential_provider=None, billing=None, demo_limiter=None, operator_contracts=None):
        self.settings = settings
        self.settings.data_dir = settings.data_dir.resolve()
        self.store = Store(settings.data_dir / "runs.sqlite3")
        self.catalog = ProjectCatalog(settings.data_dir / "projects")
        self.runner = runner or DockerRunner(settings.container_binary, settings.container_image)
        self.provider = provider or create_provider(settings)
        self.demo_provider = ScriptedProvider()
        self.billing = billing
        self.demo_limiter = demo_limiter
        if member and operator_contracts:
            raise ValueError("Pinned dependency contracts are operator-only")
        self.operator_contracts = dict(operator_contracts or {})
        self.dispatch = dispatch
        self.pool = pool or ResourcePool()
        self.owns_pool = pool is None
        self.pool.services.append(self)
        self.member = member
        self.credential_provider = credential_provider
        self.run_credentials = {}
        self.preflights = {}
        self.run_preflights = {}
        self.lock = self.pool.lock
        self.submitted = set()
        self.closed = False
        self.store.recover_active()
        if member:
            # A process restart destroys all BYOK sessions; queued work must not
            # later acquire an unrelated login's credentials implicitly.
            for row in self.store.list_runs(100):
                if row["state"] == "queued":
                    self._fail(row["id"], "session_required", "Server restarted before dispatch; sign in and create a new run")
        if dispatch and not member:
            for row in self.store.list_runs(100):
                if row["state"] == "queued" and row["mode"] == "curated":
                    self._fail(row["id"], "public_restart", "Public model dispatch expired after restart")
                elif row["state"] == "queued":
                    self._submit(row["id"], self.diagnose)

    def close(self):
        self.closed = True
        if self.owns_pool:
            self.pool.close()

    def resolve_task(self, task_id):
        try:
            return get_task(task_id)
        except KeyError:
            try:
                return self.catalog.get_task(task_id)
            except WorkspaceError:
                raise ServiceError("project_unavailable", "Imported project snapshot validation failed", 503) from None

    def task_list(self, private=False):
        return list_tasks() + (self.catalog.list_tasks() if private else [])

    def _runner_for(self, task, remaining=None):
        if not isinstance(self.runner, DockerRunner):
            return self.runner  # Explicitly injected test runner only.
        image = self.settings.pytest_image if getattr(task, "check_profile", "unittest") == "pytest" else self.settings.container_image
        if not image:
            raise SandboxUnavailable("The fixed pytest image is not configured")
        if remaining is not None and remaining < 1:
            raise BudgetExceeded()
        timeout = min(self.runner.timeout, math.floor(remaining)) if remaining is not None else self.runner.timeout
        return DockerRunner(self.runner.binary, image, timeout=timeout)

    def _submit(self, run_id, operation):
        if not self.dispatch:
            return
        key = (run_id, operation.__name__)
        with self.lock:
            if key in self.submitted:
                return
            self.submitted.add(key)
        def execute():
            try:
                operation(run_id)
            finally:
                with self.lock:
                    self.submitted.discard(key)
        try:
            self.pool.submit(execute)
        except BaseException:
            with self.lock:
                self.submitted.discard(key)
            raise

    def preflight(self, task_id):
        try:
            task = self.resolve_task(task_id)
        except KeyError:
            raise ServiceError("unknown_task", "Unknown task", 404) from None
        result = self.pool.submit(lambda: baseline(self, task)).result()
        with self.lock:
            self.preflights = {key: value for key, value in self.preflights.items()
                               if value["expires_at"] > time.time()}
            if len(self.preflights) >= 32:
                self.preflights.pop(next(iter(self.preflights)))
            self.preflights[result["preflight_id"]] = result
        return {key: value for key, value in result.items() if key != "binding"}

    def _preflight_receipt(self, task, preflight_id):
        result = self.preflights.get(preflight_id)
        if (not result or result["task_id"] != task.id or not result["eligible"]
                or result["expires_at"] <= time.time() or result["binding"] != binding(self, task)):
            raise ServiceError("preflight_required", "Run a fresh failing baseline check before confirming a model call", 409)
        return copy.deepcopy(result)

    def curated_availability(self):
        if not self.settings.public_demo or self.member:
            return {"available": False, "reason": "public_demo_disabled"}
        if self.billing is None and self.demo_limiter is None:
            return {"available": False, "reason": "curated_demo_disabled"}
        if self.demo_limiter is None:
            return {"available": False, "reason": "daily_limiter_unavailable"}
        if self.billing is None:
            return {"available": False, "reason": "billing_unavailable"}
        try:
            status = self.billing.availability()
            if status["available"] is True:
                return {"available": True, "reason": None}
            reason = status.get("reason")
            public_reasons = {"model_unavailable", "unconfirmed_call", "budget_configuration_changed",
                              "daily_budget_exhausted", "billing_unavailable"}
            return {"available": False, "reason": reason if reason in public_reasons else "billing_unavailable"}
        except Exception:
            return {"available": False, "reason": "billing_unavailable"}

    def curated_stats(self):
        empty = {"real_runs": None, "passed_runs": None, "pass_rate": None, "usage": None}
        if self.billing is None:
            return empty
        try:
            billed = self.billing.billed_run_ids()
            usage = self.billing.totals()
            outcomes = self.store.curated_states()
            runs = [state for run_id, state in outcomes if run_id in billed]
            passed = runs.count("succeeded")
            return {"real_runs": len(runs), "passed_runs": passed,
                    "pass_rate": passed / len(runs) if runs else None, "usage": usage}
        except Exception:
            return empty

    def present(self, row, *, include_usage=True):
        result = public_run(row)
        if include_usage and row["mode"] == "curated" and self.billing is not None:
            try:
                result["public_demo_usage"] = self.billing.totals(row["id"])
            except Exception:
                result["public_demo_usage"] = None
        return result

    @_resource_serialized
    def create(self, task_id, mode, request_key, preflight_id=None, credential=None, *, demo_peer=None, visitor_hash=None):
        if visitor_hash is not None and mode != "curated":
            raise ValueError("Visitor ownership applies only to curated runs")
        if mode not in {"demo", "live", "curated"}:
            raise ServiceError("invalid_mode", "Unknown run mode")
        try:
            task = get_task(task_id) if mode == "curated" else self.resolve_task(task_id)
        except KeyError:
            raise ServiceError("unknown_task", "Unknown task", 404) from None
        if mode == "curated" and (self.member or not self.settings.public_demo or preflight_id or credential):
            raise ServiceError("curated_only", "Choose a public built-in task with its own baseline", 403)
        if getattr(task, "private", False) and mode != "live":
            raise ServiceError("private_task_requires_live", "Imported project tasks require an authenticated live run")
        previous = self.store.find_request(request_key)
        if previous:
            validate_replay(previous, task_id, mode, self.settings.limits, visitor_hash)
            return previous
        receipt = None
        if mode == "live" and (self.member or preflight_id):
            receipt = self._preflight_receipt(task, preflight_id)
        if mode == "live" and not self.member and not self.settings.live_api_key:
            message = ("Configure PATCHTRAIL_COMPATIBLE_API_KEY on the server before a live run"
                       if self.settings.provider_kind == "openai-compatible" else
                       "Configure DEEPSEEK_API_KEY locally before a live run")
            raise ServiceError("model_not_configured", message, 503)
        try:
            runner = self._runner_for(task)
        except SandboxUnavailable:
            raise ServiceError("sandbox_unavailable", "The fixed test-profile container image is not configured", 503) from None
        if not runner.available():
            raise ServiceError("sandbox_unavailable", "Container runner is unavailable; host execution is disabled", 503)
        # Single-process queue by design. Serialize capacity check and creation.
        with self.lock:
            if self.member and (self.store.count_runs() >= 20 or self.store.count_runs(active=True) >= 2):
                raise ServiceError("member_quota", "Member run quota reached (2 active, 20 total)", 429)
            if self.pool.active_runs() >= 6 or self.pool.pending >= self.pool.capacity:
                raise ServiceError("queue_full", "The small preview queue is full", 429)
            limits = self.settings.limits
            ip_quota = None
            if mode == "curated":
                status = self.curated_availability()
                reason = status["reason"]
                if status["available"] and isinstance(self.demo_limiter, PublicDemoIPQuota):
                    ip_quota = self.demo_limiter
                elif status["available"]:
                    try:
                        if not demo_peer or self.demo_limiter(demo_peer) is not True:
                            reason = "daily_ip_limit"
                    except Exception:
                        reason = "daily_limiter_unavailable"
                if reason:
                    mode = "curated_fallback"
                    limits = {**limits, "fallback_reason": reason}
            row = self.store.create_run(task_id, mode, request_key, limits, visitor_hash=visitor_hash,
                                        ip_quota=ip_quota, demo_peer=demo_peer)
            mode = row["mode"]
            if credential:
                self.run_credentials[row["id"]] = credential
            if receipt:
                self.run_preflights[row["id"]] = receipt
        if row["created"]:
            self.store.append_event(row["id"], "run_created", {"mode": mode,
                "provider": (self.demo_provider.label if mode in SCRIPTED else
                             "Public billed DeepSeek" if mode == "curated" else self.settings.model),
                "runtime_code_hash": runtime_code_hash(),
                "task_version": tree_hash(task.source_dir),
                "project_id": getattr(task, "project_id", ""),
                "snapshot_id": getattr(task, "snapshot_id", ""),
                "check_profile": getattr(task, "check_profile", "unittest")})
        if row["state"] == "queued":
            self._submit(row["id"], self.diagnose)
        return self.store.get_run(row["id"])

    def _checkpoint(self, run_id, checkpoint):
        return self.store.transition(run_id, {"diagnosing"}, "diagnosing", {"checkpoint": checkpoint})

    def _fail(self, run_id, reason, message):
        row = self.store.get_run(run_id)
        if row["state"] in TERMINAL or row["state"] == "interrupted":
            return
        try:
            self.store.transition(run_id, {row["state"]}, "failed",
                                  {"stop_reason": reason, "result": {"error": message}}, row["version"])
        except StoreConflict:
            pass  # Cancellation or a concurrent state change won.

    def diagnose(self, run_id):
        start = time.monotonic()
        row = self.store.get_run(run_id)
        try:
            row = self.store.transition(run_id, {"queued"}, "diagnosing", expected_version=row["version"])
            task = (get_task(row["task_id"]) if row["mode"] in {"curated", "curated_fallback"}
                    else self.resolve_task(row["task_id"]))
            workspace = prepare_workspace(self.settings.data_dir / "workspaces", run_id, task)
            cp = row["checkpoint"] or {"messages": initial_messages(task), "calls": 0, "steps": 0,
                                      "seen": [], "usage": {}, "elapsed_ms": 0}
            cp.setdefault("configured_model", "public-deepseek" if row["mode"] == "curated" else
                          self.settings.model if row["mode"] == "live" else "scripted")
            cp.setdefault("provider_metadata", [])
            prior_elapsed = cp.get("elapsed_ms", 0)
            if cp.get("pending_model_request"):
                self.store.append_event(run_id, "explicit_resume_after_unknown_model_outcome",
                                        {"previous_request": cp["pending_model_request"]})
                cp.pop("pending_model_request", None)
            if row["mode"] in {"live", "curated"}:
                receipt = self.run_preflights.pop(run_id, None)
                if receipt and (receipt["expires_at"] <= time.time() or receipt["binding"] != binding(self, task)):
                    raise ServiceError("preflight_required", "Baseline receipt expired or source changed", 409)
                # Legacy direct-live requests and explicit resume still reproduce
                # the baseline before dispatching even their first model request.
                if not receipt:
                    receipt = baseline(self, task)
                if receipt["binding"] != binding(self, task) or tree_hash(workspace) != receipt["source_hash"]:
                    raise ServiceError("preflight_required", "Source changed after the baseline check", 409)
                self.store.append_event(run_id, "baseline_checked", {k: v for k, v in receipt.items() if k != "binding"})
                if not receipt["eligible"]:
                    self._fail(run_id, "baseline_passed" if receipt["status"] == "already_passed" else "baseline_" + receipt["status"], "Baseline is not a complete failing test run; no model request sent")
                    return
                cp["baseline_check"] = receipt["check"]
                cp["messages"].append({"role": "user", "content": "Application baseline check: " + json.dumps(receipt["check"])})
                self._checkpoint(run_id, cp)
            if row["mode"] == "curated":
                status = self.curated_availability()
                if not status["available"]:
                    self._fail(run_id, status["reason"], "Public model unavailable; a separate scripted run is available")
                    return
                provider = self.billing.provider_for(run_id)
            else:
                provider = self.demo_provider if row["mode"] in SCRIPTED else self.provider
            cp.setdefault("provider_label", provider.label)
            while not self.closed:
                if self.store.get_run(run_id)["state"] != "diagnosing":
                    return
                elapsed = prior_elapsed + int((time.monotonic() - start) * 1000)
                remaining = self.settings.max_seconds - elapsed / 1000
                if remaining <= 0 or cp["calls"] >= self.settings.max_calls or cp["steps"] >= self.settings.max_steps:
                    self._fail(run_id, "budget_exhausted", "The configured execution budget was exhausted")
                    return
                if len(json.dumps(cp["messages"], ensure_ascii=False)) > self.settings.max_input_chars:
                    self._fail(run_id, "context_budget", "The input context limit was reached; no silent truncation")
                    return
                if row["mode"] == "live" and self.member:
                    provider = self.credential_provider(self.run_credentials.get(run_id))
                cp["calls"] += 1
                cp["pending_model_request"] = uuid.uuid4().hex
                cp["elapsed_ms"] = elapsed
                self._checkpoint(run_id, cp)
                self.store.append_event(run_id, "model_requested", {"call": cp["calls"], "provider": provider.label})
                message, usage = provider.complete(cp["messages"], task, cp["calls"], remaining)
                if self.store.get_run(run_id)["state"] != "diagnosing":
                    return
                cp.pop("pending_model_request", None)
                for key, value in usage.items():
                    cp["usage"][key] = cp["usage"].get(key, 0) + value
                if not isinstance(message, dict):
                    raise ProviderError("Invalid model message")
                calls = message.get("tool_calls") or []
                if (not isinstance(calls, list) or len(calls) > 8
                        or any(not isinstance(c, dict) or not isinstance(c.get("function"), dict) for c in calls)
                        or len({c.get("id") for c in calls}) != len(calls)):
                    raise ProviderError("Invalid tool-call batch")
                metadata = getattr(provider, "last_completion_metadata", {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata = {key: value[:256] for key, value in metadata.items()
                            if key in {"reported_model", "response_id", "finish_reason"} and isinstance(value, str)}
                cp["provider_metadata"].append({"call": cp["calls"], **metadata})
                content = message.get("content") or ""
                self.store.append_event(run_id, "model_response", {"call": cp["calls"],
                    "content": content[:2000], "content_truncated": len(content) > 2000,
                    "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                    "tool_names": [c["function"].get("name") for c in calls], **metadata})
                cp["messages"].append(message)
                cp["elapsed_ms"] = prior_elapsed + int((time.monotonic() - start) * 1000)
                self._checkpoint(run_id, cp)
                if not calls:
                    self._fail(run_id, "no_patch_proposal", "A model answer cannot complete a run without a verified proposal")
                    return
                proposal = None
                for call in calls:
                    remaining = self.settings.max_seconds - (prior_elapsed / 1000 + time.monotonic() - start)
                    if remaining <= 0:
                        raise BudgetExceeded()
                    call_id = call.get("id")
                    event_call_id = f"{cp['calls']}:{call_id}"
                    fn = call.get("function", {})
                    if not isinstance(call_id, str) or not call_id or call.get("type") != "function":
                        raise ProviderError("Invalid tool-call identity")
                    name = fn.get("name", "")
                    try:
                        args = json.loads(fn.get("arguments", ""))
                        if not isinstance(args, dict):
                            raise ValueError("Tool arguments must be an object")
                        if proposal:
                            result = {"error": "not_executed_pending_approval"}
                        elif cp["steps"] >= self.settings.max_steps:
                            result = {"error": "tool_budget_exhausted"}
                        else:
                            signature = hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
                            if signature in cp["seen"]:
                                raise ValueError("Repeated identical tool call; use another source or propose a patch")
                            cp["seen"].append(signature)
                            cp["steps"] += 1
                            self.store.append_event(run_id, "tool_requested", {"name": name, "arguments":
                                {k: (f"<{len(v)} characters>" if k == "content" and isinstance(v, str) else
                                     [{"path": f.get("path"), "content": f"<{len(f.get('content', ''))} characters>"} for f in v if isinstance(f, dict)]
                                     if k == "files" and isinstance(v, list) else v) for k, v in args.items()},
                                "provider_call_id": call_id, "model_call": cp["calls"]}, event_call_id)
                            result, proposal = self._tool(name, args, task, workspace, cp, run_id, remaining)
                        if result.get("error") == "python_syntax_error":
                            self.store.append_event(run_id, "tool_rejected", {"name": name, **result,
                                "provider_call_id": call_id, "model_call": cp["calls"]}, event_call_id)
                        else:
                            self.store.append_event(run_id, "tool_result", {"name": name, "result": result,
                                "provider_call_id": call_id, "model_call": cp["calls"]}, event_call_id)
                    except (ValueError, TypeError, KeyError) as exc:
                        result = {"error": str(exc)[:300]}
                        self.store.append_event(run_id, "tool_rejected", {"name": name, "error": result["error"],
                            "provider_call_id": call_id, "model_call": cp["calls"]}, event_call_id)
                    cp["last_tool"] = name
                    context_result = copy.deepcopy(result)
                    if isinstance(context_result.get("output"), str) and len(context_result["output"]) > 8000:
                        context_result["output"] = context_result["output"][:8000]
                        context_result["output_truncated_for_context"] = True
                    cp["messages"].append({"role": "tool", "tool_call_id": call_id,
                                           "content": json.dumps(context_result, ensure_ascii=False)})
                cp["elapsed_ms"] = prior_elapsed + int((time.monotonic() - start) * 1000)
                if cp["elapsed_ms"] >= self.settings.max_seconds * 1000:
                    raise BudgetExceeded()
                if proposal:
                    self.store.transition(run_id, {"diagnosing"}, "awaiting_approval",
                                          {"checkpoint": cp, "proposal": proposal})
                    return
                self._checkpoint(run_id, cp)
        except StoreConflict:
            return
        except SandboxUnavailable:
            self._fail(run_id, "sandbox_unavailable", "Container execution became unavailable; no host fallback")
        except BudgetExceeded:
            self._fail(run_id, "time_budget", "The execution time budget expired; no proposal was accepted")
        except CheckUnconfirmed:
            self._fail(run_id, "baseline_unconfirmed", "No complete baseline test run was confirmed; inspect the container check event")
        except ServiceError as exc:
            self._fail(run_id, exc.code, str(exc))
        except ProviderError as exc:
            if not exc.uncertain:
                cp.pop("pending_model_request", None)
                try:
                    self._checkpoint(run_id, cp)
                except StoreConflict:
                    pass
            if row["mode"] == "curated":
                reason = self.curated_availability()["reason"] or "model_error"
                self._fail(run_id, reason, "Public model call did not complete. Its billing record is retained; start a separate scripted demonstration.")
            else:
                self._fail(run_id, "model_error", str(exc))
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
            self._fail(run_id, "runtime_error", "The task or runtime contract failed; inspect the recorded events")

    def _tool(self, name, args, task, workspace, cp, run_id, remaining=None):
        allowed = {"read_file": {"path", "start", "end", "column_offset"}, "search_code": {"query"},
                   "run_check": {"check_id"}, "propose_patch": {"path", "content", "explanation"},
                   "propose_patch_bundle": {"files", "explanation"}}
        if name not in allowed or set(args) - allowed[name]:
            raise ValueError("Unknown tool or unsupported argument")
        if name == "read_file":
            return read_file(workspace, **args), None
        if name == "search_code":
            return search_code(workspace, **args), None
        if name == "run_check":
            if args != {"check_id": "tests"}:
                raise ValueError("Only the configured tests check is allowed")
            if cp.get("baseline_check") and self.store.get_run(run_id)["mode"] in {"live", "curated"}:
                return cp["baseline_check"], None
            runner = self._runner_for(task, remaining)
            outcome = runner.run(workspace, task.check_command, run_id)
            check = outcome.to_dict()
            if not outcome.complete:
                self.store.append_event(run_id, "check_unconfirmed", check)
                raise CheckUnconfirmed()
            cp["baseline_check"] = check
            if outcome.passed:
                self._fail(run_id, "baseline_passed", "The selected baseline tests already pass; no patch was accepted")
            return check, None
        baseline = cp.get("baseline_check")
        if (not baseline or baseline.get("exit_code") in (None, 0) or baseline.get("timed_out")
                or baseline.get("truncated") or baseline.get("tests_run", 0) <= 0):
            raise ValueError("First reproduce a failing baseline check")
        if not isinstance(args.get("explanation"), str) or not args["explanation"].strip() or len(args["explanation"]) > 2000:
            raise ValueError("A concise explanation is required")
        proposal = (build_patch_bundle(task, workspace, args["files"]) if name == "propose_patch_bundle"
                    else build_proposal(task, workspace, args["path"], args["content"]))
        files = proposal["files"] if "files" in proposal else [proposal]
        python_files = [item for item in files if item["path"].endswith(".py")]
        if python_files:
            try:
                checker = getattr(self._runner_for(task, remaining), "check_python_syntax", None)
                if checker is None:
                    raise SandboxUnavailable("No isolated Python compiler")
                issues = checker(python_files)
                if not isinstance(issues, list):
                    raise SandboxUnavailable("Missing compiler verdict")
            except SandboxUnavailable:
                raise ServiceError("proposal_syntax_unconfirmed",
                                   "Could not confirm Python syntax in the fixed container.") from None
            if issues:
                return {"error": "python_syntax_error", "files": issues,
                        "instruction": "Correct the listed files and submit a new proposal."}, None
        proposal["explanation"] = args["explanation"]  # informational, not an executable/digest field
        return {"proposal_digest": proposal["digest"], "status": "awaiting_approval"}, proposal

    @_resource_serialized
    def approve(self, run_id, digest, expected_version):
        row = self.store.get_run(run_id)
        approval = row["checkpoint"].get("approval") or {}
        if approval == {"digest": digest, "from_version": expected_version}:
            return row  # Lost HTTP response: the exact approval already committed.
        if row["state"] != "awaiting_approval" or not row["proposal"] or row["proposal"]["digest"] != digest:
            raise StoreConflict("The proposal is no longer pending or its digest changed")
        workspace = self.settings.data_dir / "workspaces" / run_id
        if tree_hash(workspace) != row["proposal"]["base_workspace_hash"]:
            raise StoreConflict("Workspace changed after the proposal; approval refused")
        if self.dispatch and self.pool.pending >= self.pool.capacity:
            raise ServiceError("queue_full", "The shared execution queue is full", 429)
        checkpoint = copy.deepcopy(row["checkpoint"])
        checkpoint["approval"] = {"digest": digest, "from_version": expected_version}
        row = self.store.transition(run_id, {"awaiting_approval"}, "verifying",
                                    {"checkpoint": checkpoint}, expected_version=expected_version)
        self._submit(run_id, self.verify)
        return row

    def verify(self, run_id):
        try:
            row = self.store.get_run(run_id)
            if row["state"] != "verifying":
                return
            task = self.resolve_task(row["task_id"])
            workspace = prepare_workspace(self.settings.data_dir / "verification", uuid.uuid4().hex, task)
            proposal = {key: value for key, value in row["proposal"].items() if key != "explanation"}
            apply_proposal(task, workspace, proposal)
            self.store.append_event(run_id, "verification_started", {"proposal_digest": proposal["digest"],
                                    "workspace_hash": tree_hash(workspace), "runner": "OCI container"})
            check = self._runner_for(task).run(workspace, task.check_command, run_id)
            if self.store.get_run(run_id)["state"] != "verifying":
                return
            confirmed = check.complete
            reason = "verifier_passed" if check.passed else "verifier_failed" if confirmed else "verification_unconfirmed"
            contract = self.operator_contracts.get(task.id)
            result = check.to_dict()
            passed = check.passed
            if contract:
                result["test_contract_matched"] = contract.matches(check, repaired=True)
                if passed and not result["test_contract_matched"]:
                    passed, reason = False, "test_contract_mismatch"
            self.store.transition(run_id, {"verifying"}, "succeeded" if passed else "failed",
                                  {"result": result, "stop_reason": reason})
        except StoreConflict:
            return
        except SandboxUnavailable:
            self._fail(run_id, "sandbox_unavailable", "Container unavailable; approved code was not executed on the host")
        except ServiceError:
            self._fail(run_id, "verification_contract", "The imported project snapshot could not be validated")
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
            self._fail(run_id, "verification_contract", "The approved patch or immutable task no longer matches")

    def cancel(self, run_id):
        row = self.store.get_run(run_id)
        return self.store.transition(run_id, {row["state"]}, "cancelled", {"stop_reason": "operator_cancelled"}, row["version"])

    @_resource_serialized
    def resume(self, run_id, expected_version, credential=None):
        row = self.store.get_run(run_id)
        if row["mode"] == "curated" and not row["proposal"]:
            raise ServiceError("public_resume_disabled", "Interrupted public model calls cannot be retried; choose a separate scripted demonstration", 409)
        if self.dispatch and self.pool.pending >= self.pool.capacity:
            raise ServiceError("queue_full", "The shared execution queue is full", 429)
        if credential:
            self.run_credentials[run_id] = credential
        state = "verifying" if row["proposal"] else "queued"
        row = self.store.transition(run_id, {"interrupted"}, state, {"stop_reason": None}, expected_version)
        self._submit(run_id, self.verify if state == "verifying" else self.diagnose)
        return row
