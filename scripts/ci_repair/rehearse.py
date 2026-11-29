"""Offline acceptance with actual local Git commits and containers, and simulated GitHub endpoints."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from patchtrail.metering import Meter

from scripts.ci_repair.engine import repair
from scripts.ci_repair.github import claim, inputs, publish, qualified
from scripts.ci_repair.profiles import PROFILES, project_source


def git(directory, *args, stdin=None):
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                           "-c", "user.name=PatchTrail local acceptance", "-c", "user.email=acceptance@localhost",
                           "-C", str(directory), *args], input=stdin, capture_output=True, check=True).stdout


class LocalGit:
    """Implement just the GitHub endpoints used by this workflow against a temporary git repository."""
    def __init__(self, directory, repo, source, broken):
        self.directory, self.repo, self.profile = directory, repo, PROFILES[repo]
        self.pr, self.dispatch = None, None
        self.failed_steps = True
        self.branch = "patchtrail-ci/acceptance"
        d, path = self.directory, self.profile.path
        d.mkdir()
        git(d, "init", "-b", "main", "-q")
        (d / path).parent.mkdir(parents=True)
        (d / path).write_bytes(source.encode())
        git(d, "add", path)
        git(d, "commit", "-qm", "Registered unmodified implementation")
        self.base = git(d, "rev-parse", "HEAD").decode().strip()
        git(d, "switch", "-qc", self.branch)
        (d / path).write_bytes(broken.encode())
        git(d, "add", path)
        git(d, "commit", "-qm", "Deliberately introduce an ordinary acceptance regression")
        self.head = git(d, "rev-parse", "HEAD").decode().strip()

    def event(self):
        account = {"login": "oNanachii"}
        return {"action": "completed", "repository": {"full_name": self.repo, "default_branch": "main"},
                "workflow_run": {"event": "push", "conclusion": "failure", "status": "completed",
                                 "head_repository": {"full_name": self.repo}, "actor": account,
                                 "triggering_actor": account, "head_branch": self.branch,
                                 "head_sha": self.head, "id": 123, "run_attempt": 1, "name": "CI",
                                 "path": ".github/workflows/ci.yml"}}

    def api(self, method, path, data=None, *, missing=False):
        parts = urlsplit(path)
        url, query, d = parts.path, parse_qs(parts.query), self.directory
        if method == "GET" and url.startswith("git/ref/heads/"):
            ref = url.removeprefix("git/ref/")
            try:
                commit = git(d, "rev-parse", "--verify", "refs/" + ref).decode().strip()
            except subprocess.CalledProcessError:
                if missing:
                    return None
                raise
            return {"ref": "refs/" + ref, "object": {"sha": commit, "type": "commit"}}
        if method == "GET" and url.startswith("compare/"):
            base, tip = url.removeprefix("compare/").split("...")
            files = git(d, "diff", "--name-only", base, tip).decode().splitlines()
            ahead, behind = [int(x) for x in git(d, "rev-list", "--left-right", "--count", tip + "..." + base).split()]
            return {"merge_base_commit": {"sha": git(d, "merge-base", base, tip).decode().strip()},
                    "status": "ahead" if ahead and not behind else "other", "ahead_by": ahead, "behind_by": behind,
                    "files": [{"filename": f, "status": "modified"} for f in files]}
        if method == "GET" and url.startswith("contents/"):
            filename, revision = url.removeprefix("contents/"), query["ref"][0]
            raw = git(d, "show", revision + ":" + filename)
            return {"path": filename, "type": "file", "size": len(raw), "encoding": "base64",
                    "content": base64.b64encode(raw).decode(),
                    "sha": git(d, "rev-parse", revision + ":" + filename).decode().strip()}
        if method == "GET" and url == "actions/runs/123/attempts/1":
            return self.event()["workflow_run"]
        if method == "GET" and url.endswith("/jobs"):
            return {"jobs": [{"name": "verify", "conclusion": "failure", "steps": [
                {"name": self.profile.failed_step, "conclusion": "failure" if self.failed_steps else "success"}]}]}
        if method == "POST" and url == "git/refs":
            git(d, "update-ref", data["ref"], data["sha"], "0"*40)
            return {}
        if method == "GET" and url.startswith("git/commits/"):
            ref = url.removeprefix("git/commits/")
            return {"tree": {"sha": git(d, "rev-parse", ref+"^{tree}").decode().strip()}}
        if method == "POST" and url == "git/trees":
            entries = data["tree"]
            assert len(entries) == 1 and entries[0]["path"] == self.profile.path
            git(d, "read-tree", data["base_tree"])
            blob = git(d, "hash-object", "-w", "--stdin", stdin=entries[0]["content"].encode()).decode().strip()
            git(d, "update-index", "--cacheinfo", f"100644,{blob},{self.profile.path}")
            return {"sha": git(d, "write-tree").decode().strip()}
        if method == "POST" and url == "git/commits":
            return {"sha": git(d, "commit-tree", data["tree"], "-p", data["parents"][0],
                               "-m", data["message"]).decode().strip()}
        if method == "PATCH" and url.startswith("git/refs/"):
            ref = "refs/" + url.removeprefix("git/refs/")
            assert data["force"] is False
            git(d, "merge-base", "--is-ancestor", ref, data["sha"])
            git(d, "update-ref", ref, data["sha"])
            return {}
        if method == "GET" and url == "pulls":
            return [self.pr] if self.pr else []
        if method == "POST" and url == "pulls":
            assert data["draft"] and data["base"] == self.branch and self.pr is None
            self.pr = {**data, "html_url": "local-draft-1", "state": "open",
                       "head": {"sha": git(d, "rev-parse", data["head"]).decode().strip()}, "source_branch": data["head"]}
            return self.pr
        if method == "GET" and url.endswith("/ci.yml/runs"):
            return {"workflow_runs": [self.dispatch] if self.dispatch else []}
        if method == "POST" and url.endswith("/ci.yml/dispatches"):
            assert self.dispatch is None and data["ref"] == self.pr["source_branch"]
            self.dispatch = {"html_url": "simulated-ci-dispatch"}
            return self.dispatch
        raise AssertionError((method, url))


def mock_billing_case(repo, identity, failed, reference, root, container):
    """Exercise the actual metered provider with a bounded local response and no network transport."""
    def respond(request):
        assert request.url.host == "api.deepseek.com"
        args = {"path": "subject.py", "content": project_source(reference, PROFILES[repo]),
                "explanation": "Local CI metering integration fixture."}
        call = {"id": "fix", "type": "function", "function": {"name": "propose_patch", "arguments": json.dumps(args)}}
        return httpx.Response(200, json={"id": "mock-ci", "model": "deepseek-flash", "choices": [
            {"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 80, "total_tokens": 380, "prompt_cache_hit_tokens": 0}})

    def factory(*args, **kwargs):
        return Meter(*args, **kwargs, transport=httpx.MockTransport(respond))

    with patch("scripts.ci_repair.engine.Meter", side_effect=factory):
        fixture = repair(repo, identity["head_sha"], failed, reference, root/"metered", "deepseek",
                         api_key="local-fixture", container=container)
    assert fixture["model_calls"] == 1 and fixture["estimated_yuan"] > 0 and fixture["verified_tests"] == 2
    return {"confirmed_simulated_calls": fixture["model_calls"], "simulated_tokens": 380,
            "verified_tests": fixture["verified_tests"], "external_requests": 0}


def acceptance_case(repo, upstream, root, container):
    profile = PROFILES[repo]
    revision = git(upstream, "rev-parse", "HEAD").decode().strip()
    original = git(upstream, "show", "HEAD:" + profile.path).decode()
    if profile.class_name:
        old, new = "return sum(service.store.count_runs(active=True) for service in self.services)", "return 6"
    else:
        old, new = "position = (len(ordered) - 1) * quantile", "position = 0.0"
    if original.count(old) != 1:
        raise ValueError("The authored acceptance change needs review against this source revision")
    api = LocalGit(root/"git", repo, original, original.replace(old, new))
    failure = qualified(api.event(), repo)
    assert claim(api, failure) and not claim(api, failure)
    source, reference = inputs(api, failure)
    packet = repair(repo, failure["head_sha"], source, reference, root/"run", "reference", container=container)
    packet.update({k: failure[k] for k in ("branch", "ci_run_id", "ci_attempt")})
    first, second = publish(api, failure, packet, "reference"), publish(api, failure, packet, "reference")
    assert first == second and git(api.directory, "show", first["commit"] + ":" + profile.path).decode() == original
    assert git(api.directory, "rev-parse", "main").decode().strip() == api.base
    metered = mock_billing_case(repo, failure, source, reference, root, container)
    return {"repository": repo, "upstream_revision": revision, "source_path": profile.path,
            "metered_transport_fixture": metered,
            "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "local_failed_commit": api.head, "local_candidate_commit": first["commit"],
            "patchtrail_receipt": {k: v for k, v in packet.items() if k != "replacement_b64"},
            "simulated_draft_prs": 1, "simulated_ci_dispatches": 1, "external_prs_created": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patchtrail", type=Path, required=True)
    parser.add_argument("--textlab", type=Path, required=True)
    parser.add_argument("--container", choices=["podman", "docker"], default="docker")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {"kind": "local CI integration acceptance", "provider": "reference replay",
              "live_model_calls": 0, "remote_github_requests": 0, "cases": []}
    with tempfile.TemporaryDirectory() as tmp:
        for i, (repo, upstream) in enumerate(zip(PROFILES, [args.patchtrail, args.textlab], strict=True)):
            root = Path(tmp)/str(i)
            root.mkdir()
            report["cases"].append(acceptance_case(repo, upstream, root, args.container))
    with args.output.open("x") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    print("Verified two local Git/OCI regressions and two simulated draft publications.")


if __name__ == "__main__":
    main()
