"""Exercise correctable syntax feedback and exact approval in the two fixed OCI profiles."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from patchtrail.api import create_app
from patchtrail.config import Settings, runtime_code_hash
from patchtrail.sandbox import DockerRunner
from patchtrail.service import RunService
from patchtrail.storage import StoreConflict
from patchtrail.tasks import get_task
from patchtrail.workspace import tree_hash
from scripts.benchmark_quixbugs import approve_http


class CorrectAfterFeedback:
    label = "Local syntax acceptance script"

    def __init__(self, fixes):
        self.fixes = fixes
        self.feedback = None

    def complete(self, messages, task, call_number, remaining_seconds):
        files = [dict(path=path, content=content) for path, content in self.fixes.items()]
        if call_number == 1:
            files[-1]["content"] = "def modified():\n    return (\n"
        elif call_number == 2:
            self.feedback = json.loads(messages[-1]["content"])
            assert self.feedback["error"] == "python_syntax_error"
            assert self.feedback["files"] == [
                {
                    "path": files[-1]["path"],
                    "category": "SyntaxError",
                    "line": 2,
                    "detail": "unclosed delimiter",
                }
            ]
        else:
            raise AssertionError("Unexpected extra provider call")
        if len(files) == 1:
            name, args = "propose_patch", dict(files[0])
        else:
            name, args = "propose_patch_bundle", {"files": files}
        args["explanation"] = "Local regression-control proposal."
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"proposal-{call_number}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        }, {}


def paired_fixture(service, directory):
    source = directory / "pytest-source"
    source.mkdir()
    for name, content in {
        "left.py": "VALUE = 0\n",
        "right.py": "VALUE = 0\n",
        "test_values.py": (
            "import left, right\n"
            "def test_left(): assert left.VALUE == 1\n"
            "def test_right(): assert right.VALUE == 2\n"
        ),
    }.items():
        (source / name).write_text(content)
    meta = service.catalog.import_project(
        source,
        {
            "schema_version": 1,
            "project_name": "syntax-pair",
            "title": "Two numeric values",
            "description": "Restore both values.",
            "files": ["left.py", "right.py", "test_values.py"],
            "editable_files": ["left.py", "right.py"],
            "check_profile": "pytest",
            "test_paths": ["test_values.py"],
            "tags": ["demo"],
            "provenance": "Authored local acceptance fixture.",
        },
    )
    return service.resolve_task(meta["id"]), {"left.py": "VALUE = 1\n", "right.py": "VALUE = 2\n"}


def exercise(service, app, task, fixes):
    provider = CorrectAfterFeedback(fixes)
    service.provider = provider
    preflight = service.preflight(task.id)
    assert preflight["eligible"] and preflight["check"]["complete"]
    row = service.create(task.id, "live", "syntax-" + uuid.uuid4().hex, preflight["preflight_id"])
    service.diagnose(row["id"])
    proposed = service.store.get_run(row["id"])
    assert proposed["state"] == "awaiting_approval" and provider.feedback
    events = service.store.events(row["id"])
    assert [e["payload"]["error"] for e in events if e["kind"] == "tool_rejected"] == [
        "python_syntax_error"
    ]
    assert (
        tree_hash(service.settings.data_dir / "workspaces" / row["id"]) == preflight["source_hash"]
    )
    try:
        service.approve(row["id"], "0" * 64, proposed["version"])
    except StoreConflict:
        pass
    else:
        raise AssertionError("Wrong digest accepted")
    approval = approve_http(app, service.settings.admin_token, proposed)
    service.verify(row["id"])
    final = service.store.get_run(row["id"])
    assert (
        final["state"] == "succeeded" and final["result"]["passed"] and final["result"]["complete"]
    )
    assert final["checkpoint"]["calls"] == 2 and final["checkpoint"]["steps"] == 2
    return {
        "input_proposals": 2,
        "external_model_calls": 0,
        "invalid_feedback": provider.feedback["files"],
        "changed_files": len(fixes),
        "wrong_digest_rejected": True,
        "approval_http_status": approval["http_status"],
        "baseline_tests": preflight["check"]["tests_run"],
        "verified_tests": final["result"]["tests_run"],
        "baseline_failures": preflight["check"]["completion_report"]["failed"],
        "final_failures": final["result"]["completion_report"]["failed"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container-bin", default="podman")
    parser.add_argument("--unittest-image", required=True)
    parser.add_argument("--pytest-image", required=True)
    parser.add_argument(
        "--tmp-parent", type=Path, required=True, help="Directory shared with the local OCI VM"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    def inspect(image):
        return subprocess.check_output(
            [args.container_bin, "image", "inspect", "--format", "{{.Id}}", image],
            text=True,
            timeout=15,
        ).strip()

    images = {"unittest": inspect(args.unittest_image), "pytest": inspect(args.pytest_image)}
    evidence = {"runtime_sha256": runtime_code_hash(), "images": images, "external_model_calls": 0}
    with TemporaryDirectory(dir=args.tmp_parent, prefix="patchtrail-syntax-") as tmp:
        directory = Path(tmp)
        settings = Settings(
            data_dir=directory / "runtime",
            api_key="offline-placeholder",
            admin_token=uuid.uuid4().hex,
            provider_kind="deepseek",
            public_demo=False,
            container_binary=args.container_bin,
            container_image=images["unittest"],
            pytest_image=images["pytest"],
            max_calls=2,
            max_steps=2,
        )
        with closing(RunService(settings, dispatch=False)) as service:
            app = create_app(service, load_project_env=False)
            unit = get_task("quantity-shortfall")
            evidence["unittest"] = exercise(service, app, unit, {unit.demo_path: unit.demo_content})
            pytest_task, fixes = paired_fixture(service, directory)
            evidence["pytest"] = exercise(service, app, pytest_task, fixes)
            content = 'raise RuntimeError("If imported, the syntax check would fail.")\n'
            files = [
                {
                    "path": "top_level.py",
                    "content": content,
                    "new_sha256": hashlib.sha256(content.encode()).hexdigest(),
                }
            ]
            assert (
                DockerRunner(args.container_bin, images["pytest"]).check_python_syntax(files) == []
            )
            evidence["top_level_raise_compiled_without_execution"] = True
    args.output.write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
