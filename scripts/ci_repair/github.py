"""GitHub handoff for failed, owner-pushed CI runs in the two explicitly supported repos."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

from scripts.ci_repair.profiles import PROFILES, project_source, splice, validate_source_delta

HEX = re.compile(r"[0-9a-f]{40}")
OWNER = "oNanachii"
PREFIX = "patchtrail-ci/"
WORKFLOW = ".github/workflows/ci.yml"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, repo, token):
        if repo not in PROFILES or not token:
            raise ValueError("Expected an authorized repository and GitHub token")
        self.base = f"https://api.github.com/repos/{repo}"
        self.token = token
        self.opener = build_opener(NoRedirect())

    def api(self, method, path, data=None, *, missing=False):
        headers = {"Accept": "application/vnd.github+json", "Content-Type": "application/json",
                   "Authorization": "Bearer " + self.token,
                   "User-Agent": "PatchTrail-owned-CI", "X-GitHub-Api-Version": "2026-03-10"}
        request = Request(self.base + "/" + path,
                          data=json.dumps(data).encode() if data is not None else None,
                          method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read(2_000_001)
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            raise RuntimeError(f"GitHub {method} {path.split('?')[0]} returned HTTP {exc.code}") from None
        if len(raw) > 2_000_000:
            raise ValueError("GitHub response limit exceeded")
        return json.loads(raw) if raw else {}


def require(value, message):
    if not value:
        raise ValueError(message)


def qualified(event, repo):
    run = event["workflow_run"]
    require(repo in PROFILES and event["action"] == "completed"
            and event["repository"]["full_name"] == repo
            and run["head_repository"]["full_name"] == repo
            and run["event"] == "push" and run["conclusion"] == "failure"
            and run["status"] == "completed" and run["name"] == "CI" and run["path"] == WORKFLOW
            and run["actor"]["login"] == OWNER
            and (not run.get("triggering_actor") or run["triggering_actor"]["login"] == OWNER),
            "This event is not an opted-in, owner-pushed CI failure")
    branch, head = run["head_branch"], run["head_sha"]
    require(re.fullmatch(PREFIX + r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", branch)
            and HEX.fullmatch(head) and type(run["id"]) is int and run["id"] > 0
            and type(run["run_attempt"]) is int and run["run_attempt"] > 0, "Invalid failure identity")
    default = event["repository"]["default_branch"]
    require(default == "main" and branch != default, "Unsupported default or failed branch")
    suffix = hashlib.sha256((branch + "\n" + head).encode()).hexdigest()[:24]
    return {"repository": repo, "branch": branch, "head_sha": head, "default": default,
            "ci_run_id": run["id"], "ci_attempt": run["run_attempt"],
            "repair_branch": "patchtrail-proposal/" + suffix}


def authorized_provider(identity, mode, paid_ref):
    require(mode in {"deepseek", "reference"}, "Unknown provider")
    if mode == "deepseek":
        require(paid_ref == identity["branch"] + "@" + identity["head_sha"],
                "This branch and commit are outside the registered paid attempt")


def branch_head(api, branch, *, missing=False):
    ref = api.api("GET", "git/ref/heads/" + quote(branch, safe="/"), missing=missing)
    if ref is None:
        return None
    require(ref["ref"] == "refs/heads/" + branch and ref["object"]["type"] == "commit"
            and HEX.fullmatch(ref["object"]["sha"]), "Branch does not point to an exact commit")
    return ref["object"]["sha"]


def source_at(api, path, revision):
    item = api.api("GET", "contents/" + path + "?" + urlencode({"ref": revision}))
    require(item["type"] == "file" and item["path"] == path and item["encoding"] == "base64"
            and 0 < item["size"] <= 96 * 1024, "Expected a bounded source blob")
    data = base64.b64decode("".join(item["content"].split()), validate=True)
    git_hash = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    require(len(data) == item["size"] and git_hash == item["sha"] and b"\0" not in data,
            "Source blob does not match the Git tree")
    return data.decode("utf-8")


def inputs(api, identity):
    profile = PROFILES[identity["repository"]]
    head = identity["head_sha"]
    require(branch_head(api, identity["branch"]) == head, "Failed branch has moved")
    base = branch_head(api, identity["default"])
    comparison = api.api("GET", f"compare/{base}...{head}?per_page=1")
    files = comparison.get("files", [])
    require(comparison["merge_base_commit"]["sha"] == base and comparison["status"] == "ahead"
            and len(files) == 1 and files[0]["filename"] == profile.path
            and files[0]["status"] == "modified", "Branch must only change the registered function")
    attempt = f"actions/runs/{identity['ci_run_id']}/attempts/{identity['ci_attempt']}"
    real_run = api.api("GET", attempt)
    require(real_run["triggering_actor"]["login"] == OWNER and real_run["actor"]["login"] == OWNER
            and real_run["head_repository"]["full_name"] == identity["repository"]
            and real_run["head_sha"] == head and real_run["head_branch"] == identity["branch"]
            and real_run["run_attempt"] == identity["ci_attempt"] and real_run["id"] == identity["ci_run_id"]
            and real_run["event"] == "push" and real_run["path"] == WORKFLOW
            and real_run["status"] == "completed" and real_run["conclusion"] == "failure",
            "The authoritative failed workflow attempt does not match this event")
    jobs = api.api("GET", attempt + "/jobs?per_page=100")
    require(any(j["name"] == "verify" and j["conclusion"] == "failure"
                and any(s["name"] == profile.failed_step and s["conclusion"] == "failure"
                        for s in j.get("steps", [])) for j in jobs["jobs"]),
            "Failed run has no failed registered Python unit test step")
    failed = source_at(api, profile.path, head)
    reference = source_at(api, profile.path, base)
    validate_source_delta(failed, reference, profile)
    return failed, reference


def claim(api, identity):
    inputs(api, identity)
    branch = identity["repair_branch"]
    if branch_head(api, branch, missing=True) is not None:
        return False
    # Creating a new ref is atomic. A retry cannot acquire the same paid attempt twice.
    api.api("POST", "git/refs", {"ref": "refs/heads/" + branch, "sha": identity["head_sha"]})
    return True


def publish(api, identity, packet, mode):
    source, _ = inputs(api, identity)
    repo, head, branch = identity["repository"], identity["head_sha"], identity["repair_branch"]
    profile = PROFILES[repo]
    require(all(packet.get(k) == identity[k] for k in ("branch", "ci_run_id", "ci_attempt"))
            and packet["repository"] == repo and packet["failed_sha"] == head and packet["path"] == profile.path
            and packet["mode"] == mode and mode in {"deepseek", "reference"}
            and re.fullmatch("[0-9a-f]{32}", packet["run_id"])
            and re.fullmatch("[0-9a-f]{64}", packet["proposal_digest"])
            and type(packet["approved_version"]) is int and packet["approved_version"] >= 0
            and 0 < packet["baseline_failed"] <= packet["baseline_tests"] == packet["verified_tests"]
            and type(packet["model_calls"]) is int and 0 <= packet["model_calls"] <= 8
            and 0 <= packet["estimated_yuan"] <= 1
            and ((mode == "reference" and packet["model_calls"] == 0 and packet["estimated_yuan"] == 0)
                 or (mode == "deepseek" and packet["model_calls"] > 0)), "Invalid CI verification receipt")
    updated = base64.b64decode(packet["replacement_b64"], validate=True)
    require(0 < len(updated) <= 96 * 1024 and hashlib.sha256(updated).hexdigest() == packet["patched_sha256"]
            and hashlib.sha256(source.encode()).hexdigest() == packet["source_sha256"], "Receipt blob mismatch")
    text = updated.decode("utf-8")
    require(text != source and splice(source, project_source(text, profile), profile) == text,
            "Proposed edit crossed the registered function boundary")
    current = branch_head(api, branch)
    if current == head:
        tree = api.api("GET", "git/commits/" + head)["tree"]["sha"]
        new_tree = api.api("POST", "git/trees", {"base_tree": tree, "tree": [
            {"path": profile.path, "mode": "100644", "type": "blob", "content": text}]})["sha"]
        commit = api.api("POST", "git/commits", {"message": "Repair " + profile.function + " after failed CI",
                                                 "tree": new_tree, "parents": [head]})["sha"]
        require(HEX.fullmatch(commit), "Invalid repair commit")
        api.api("PATCH", "git/refs/heads/" + branch, {"sha": commit, "force": False})
    else:
        diff = api.api("GET", f"compare/{head}...{current}?per_page=1")
        require(diff["ahead_by"] == 1 and diff["behind_by"] == 0 and
                [f["filename"] for f in diff["files"]] == [profile.path]
                and source_at(api, profile.path, current) == text, "Existing repair branch diverged")
        commit = current
    require(branch_head(api, identity["branch"]) == head, "Failed branch moved before PR creation")
    require(branch_head(api, branch) == commit, "Repair branch moved before PR creation")
    title = "Repair " + profile.function + " after failed CI"
    label = "DeepSeek real model" if mode == "deepseek" else "default-branch reference replay (no model call)"
    body = (f"## PatchTrail CI repair\n\n[Failed CI](https://github.com/{repo}/actions/runs/{identity['ci_run_id']}) "
            f"on `{head}` was reproduced in the fixed, network-disabled Python container. "
            f"{packet['baseline_failed']} of {packet['baseline_tests']} contract tests failed before repair. "
            f"After checking proposal digest `{packet['proposal_digest']}` at version "
            f"{packet['approved_version']}, all {packet['verified_tests']} contract tests passed.\n\n"
            f"- PatchTrail run: `{packet['run_id']}`\n- Provider: {label}\n"
            f"- Confirmed calls: {packet['model_calls']}; usage-based cost: CNY {packet['estimated_yuan']:.8f}\n"
            f"- Changed file: `{profile.path}`\n\nThe CI script approved the exact proposal for isolated "
            f"verification. A maintainer reviews the draft and decides whether to merge into `{identity['branch']}`.")
    query = urlencode({"head": OWNER + ":" + branch, "base": identity["branch"], "state": "all"})
    existing = api.api("GET", "pulls?" + query)
    if existing:
        pr = existing[0]
        require(pr["head"]["sha"] == commit and pr["state"] == "open", "Existing PR already closed or changed")
    else:
        pr = api.api("POST", "pulls", {"head": branch, "base": identity["branch"],
                                       "title": title, "body": body, "draft": True})
    query = urlencode({"branch": branch, "event": "workflow_dispatch", "head_sha": commit, "per_page": 1})
    ci = api.api("GET", "actions/workflows/ci.yml/runs?" + query)["workflow_runs"]
    if not ci:
        ci_run = api.api("POST", "actions/workflows/ci.yml/dispatches", {"ref": branch})
    else:
        ci_run = ci[0]
    return {"pr": pr["html_url"], "commit": commit, "ci_run": ci_run.get("html_url")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("claim", "prepare", "propose", "publish"))
    args = parser.parse_args()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    repo = os.environ["GITHUB_REPOSITORY"]
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_run", "Expected workflow_run")
    identity = qualified(event, repo)
    mode = os.environ.get("REPAIR_PROVIDER", "reference")
    authorized_provider(identity, mode, os.environ.get("REGISTERED_PAID_REF", ""))
    temp = Path(os.environ["RUNNER_TEMP"])
    source_path, packet_path = temp/"patchtrail-input.json", temp/"patchtrail-packet.json"
    api = None if args.stage == "propose" else GitHub(repo, os.environ["GH_TOKEN"])
    if args.stage == "claim":
        outcome = claim(api, identity)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as f:
            print("acquired=" + str(outcome).lower(), file=f)
    elif args.stage == "prepare":
        require(branch_head(api, identity["repair_branch"]) == identity["head_sha"], "Claim branch changed")
        failed, reference = inputs(api, identity)
        source_path.write_text(json.dumps({"failed": failed, "reference": reference}))
    elif args.stage == "propose":
        from scripts.ci_repair.engine import repair
        require(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "A retry cannot start a second model attempt")
        material = json.loads(source_path.read_bytes())
        succeeded = False
        try:
            packet = repair(repo, identity["head_sha"], material["failed"], material["reference"],
                            temp/"patchtrail-ci", mode, api_key=os.environ.get("MODEL_KEY", ""))
            packet.update({k: identity[k] for k in ("branch", "ci_run_id", "ci_attempt")})
            packet_path.write_text(json.dumps(packet))
            succeeded = True
        finally:
            ledger = temp/"patchtrail-ci"/"calls.json"
            cost = json.loads(ledger.read_bytes())["summary"] if ledger.is_file() else {}
            fields = ("confirmed_calls", "unknown_calls", "tariff_yuan", "unresolved_reserved_yuan")
            receipt = {k: cost.get(k, 0) for k in fields}
            receipt.update(repository=repo, failed_sha=identity["head_sha"], provider=mode,
                           verified=succeeded, cap_yuan=1 if mode == "deepseek" else 0)
            (temp/"patchtrail-accounting.json").write_text(json.dumps(receipt, indent=2) + "\n")
            print(json.dumps(receipt))
    else:
        packet = json.loads(packet_path.read_bytes())
        receipt = publish(api, identity, packet, mode)
        print(json.dumps(receipt))
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as output:
            print("Verified repair submitted for review: " + receipt["pr"], file=output)
            if receipt["ci_run"]:
                print("\nOriginal CI on the candidate commit: " + receipt["ci_run"], file=output)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, KeyError, OSError) as exc:
        print(f"CI repair stopped: {exc}", file=sys.stderr)
        raise SystemExit(1)
