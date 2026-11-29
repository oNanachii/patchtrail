"""Replay the registered 43 ordinary upstream regressions once with proposal syntax feedback."""
import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import uuid

from patchtrail.api import create_app
from patchtrail.config import ROOT, Settings, runtime_code_hash
from patchtrail.workspace import tree_hash
from scripts.benchmark_meter import Meter
from scripts.benchmark_quixbugs import MeteredAgent, run_agent, save
from scripts.benchmark_real_bugs import environment, fingerprint, paired_preflight, register, verify_plan
from scripts.benchmark_real_bugs_data import prepare_dataset
from scripts.benchmark_real_bugs_paid import claim_once, classify

PLAN = ROOT / "artifacts/real-bugs-plan-20261128.json"
PRIOR = ROOT / "artifacts/real-bugs-deepseek-20261128.json"
PLAN_FILE = "84d6e54c1aa9aba60a92060b16621447081902d61bf26e762c36be301b776eaa"
PRIOR_FILE = "5805254d453d04f939a5f73252dfe9cb8b1ec36ff033a89cd2f3ab4d36f0f02a"
RUNTIME = "0451e261bd652258aed3a49e98931843e51f6451788c4a0a2e6a454ff4824e91"
STUDY = "patchtrail-proposal-syntax-agent-43-v1"
CAP = 6


def frozen_inputs():
    for path, expected in [(PLAN, PLAN_FILE), (PRIOR, PRIOR_FILE)]:
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Changed registered input: {path.name}")
    if runtime_code_hash() != RUNTIME:
        raise ValueError("Use the registered syntax-feedback runtime")
    original = json.loads(PLAN.read_bytes())
    cases = verify_plan(original)
    prior = {row["case"]: row for row in json.loads(PRIOR.read_bytes())["cases"]}
    if list(prior) != [row["name"] for row in cases] or len(cases) != 43:
        raise ValueError("The paid comparison and frozen cohort differ")
    return original, cases, prior


def run(directory, cache):
    original, cases, _ = frozen_inputs()
    if directory.resolve().is_relative_to(ROOT):
        raise ValueError("Use a fresh private directory outside the checkout")
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise ValueError("A process-only DeepSeek key is required")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    env = original["environment"]
    settings = Settings(data_dir=directory / "runtime", api_key=key, admin_token=uuid.uuid4().hex,
                        model=env["model"], provider_kind="deepseek", compatible_api_key="",
                        base_url="https://api.deepseek.com", model_options={}, public_demo=False,
                        container_binary=env["container_binary"], pytest_image=env["image"])
    actual = environment(settings)
    if {**actual, "runtime_sha256": env["runtime_sha256"]} != env:
        raise ValueError("Model, limits, benchmark sources or image differ from the frozen control")
    data = prepare_dataset(directory, cache_dir=cache)
    entries = {entry["name"]: entry for entry in data["tasks"]}
    meter = Meter(directory / "calls.json", key, cap_yuan=CAP, maximum_cap_yuan=CAP)
    record = {"study": STUDY, "runtime_sha256": RUNTIME, "old_plan_sha256": original["plan_sha256"],
              "state": "initializing", "cases": {}}
    dest = directory / "record.json"
    from patchtrail.service import RunService
    with closing(RunService(settings, dispatch=False)) as service:
        app = create_app(service, load_project_env=False)
        service.provider = MeteredAgent(settings, meter)
        tasks = {}
        for case in cases:
            entry = entries[case["name"]]
            task = register(service, entry)
            if (task.id != case["task_id"] or tree_hash(task.source_dir) != case["source_hash"]
                    or fingerprint(entry["manifest"]) != case["manifest_sha256"]):
                raise ValueError("Imported task differs from registered source and tests")
            tasks[case["name"]] = task
        claim_once(hashlib.sha256(STUDY.encode()).hexdigest(), directory)
        record["state"] = "running"
        save(dest, record)
        try:
            for case in cases:
                name = case["name"]
                task = tasks[name]
                try:
                    receipt = paired_preflight(service, task, case)
                except ValueError:
                    record["cases"][name] = {"preflight_unconfirmed": True}
                    save(dest, record)
                    continue
                record["cases"][name] = {"preflight": receipt, "pending": True}
                save(dest, record)
                row = run_agent(service, app, task, receipt, meter)
                classify(row, case)
                record["cases"][name] = {"preflight": receipt, "agent": row}
                save(dest, record)
                print(name, row["status"], row["model_calls"], flush=True)
                if meter.stopped:
                    break
            record["state"] = "stopped" if meter.stopped else "completed"
        except BaseException:
            record["state"] = "interrupted"
            raise
        finally:
            record["cost"] = meter.summary()
            save(dest, record)


