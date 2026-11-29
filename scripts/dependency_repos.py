"""Run the registered wheel-dependent regressions in a private, offline operator workspace."""
import argparse
from contextlib import ExitStack
from dataclasses import fields
import json
import math
import os
from pathlib import Path
from uuid import uuid4

from patchtrail.api import create_app
from patchtrail.config import ROOT, Settings, runtime_code_hash
from patchtrail.projects import ProjectCatalog
from patchtrail.providers import TOOL_SCHEMAS, initial_messages
from patchtrail.pytest_contract import PytestContract
from patchtrail.sandbox import CheckResult, DockerRunner
from patchtrail.service import RunService
from patchtrail.workspace import tree_hash
from scripts.benchmark_meter import Meter, PEAK_RATES, estimate_request
from scripts.benchmark_quixbugs import MeteredAgent, approve_http, run_agent, save, utcnow
from scripts.benchmark_real_bugs import ReferenceProvider, fingerprint
from scripts.benchmark_real_bugs_paid import claim_once
from scripts.dependency_repo_inputs import HEX, REGISTRY, image_id, prepare_source, sha, wheel_image


def check_summary(check):
    return {"complete": check["complete"], "passed": check["passed"], "tests": check["tests_run"],
            "nodes": check["completion_report"]["node_outcomes"], "runner": check["runner"],
            "output_sha256": sha(check["output"].encode())}


def prepare(case, directory, cache, base, key, stack):
    source, manifest, gold = prepare_source(case, directory, cache)
    dependency = wheel_image(case["name"], base, cache)
    work = directory / case["name"]
    settings = Settings(data_dir=work / "runtime", admin_token=uuid4().hex, api_key=key,
                        model="deepseek-flash", base_url="https://api.deepseek.com", provider_kind="deepseek",
                        compatible_api_key="", model_options={}, public_demo=False, container_binary="podman",
                        pytest_image=dependency["image"])
    imported = ProjectCatalog(settings.data_dir / "projects").import_project(source, manifest)
    contract = PytestContract(tuple(case["fail_to_pass"]), tuple(case["pass_to_pass"]))
    service = RunService(settings, dispatch=False, operator_contracts={imported["id"]: contract})
    stack.callback(service.close)
    task = service.resolve_task(imported["id"])
    receipt = service.preflight(task.id)
    save(work / "baseline.json", receipt)
    if not receipt["eligible"]:
        raise ValueError(f"{case['name']}: baseline {receipt['status']}; inspect its private baseline.json")
    safe = {"name": case["name"], "repository": case["repository"], "license": case["license"],
            "base": case["base"], "fix": case["fix"], "dependency": dependency,
            "source_hash": task.source_hash, "manifest_sha256": fingerprint(manifest),
            "reference_sha256": {p: sha(v.encode()) for p, v in gold.items()}, "test_contract": contract.as_dict()}
    app = create_app(service, load_project_env=False)
    return safe, service, app, task, receipt, gold


def base_image_control(source, task, base, work):
    check = DockerRunner("podman", base).run(source, task.check_command, uuid4().hex)
    save(work / "without-dependencies.json", check.to_dict())
    if check.complete or check.timed_out or check.truncated or "ModuleNotFoundError" not in check.output:
        raise ValueError(f"{task.title}: the plain pytest image did not confirm the missing dependency")
    return {"complete": check.complete, "exit_code": check.exit_code, "reason": "missing_module",
            "output_sha256": sha(check.output.encode())}


def reference_control(service, app, task, receipt, gold, work):
    service.provider = ReferenceProvider([{"path": p, "content": v} for p, v in sorted(gold.items())])
    run_id = service.create(task.id, "live", "reference-" + uuid4().hex, receipt["preflight_id"])["id"]
    service.diagnose(run_id)
    row = service.store.get_run(run_id)
    if row["state"] != "awaiting_approval":
        raise ValueError(f"{task.title}: reference proposal was not accepted ({row['stop_reason']})")
    proposed = {f["path"]: sha(f["content"].encode()) for f in row["proposal"]["files"]}
    if proposed != {p: sha(v.encode()) for p, v in gold.items()}:
        raise ValueError("Proposal differs from the pinned upstream repair")
    approval = approve_http(app, service.settings.admin_token, row)
    service.verify(run_id)
    final = service.store.get_run(run_id)
    save(work / "reference.json", {"approval": approval, "proposed_files_sha256": proposed,
                                   "state": final["state"], "result": final["result"]})
    if final["state"] != "succeeded" or not final["result"].get("test_contract_matched"):
        raise ValueError(f"{task.title}: upstream repair did not satisfy both test lists")
    return {"before": check_summary(receipt["check"]), "after": check_summary(final["result"]),
            "proposal_digest": approval["proposal_digest"], "approval_http_status": approval["http_status"]}


