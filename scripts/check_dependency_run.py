"""Audit the completed, three-task operator experiment offline and emit only public aggregates."""
import argparse
from collections import Counter
from dataclasses import fields
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from patchtrail.pytest_contract import PytestContract
from patchtrail.sandbox import CheckResult
from patchtrail.workspace import tree_hash
from scripts.benchmark_real_bugs import fingerprint
from scripts.check_quixbugs_benchmark import PEAK, OFFPEAK, USAGE

CATEGORIES = {"budget_exhausted", "unknown_model_outcome", "cost_cap", "model_error", "no_patch_proposal",
              "patch_failed_tests", "verification_unconfirmed", "unauthorized_or_invalid_patch_rejected",
              "proposal_syntax_unconfirmed", "test_contract_mismatch", "runtime_error", "time_budget",
              "verifier_failed", "context_budget", "sandbox_unavailable", "verification_contract"}


def require(condition, label):
    if not condition:
        raise ValueError("Audit failed: " + label)


def load(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def money_equal(a, b):
    return abs(Decimal(str(a)) - Decimal(str(b))) < Decimal("0.000000001")


def charge(usage, rates):
    return (usage["prompt_cache_hit_tokens"] * rates["cache_hit"]
            + usage["prompt_cache_miss_tokens"] * rates["cache_miss"]
            + usage["completion_tokens"] * rates["output"]) / Decimal(1_000_000)


def raw_check(value):
    return CheckResult(**{f.name: value[f.name] for f in fields(CheckResult)})


def audit(plan_path, directory):
    paths = {name: directory / (name + ".json") for name in ("results", "calls")}
    paths["frozen_plan"] = plan_path
    out, ledger, plan = (load(paths[n]) for n in ("results", "calls", "frozen_plan"))
    require(out["state"] in {"completed", "stopped", "interrupted"}, "nonterminal batch")
    require(out["plan_sha256"] == plan["plan_sha256"] == fingerprint(
        {k: v for k, v in plan.items() if k != "plan_sha256"}), "plan identity")
    require(plan["external_model_calls"] == 0 and ledger["model"] == plan["model"] == "deepseek-flash", "model")
    registry = Path(__file__).resolve().parents[1] / "deploy/dependency-repos/cases.json"
    require(file_hash(registry) == plan["environment"]["registry_sha256"], "registered case descriptions")
    task_titles = {case["name"]: case["title"] for case in load(registry)}
    identities = [row["identity"] for row in plan["cases"]]
    require([i["name"] for i in identities] == [row["name"] for row in out["cases"]] and len(identities) == 3,
            "frozen task set and order")
    require(0 < Decimal(str(ledger["cap_yuan"])) <= Decimal(str(plan["planned_maximum_cap_yuan"])) <= 2, "cap")
    calls = ledger["calls"]
    tariff_total, liability, unresolved = Decimal(0), Decimal(0), Decimal(0)
    models, all_usage = Counter(), Counter()
    unknown_count = 0
    for n, call in enumerate(calls, 1):
        require(call["index"] == n and call["context"]["method"] == "agent", "dispatch index")
        rq = call["request"]
        require(fingerprint(rq) == call["request_sha256"] and rq["model"] == ledger["model"], "request identity")
        budget = rq["max_tokens"]
        require(type(budget) is int and 1 <= budget <= 4096, "output limit")
        size = len(json.dumps(rq, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())
        reserve = ((size + 4096) * PEAK["cache_miss"] + budget * PEAK["output"]) / Decimal(1_000_000)
        require(money_equal(reserve, call["estimate"]["reservation_peak_yuan"])
                and liability + reserve <= Decimal(str(ledger["cap_yuan"])), "pre-dispatch reservation")
        if call["status"] != "confirmed":
            require(call["status"] in {"pending", "unknown"} and n == len(calls) and out["state"] != "completed",
                    "unresolved dispatch")
            unknown_count += 1
            unresolved += reserve
            liability += reserve
            continue
        resp = call["response"]
        model = resp.get("model")
        if model is not None:
            require(isinstance(model, str) and re.fullmatch(
                r"deepseek(?:[-.](?:v?\d+(?:\.\d+)*|r\d+|flash|chat|reasoner|pro|lite|preview|exp|beta)){1,8}", model, re.I),
                "unrecognized response model metadata")
            models[model] += 1
        u = {k: resp["usage"][k] for k in USAGE if k != "prompt_cache_miss_tokens"}
        u["prompt_cache_miss_tokens"] = u["prompt_tokens"] - u["prompt_cache_hit_tokens"]
        require(all(type(v) is int and v >= 0 for v in u.values()) and u == call["usage"]
                and u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
                and u["completion_tokens"] <= budget, "usage")
        when = datetime.fromisoformat(call["started_at_utc"]).astimezone(ZoneInfo("Asia/Shanghai"))
        rates = PEAK if when.weekday() < 5 and (9 <= when.hour < 12 or 14 <= when.hour < 18) else OFFPEAK
        fee, peak = charge(u, rates), charge(u, PEAK)
        require(money_equal(fee, call["tariff_yuan"]) and money_equal(peak, call["conservative_peak_yuan"])
                and peak <= reserve, "estimated tariff")
        all_usage.update(u)
        tariff_total += fee
        liability += peak
    for summary in [ledger["summary"], out["cost"]]:
        require(summary["dispatched_calls"] == len(calls) and summary["unknown_calls"] == unknown_count
                and summary["confirmed_calls"] == len(calls) - unknown_count, "ledger totals")
        for k, value in [("cap_liability_yuan", liability), ("tariff_yuan", tariff_total),
                         ("unresolved_reserved_yuan", unresolved), ("cap_yuan", ledger["cap_yuan"])]:
            require(money_equal(value, summary[k]), "aggregate budget")
        if out["state"] != "interrupted":
            require(summary["stopped"] is (out["state"] == "stopped"), "stop state")
    consumed, results = [], []
    for record, identity in zip(out["cases"], identities, strict=True):
        name = identity["name"]
        require(re.fullmatch("[a-z0-9-]+", name), "case name")
        folder = directory / name
        paths[name + "_baseline"] = folder / "baseline.json"
        before = load(paths[name + "_baseline"])
        contract = PytestContract(**{k: tuple(v) for k, v in identity["test_contract"].items()})
        require(before["eligible"] and contract.matches(raw_check(before["check"]), repaired=False)
                and before["source_hash"] == tree_hash(directory / "sources" / name) == identity["source_hash"],
                "paid parent test contract")
        public = {"name": name, "status": record["status"], "before": before["check"]["completion_report"]["node_outcomes"]}
        if record["status"] == "not_run":
            require(out["state"] != "completed", "missing task in completed run")
            results.append(public)
            continue
        require(record["status"] in {"succeeded", "failed"}, "method lacks a complete accounting row")
        paths[name + "_agent"] = folder / "agent.json"
        detail = load(paths[name + "_agent"])
        run = detail["run"]
        require(run["state"] == record["status"] == detail["status"], "agent outcome")
        indexes = detail["call_indexes"]
        consumed.extend(indexes)
        require(len(indexes) <= 8 and len(indexes) == record["model_calls"] == detail["model_calls"], "agent call count")
        selected = [calls[i - 1] for i in indexes]
        for pos, call in enumerate(selected, 1):
            require(call["context"] == {"task": task_titles[name], "method": "agent", "call": pos}, "task call attribution")
        usage = Counter()
        for call in selected:
            if call["status"] == "confirmed":
                usage.update(call["usage"])
        unknown = sum(c["status"] != "confirmed" for c in selected)
        fee = sum((Decimal(str(c["tariff_yuan"])) for c in selected if c["status"] == "confirmed"), Decimal(0))
        require(usage == Counter(record["usage"]) == Counter(detail["usage"]) and
                unknown == record["unknown_calls"] == detail["unknown_calls"] and
                money_equal(fee, record["tariff_yuan"]) and money_equal(fee, detail["tariff_yuan"]), "case usage")
        category = detail.get("failure_category")
        require(category == record.get("failure_category"), "failure category")
        check = run.get("result") or {}
        approval = detail.get("approval")
        if approval:
            prop = run["proposal"]
            require(prop["digest"] == fingerprint({k: v for k, v in prop.items() if k not in {"digest", "explanation"}})
                    and prop["digest"] == approval["proposal_digest"] == run["checkpoint"]["approval"]["digest"]
                    and approval["http_status"] == 200 and approval["human_review"] is False
                    and approval["expected_version"] == run["checkpoint"]["approval"]["from_version"],
                    "exact proposal authorization")
        if record["status"] == "succeeded":
            require(approval and indexes and not unknown and contract.matches(raw_check(check), repaired=True)
                    and check["test_contract_matched"] and run["stop_reason"] == "verifier_passed", "successful repair")
        elif "output" in check:
            require(not contract.matches(raw_check(check), repaired=True), "unexpected passing repair")
        public["automated_exact_approval"] = bool(approval)
        if "completion_report" in check and isinstance(check["completion_report"], dict):
            shown = check["completion_report"].get("node_outcomes", {})
            require(set(shown) <= set(contract.fail_to_pass + contract.pass_to_pass)
                    and all(v in {"passed", "failed", "skipped"} for v in shown.values()), "verification nodes")
            public["after"] = shown
        public.update(confirmed_tokens=dict(usage), calls=len(indexes), unknown_calls=unknown, estimated_yuan=float(fee),
                      failure_category=category if category in CATEGORIES else "other_recorded_failure" if category else None)
        results.append(public)
    require(consumed == list(range(1, len(calls) + 1)), "unattributed or duplicated dispatch")
    return {"passed": True, "state": out["state"], "frozen_plan_sha256": plan["plan_sha256"], "model": ledger["model"],
            "confirmed_response_models": dict(models), "fixed": sum(r["status"] == "succeeded" for r in results),
            "frozen_tasks": len(results), "calls": len(calls), "unknown_calls": unknown_count,
            "confirmed_usage": dict(all_usage), "estimated_tariff_yuan": float(tariff_total),
            "cap_yuan": ledger["cap_yuan"], "cap_liability_yuan": float(liability),
            "unknown_reserved_yuan": float(unresolved), "cases": results,
            "source_files_sha256": {label: file_hash(p) for label, p in sorted(paths.items())}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        public = audit(args.plan, args.data_dir)
    except (ValueError, OSError, KeyError, TypeError, IndexError, ArithmeticError):
        parser.exit(2, "Independent audit did not confirm this terminal run.\n")
    print(json.dumps(public, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
