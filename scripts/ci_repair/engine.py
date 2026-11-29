"""Create a verified CI proposal using the normal imported-project, syntax and approval path."""
import base64
import hashlib
import json
from pathlib import Path
import uuid

from patchtrail.config import Settings
from patchtrail.metering import Meter
from patchtrail.service import RunService
from scripts.benchmark_quixbugs import MeteredAgent
from scripts.ci_repair.profiles import PROFILES, project_source, splice, validate_source_delta


IMAGE = "docker.io/library/python@sha256:1148dbb014615300fa7e713b2f94f550c0d1c69780c0805f84f093ceee34dd0b"
CAP_YUAN = 1


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class ReferenceProvider:
    label = "CI acceptance only: trusted default-branch reference"

    def __init__(self, reference):
        self.reference = reference

    def complete(self, messages, task, call_number, remaining_seconds):
        args = {"path": "subject.py", "content": self.reference,
                "explanation": "Replay the registered default-branch implementation for pipeline acceptance."}
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": "reference-proposal", "type": "function", "function": {
                "name": "propose_patch", "arguments": json.dumps(args)}}]}, {}


def repair(repo, head_sha, source, reference, directory, mode, *, api_key="", container="docker", runner=None):
    profile = PROFILES[repo]
    validate_source_delta(source, reference, profile)
    if mode not in {"reference", "deepseek"} or (mode == "deepseek" and not api_key):
        raise ValueError("Select reference replay or supply the dedicated CI model credential")
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    fixture = directory / "input"
    (fixture / "tests").mkdir(parents=True)
    files = {"subject.py": project_source(source, profile), "tests/__init__.py": "",
             "tests/test_contract.py": profile.tests}
    for path, content in files.items():
        (fixture / path).write_bytes(content.encode())
    manifest = {"schema_version": 1, "project_name": "owned-ci-contract", "title": "Owned CI regression",
                "description": profile.description, "check_profile": "unittest", "test_paths": ["tests"],
                "files": sorted(files), "editable_files": ["subject.py"],
                "tags": ["ci"], "provenance": repo + "@" + head_sha}
    settings = Settings(data_dir=directory / "runtime", api_key=api_key or "offline-reference",
                        provider_kind="deepseek", compatible_api_key="", model="deepseek-flash",
                        base_url="https://api.deepseek.com", container_binary=container,
                        container_image=IMAGE, public_demo=False, model_options={})
    meter = None
    if mode == "deepseek":
        meter = Meter(directory / "calls.json", api_key, cap_yuan=CAP_YUAN, maximum_cap_yuan=CAP_YUAN,
                      record_content=False)
        provider = MeteredAgent(settings, meter)
    else:
        provider = ReferenceProvider(project_source(reference, profile))
    service = RunService(settings, runner=runner, provider=provider, dispatch=False)
    try:
        task = service.catalog.import_project(fixture, manifest)
        flight = service.preflight(task["id"])
        if not flight["eligible"] or not flight["check"]["complete"]:
            raise ValueError("Trusted contract did not reproduce a complete failing baseline; no request dispatched")
        row = service.create(task["id"], "live", uuid.uuid4().hex, flight["preflight_id"])
        service.diagnose(row["id"])
        candidate = service.store.get_run(row["id"])
        if candidate["state"] != "awaiting_approval":
            raise ValueError("No verified proposal can be published: " + str(candidate.get("stop_reason")))
        proposal = candidate["proposal"]
        changes = proposal.get("files") or [proposal]
        if len(changes) != 1 or changes[0]["path"] != "subject.py":
            raise ValueError("Expected one replacement for the registered source")
        updated = splice(source, changes[0]["content"], profile)
        service.approve(row["id"], proposal["digest"], candidate["version"])
        service.verify(row["id"])
        verified = service.store.get_run(row["id"])
        result = verified.get("result") or {}
        before = flight["check"]
        if (verified["state"] != "succeeded" or not result.get("complete") or not result.get("passed")
                or before.get("tests_run") != result.get("tests_run") or result.get("tests_run", 0) <= 0
                or before["completion_report"]["skipped"] != result["completion_report"]["skipped"]):
            raise ValueError("The original contract did not pass with unchanged test collection")
        usage = meter.summary() if meter else {"confirmed_calls": 0, "tariff_yuan": 0, "unknown_calls": 0}
        if usage["unknown_calls"]:
            raise ValueError("A model outcome is unknown; stop for inspection")
        return {"repository": repo, "failed_sha": head_sha, "path": profile.path, "mode": mode,
                "source_sha256": sha(source), "patched_sha256": sha(updated), "run_id": row["id"],
                "proposal_digest": proposal["digest"], "approved_version": candidate["version"],
                "baseline_tests": before["tests_run"], "baseline_failed": before["completion_report"]["failed"],
                "verified_tests": result["tests_run"], "model_calls": usage["confirmed_calls"],
                "estimated_yuan": usage["tariff_yuan"], "replacement_b64": base64.b64encode(updated.encode()).decode()}
    finally:
        service.close()