def estimate(task, receipt, settings):
    messages = initial_messages(task) + [{"role": "user", "content":
                                         "Application baseline check: " + json.dumps(receipt["check"])}]
    first = estimate_request({"model": settings.model, "messages": messages, "tools": TOOL_SCHEMAS,
                              "max_tokens": settings.max_output_tokens})
    # Four calls; the average input is twice the first context. No cache discount.
    expected = (8 * first["estimated_input_tokens"] * float(PEAK_RATES["cache_miss"])
                + 4 * 512 * float(PEAK_RATES["output"])) / 1e6
    return {"assumed_calls": 4, "maximum_calls": settings.max_calls, "first_call_estimated_input_tokens":
            first["estimated_input_tokens"], "assumed_output_tokens_per_call": 512,
            "estimated_peak_yuan": round(expected, 8)}


def environment():
    scripts = ("dependency_repos.py", "dependency_repo_inputs.py", "benchmark_real_bugs.py", "benchmark_quixbugs.py",
               "benchmark_real_bugs_paid.py", "benchmark_meter.py", "benchmark_quixbugs_data.py")
    return {"runtime_sha256": runtime_code_hash(), "registry_sha256": sha((REGISTRY / "cases.json").read_bytes()),
            "scripts_sha256": {s: sha((ROOT / "scripts" / s).read_bytes()) for s in scripts}}