def paired_comparison(rows):
    """Two-sided exact McNemar test conditional on the discordant cases."""
    old_only = sum(r["old_agent_fixed"] and r["result"] != "succeeded" for r in rows)
    new_only = sum(not r["old_agent_fixed"] and r["result"] == "succeeded" for r in rows)
    both = sum(r["old_agent_fixed"] and r["result"] == "succeeded" for r in rows)
    discordant = old_only + new_only
    tail = sum(math.comb(discordant, k) for k in range(min(old_only, new_only) + 1))
    return {"pairs": len(rows), "both_fixed": both, "old_only": old_only, "new_only": new_only,
            "neither": len(rows) - both - discordant,
            "mcnemar_exact_two_sided": min(1, 2 * tail / (2 ** discordant))}


def report(directory):
    _, cases, prior = frozen_inputs()
    record = json.loads((directory / "record.json").read_bytes())
    ledger = json.loads((directory / "calls.json").read_bytes())
    if record["study"] != STUDY or record["runtime_sha256"] != RUNTIME or record["state"] != "completed":
        raise ValueError("A completed registered replay is required for reporting a repair rate")
    results, allocation = [], []
    for case in cases:
        name = case["name"]
        item = record["cases"][name]
        if item.get("preflight_unconfirmed"):
            results.append({"case": name, "result": "preflight_unconfirmed",
                            "old_agent_fixed": prior[name]["agent"]["result"] == "succeeded"})
            continue
        row = item["agent"]
        fresh = row.copy()
        fresh["status"] = row["runtime_status"]
        classify(fresh, case)
        if fresh["status"] != row["status"] or not row["original_snapshot_unchanged"]:
            raise ValueError("Verification changed from the frozen acceptance rule")
        if row["status"] == "succeeded":
            approval = row["approval"]
            if (approval["proposal_digest"] != row["run"]["proposal"]["digest"]
                    or approval["http_status"] != 200):
                raise ValueError("Missing approval bound to the verified proposal")
        indexes = row["call_indexes"]
        calls = [ledger["calls"][i - 1] for i in indexes]
        if len(indexes) != row["model_calls"] or any(
            c["context"] != {"task": case["title"], "method": "agent", "call": n}
            or c["status"] != "confirmed" for n, c in enumerate(calls, 1)
        ):
            raise ValueError("Model request identity or usage not confirmed")
        allocation.extend(indexes)
        rejected = [e for e in row["tool_rejections"] if e["payload"].get("error") == "python_syntax_error"]
        results.append({"case": name, "repository": case["repository"], "result": row["status"],
                        "old_agent_fixed": prior[name]["agent"]["result"] == "succeeded",
                        "failure_category": row["failure_category"], "model_calls": len(indexes),
                        "tokens": sum(c["usage"]["total_tokens"] for c in calls),
                        "tariff_yuan": sum(c["tariff_yuan"] for c in calls),
                        "syntax_rejections": len(rejected)})
    if allocation != list(range(1, len(ledger["calls"]) + 1)):
        raise ValueError("Duplicate, missing or unordered ledger call")
    usage_tokens = sum(c["usage"]["total_tokens"] for c in ledger["calls"])
    if (sum(c.get("tokens", 0) for c in results) != usage_tokens
            or not math.isclose(sum(c.get("tariff_yuan", 0) for c in results),
                                ledger["summary"]["tariff_yuan"], abs_tol=1e-8)
            or ledger["summary"]["cap_liability_yuan"] > CAP):
        raise ValueError("Release totals do not reconcile with the ledger")
    paired = [r for r in results if r.get("model_calls", 0) > 0]
    return {"study": STUDY, "runtime_sha256": RUNTIME, "prior_report_sha256": PRIOR_FILE,
            "model": "deepseek-flash", "total_tokens": usage_tokens, "paired": paired_comparison(paired),
            "frozen_cases": len(cases), "verified_fixes": sum(c["result"] == "succeeded" for c in results),
            "syntax_rejections": sum(c.get("syntax_rejections", 0) for c in results),
            "cost": ledger["summary"], "cases": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "run", "report"])
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args()
    if args.action == "check":
        print("Registered cases:", len(frozen_inputs()[1]))
    elif args.data_dir is None:
        parser.error("--data-dir required")
    elif args.action == "run":
        run(args.data_dir, args.cache_dir)
    else:
        print(json.dumps(report(args.data_dir), indent=2))
