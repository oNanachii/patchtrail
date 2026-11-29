"""Materialize pinned, operator-only functional regressions without running upstream code."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from patchtrail.projects import normalize_manifest  # noqa: E402
from patchtrail.workspace import MAX_FILE_BYTES, MAX_TREE_BYTES, WorkspaceError  # noqa: E402
from scripts.benchmark_quixbugs_data import _safe_directory, _write_once  # noqa: E402

CATALOG = ROOT / "artifacts/real-bugs-candidates.json"


class CandidateError(ValueError):
    """An inherent mismatch with the fixed product or upstream layout."""


def _git(repo, *args, data=None):
    command = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
               "-c", "credential.helper=", "-c", "fetch.recurseSubmodules=false",
               "-C", str(repo), *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(command, input=data, capture_output=True, check=True,
                          timeout=120, env=env).stdout


def _pinned_history(cache, row):
    name = row["repository"]
    fix, base = row["fix_commit"], row["base_commit"]
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
            or not all(re.fullmatch(r"[0-9a-f]{40}", revision) for revision in (fix, base))):
        raise ValueError("Invalid pinned repository or revision")
    repo = _safe_directory(cache / (name.replace("/", "--") + ".git"))
    if not (repo / "HEAD").exists():
        _git(repo, "init", "--bare", "--quiet")
    if _git(repo, "rev-parse", "--is-bare-repository").strip() != b"true":
        raise ValueError("The benchmark cache must contain bare repositories")
    try:
        chain = _git(repo, "cat-file", "-p", fix)
        _git(repo, "cat-file", "-e", base + "^{tree}")
    except subprocess.CalledProcessError:
        # Only the hard-coded public GitHub commit is fetched; never check out or run hooks.
        _git(repo, "fetch", "--depth=2", "--no-tags", "--no-recurse-submodules",
             "https://github.com/" + name + ".git", fix)
        chain = _git(repo, "cat-file", "-p", fix)
    headers = chain.split(b"\n\n", 1)[0].splitlines()
    parents = [line.split()[1].decode("ascii") for line in headers if line.startswith(b"parent ")]
    if parents != [base]:
        raise ValueError("The fix is not a single-parent commit on the pinned base")
    return repo


def _matches(path, selectors):
    return any(path == prefix or path.startswith(prefix + "/") for prefix in selectors)


def _tree(repo, revision):
    files = {}
    for entry in _git(repo, "ls-tree", "-r", "-l", "-z", revision).split(b"\0"):
        if entry:
            fields, name = entry.split(b"\t", 1)
            mode, kind, digest, size = fields.split()
            files[name.decode("utf-8")] = (mode, kind, digest, int(size) if size != b"-" else 0)
    return files


def _blobs(repo, entries):
    objects = {}
    for path, (mode, kind, digest, size) in entries.items():
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise CandidateError("Unsupported symlink or non-regular input: " + path)
        if size > MAX_FILE_BYTES:
            raise CandidateError("128 KiB per-file import limit exceeded: " + path)
        objects[digest] = size
    if sum(size for mode, kind, digest, size in entries.values()) > MAX_TREE_BYTES:
        raise CandidateError("2 MiB total import limit exceeded")
    stream = _git(repo, "cat-file", "--batch", data=b"".join(key + b"\n" for key in objects))
    values = {}
    pos = 0
    for expected, size in objects.items():
        end = stream.index(b"\n", pos)
        oid, kind, count = stream[pos:end].split()
        start = end + 1
        if (oid != expected or kind != b"blob" or int(count) != size
                or stream[start+size:start+size+1] != b"\n"):
            raise ValueError("git object stream mismatches pinned input")
        values[oid] = stream[start:start + size]
        pos = start + size + 1
    return {path: values[entry[2]] for path, entry in entries.items()}


def _output_path(path, layout):
    return layout["map"].get(path, path.removeprefix(layout["strip"]))


def _build(row, layout, repo, destination):
    base, fix = (_tree(repo, row[key]) for key in ("base_commit", "fix_commit"))
    def ignored(path):
        return (path in layout["omit"] or path.endswith(".pyi")
                or PurePosixPath(path).name == "py.typed")
    def source(path):
        return _matches(path, layout["source"]) and not _matches(path, layout["tests"]) and not ignored(path)
    source_paths = {path for path in base.keys() | fix.keys() if source(path)}
    edits = sorted(path for path in source_paths if base.get(path) != fix.get(path))
    if not edits or any(path not in base or path not in fix for path in edits):
        raise CandidateError("The reference changes the source inventory or has no source edit")
    if not any(_matches(path, layout["tests"]) and base.get(path) != fix.get(path)
               for path in base.keys() | fix.keys()):
        raise CandidateError("No test changes in the upstream repair")
    for support in layout["support"]:
        if support not in fix:
            raise CandidateError("Required support or license file missing: " + support)
    entries = {path: base[path] for path in sorted(source_paths)}
    entries.update({path: entry for path, entry in fix.items()
                    if not ignored(path) and (_matches(path, layout["tests"])
                                              or path in layout["support"])})
    mapped = {_output_path(path, layout): entry for path, entry in entries.items()}
    if len(mapped) != len(entries):
        raise CandidateError("Upstream layout mapping collides")
    editable = [_output_path(path, layout) for path in edits]
    manifest = {
        "schema_version": 1, "project_name": row["name"], "title": row["name"],
        "description": "Repair the editable implementation so that the full read-only upstream unit tests pass.",
        "check_profile": "pytest", "test_paths": layout["selectors"],
        "files": sorted(mapped), "editable_files": editable,
        "tags": ["benchmark", "real-bug", "python"],
        "provenance": "Upstream: https://github.com/" + row["repository"] + "; " + layout["license"],
    }
    normalize_manifest(manifest)
    original = _blobs(repo, mapped)
    fixed = _blobs(repo, {_output_path(path, layout): fix[path] for path in edits})
    if any(b"\0" in content for content in (*original.values(), *fixed.values())):
        raise CandidateError("A binary input is incompatible with the text import profile")
    for content in (*original.values(), *fixed.values()):
        content.decode("utf-8")
    task_dir = destination / row["name"]
    source_dir = task_dir / "source"
    gold_dir = task_dir / "reference"
    for path, blob in original.items():
        _write_once(source_dir / path, blob, editable=path in editable)
    for path, blob in fixed.items():
        _write_once(gold_dir / path, blob)
    manifest_path = task_dir / "manifest.json"
    _write_once(manifest_path, (json.dumps(manifest, sort_keys=True) + "\n").encode())
    return {**row, "license": layout["license"], "source_dir": str(source_dir),
            "manifest_path": str(manifest_path), "manifest": manifest,
            "implementation_files": sorted(_output_path(path, layout) for path in source_paths
                                           if path.endswith(".py")),
            "gold_files": {path: str(gold_dir / path) for path in fixed},
            "files_sha256": {path: hashlib.sha256(blob).hexdigest() for path, blob in original.items()},
            "gold_sha256": {path: hashlib.sha256(blob).hexdigest() for path, blob in fixed.items()}}


def prepare_dataset(data_dir, cache_dir=None):
    """Return converted candidates and structural exclusions. Network failures propagate."""
    destination = _safe_directory(Path(data_dir) / "real-bugs" / "candidates")
    cache = _safe_directory(cache_dir or (Path(data_dir) / "real-bugs" / "upstream"))
    spec = json.loads(CATALOG.read_text())
    tasks, skipped = [], []
    for row in spec["candidates"]:
        layout = spec["repositories"][row["repository"]]
        reason = row.get("reason")
        if not reason:
            repo = _pinned_history(cache, row)
            try:
                tasks.append(_build(row, layout, repo, destination))
            except (CandidateError, WorkspaceError, UnicodeDecodeError) as error:
                reason = str(error)
        if reason:
            skipped.append({**row, "license": layout["license"], "reason": reason})
    return {"schema_version": 1, "tasks": tasks, "skipped": skipped}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args()
    dataset = prepare_dataset(args.data_dir, args.cache_dir)
    print(json.dumps({"converted": len(dataset["tasks"]), "skipped": dataset["skipped"]}, indent=2))