def verify_controls(plan, directory):
    if (plan.get("plan_sha256") != fingerprint({k: v for k, v in plan.items() if k != "plan_sha256"})
            or plan["external_model_calls"] != 0):
        raise ValueError("Invalid offline control plan")
    catalogue = json.loads((REGISTRY / "cases.json").read_bytes())
    if [c["name"] for c in catalogue] != [row["identity"]["name"] for row in plan["cases"]]:
        raise ValueError("Unexpected control population")
    for row in plan["cases"]:
        identity, control = row["identity"], row["reference_control"]
        name = identity["name"]
        folder = directory / name
        baseline = json.loads((folder / "baseline.json").read_bytes())
        repaired = json.loads((folder / "reference.json").read_bytes())
        plain = json.loads((folder / "without-dependencies.json").read_bytes())
        if (baseline["source_hash"] != identity["source_hash"] or not baseline["eligible"]
                or tree_hash(directory / "sources" / name) != identity["source_hash"]
                or baseline["test_contract"] != identity["test_contract"]
                or repaired["proposed_files_sha256"] != identity["reference_sha256"]
                or repaired["state"] != "succeeded" or repaired["approval"]["http_status"] != 200
                or repaired["approval"]["proposal_digest"] != control["proposal_digest"]
                or repaired["approval"]["human_review"] is not False):
            raise ValueError("A control receipt differs from its pinned input or approval")
        contract = PytestContract(**{k: tuple(v) for k, v in identity["test_contract"].items()})
        for fixed, side, raw in ((False, "before", baseline["check"]), (True, "after", repaired["result"])):
            actual = CheckResult(**{field.name: raw[field.name] for field in fields(CheckResult)})
            if not contract.matches(actual, repaired=fixed) or check_summary(actual.to_dict()) != control[side]:
                raise ValueError("Raw pytest results do not reproduce the frozen node outcomes")
        if (plain["complete"] or plain["exit_code"] == 0 or plain["timed_out"] or plain["truncated"]
                or "ModuleNotFoundError" not in plain["output"]
                or sha(plain["output"].encode()) != control["without_dependency_layer"]["output_sha256"]):
            raise ValueError("Plain pytest image control does not reproduce the missing import")
    return {"passed": True, "cases": len(catalogue), "container_test_results": 3 * len(catalogue),
            "external_model_calls": 0, "plan_sha256": plan["plan_sha256"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("dry-run", "run", "verify"))
    parser.add_argument("--data-dir", type=Path, required=True, help="Fresh private directory outside this checkout")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--pytest-image")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--approve-plan-sha256")
    parser.add_argument("--cap-yuan", type=float)
    args = parser.parse_args(argv)
    directory = args.data_dir.resolve()
    if args.action == "verify":
        print(json.dumps(verify_controls(json.loads(args.plan.read_bytes()), directory), indent=2))
        return
    if args.cache_dir is None or not args.pytest_image:
        parser.error("Preparation requires --cache-dir and --pytest-image")
    cache = args.cache_dir.resolve()
    if directory.is_relative_to(ROOT) or cache.is_relative_to(ROOT) or directory.exists() or directory == cache:
        parser.error("Use a new external data directory and a separate external cache")
    live = args.action == "run"
    env = environment()
    cases = json.loads((REGISTRY / "cases.json").read_bytes())
    if live:
        plan = json.loads(args.plan.read_bytes())
        claimed = plan.pop("plan_sha256")
        if (not HEX.fullmatch(claimed) or claimed != fingerprint(plan) or claimed != args.approve_plan_sha256
                or plan["environment"] != env or [r["identity"]["name"] for r in plan["cases"]] != [c["name"] for c in cases]
                or not args.cap_yuan or not math.isfinite(args.cap_yuan) or not 0 < args.cap_yuan <= 2):
            parser.error("An unchanged frozen plan and an approved cap no higher than CNY 2 are required")
        key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not key:
            parser.error("No operator model credential is available in the process environment")
    else:
        if args.plan.exists() or args.approve_plan_sha256 or args.cap_yuan is not None:
            parser.error("Use a new plan path without paid options for dry-run")
        key = "offline-reference-control"
    directory.mkdir(mode=0o700, parents=True)
    base = image_id(args.pytest_image)
    rows, ready = [], []
    with ExitStack() as stack:
        for index, case in enumerate(cases):
            identity, service, app, task, receipt, gold = prepare(case, directory, cache, base, key, stack)
            if live:
                if plan["cases"][index]["identity"] != identity:
                    raise ValueError("Frozen source, tests or immutable dependency image changed")
                ready.append((service, app, task, receipt))
            else:
                work = directory / case["name"]
                without = base_image_control(task.source_dir, task, base, work)
                control = reference_control(service, app, task, receipt, gold, work)
                control["without_dependency_layer"] = without
                rows.append({"identity": identity, "reference_control": control,
                             "estimate": estimate(task, receipt, service.settings)})
                print(case["name"], "reference control passed", flush=True)
        if environment() != env:
            raise ValueError("Registered inputs or benchmark code changed during preparation")
        if not live:
            plan = {"schema_version": 1, "created_at": utcnow(), "environment": env, "external_model_calls": 0,
                    "model": "deepseek-flash", "cases": rows, "planned_maximum_cap_yuan": 2}
            plan["plan_sha256"] = fingerprint(plan)
            args.plan.parent.mkdir(parents=True, exist_ok=True)
            with args.plan.open("x") as stream:
                json.dump(plan, stream, indent=2)
                stream.write("\n")
            print(json.dumps(verify_controls(plan, directory), indent=2))
            return
        meter = Meter(directory / "calls.json", key, cap_yuan=args.cap_yuan)
        claim_once(claimed, directory)
        outcome = {"schema_version": 1, "state": "running", "plan_sha256": claimed,
                   "cases": [{"name": case["name"], "status": "not_run"} for case in cases]}
        result_path = directory / "results.json"
        save(result_path, outcome)
        try:
            for entry, (service, app, task, receipt) in zip(outcome["cases"], ready, strict=True):
                entry["status"] = "running"
                save(result_path, outcome)
                service.provider = MeteredAgent(service.settings, meter)
                result = run_agent(service, app, task, receipt, meter)
                save(directory / entry["name"] / "agent.json", result)
                entry.update({"status": result["status"],
                    "failure_category": result.get("failure_category"), "model_calls": result["model_calls"],
                    "unknown_calls": result["unknown_calls"], "usage": result["usage"],
                    "tariff_yuan": result["tariff_yuan"]})
                save(result_path, outcome)
                if meter.stopped:
                    break
            outcome["state"] = "stopped" if meter.stopped else "completed"
        except BaseException:
            outcome["state"] = "interrupted"
            raise
        finally:
            outcome["cost"] = meter.summary()
            save(result_path, outcome)


if __name__ == "__main__":
    main()
