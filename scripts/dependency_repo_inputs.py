"""Operator-owned source snapshots and immutable wheel images for the registered ordinary regressions."""
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from patchtrail.projects import normalize_manifest
from patchtrail.sandbox import DockerRunner
from patchtrail.workspace import MAX_FILES, MAX_FILE_BYTES, MAX_TREE_BYTES
from scripts.benchmark_quixbugs_data import _safe_directory, _write_once

REGISTRY = Path(__file__).resolve().parents[1] / "deploy/dependency-repos"
HEX = re.compile(r"[a-f0-9]{64}\Z")
OWNER_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*\Z")
WHEEL = re.compile(r"([a-z0-9][a-z0-9-]*)==[0-9][a-z0-9.]+(?: --hash=sha256:[0-9a-f]{64})+\Z")


def sha(data):
    return hashlib.sha256(data).hexdigest()


class FixedArchiveRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Only the registered commit URL identifies the expected object.
        if newurl != req.full_url or urlsplit(newurl).hostname != "codeload.github.com":
            raise ValueError("Redirect outside the registered GitHub commit")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextmanager
def exclusive(path):
    if path.is_symlink():
        raise ValueError("Cache lock must be a regular file")
    with path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish_cache_file(path, content):
    """Publish bytes only after a complete write; callers hold the corresponding cache lock."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            temp.chmod(0o444)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def archive_files(data, repository, revision, wanted):
    """Inspect every member. Never extract paths or execute a file from the archive."""
    if len(data) > MAX_TREE_BYTES:
        raise ValueError("Compressed archive exceeds the import limit")
    bound = MAX_TREE_BYTES + MAX_FILES * 3072 + 65536  # tar headers, padding and pax metadata
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        raw = compressed.read(bound + 1)
    if len(raw) > bound:
        raise ValueError("Expanded tar exceeds its limit")
    prefix = repository.split("/")[1] + "-" + revision
    seen, result = set(), {}
    size = file_count = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as bundle:
        for entry in bundle:
            path = PurePosixPath(entry.name)
            if (not path.parts or path.parts[0] != prefix or path.as_posix() != entry.name
                    or ".." in path.parts or "\\" in entry.name or entry.name in seen or len(entry.name) > 512):
                raise ValueError("Unexpected archive member path")
            seen.add(entry.name)
            if len(seen) > MAX_FILES * 2:
                raise ValueError("Too many archive entries")
            if entry.isdir():
                continue
            if not entry.isfile() or entry.issparse() or entry.size > MAX_FILE_BYTES:
                raise ValueError("Unsupported archive member or per-file limit exceeded")
            file_count += 1
            size += entry.size
            if file_count > MAX_FILES or size > MAX_TREE_BYTES:
                raise ValueError("Archive exceeds import inventory limits")
            name = "/".join(path.parts[1:])
            if name in wanted:
                source = bundle.extractfile(entry)
                if source is None:
                    raise ValueError("Missing regular archive file")
                result[name] = source.read()
    if set(result) != set(wanted):
        raise ValueError("Archive lacks a registered source, notice or test")
    return result


def get_archive(cache, repo, pin, wanted):
    commit, checksum = pin["commit"], pin["sha256"]
    if not OWNER_REPO.fullmatch(repo) or not re.fullmatch("[0-9a-f]{40}", commit) or not HEX.fullmatch(checksum):
        raise ValueError("Invalid upstream pin")
    root = _safe_directory(cache / "archives")
    path = root / (checksum + ".tgz")
    with exclusive(root / (checksum + ".lock")):
        if path.is_symlink():
            raise ValueError("Archive cache entry must not be a symlink")
        data = b""
        if path.exists():
            with path.open("rb") as stream:
                data = stream.read(MAX_TREE_BYTES + 1)
        cached = len(data) <= MAX_TREE_BYTES and sha(data) == checksum
        if not cached:
            url = f"https://codeload.github.com/{repo}/tar.gz/{commit}"
            with build_opener(FixedArchiveRedirect()).open(Request(url), timeout=35) as response:
                if response.geturl() != url:
                    raise ValueError("Unexpected archive endpoint")
                data = response.read(MAX_TREE_BYTES + 1)
        if len(data) > MAX_TREE_BYTES or sha(data) != checksum:
            raise ValueError("Archive size or pinned SHA256 mismatch")
        files = archive_files(data, repo, commit, wanted)
        if not cached:
            publish_cache_file(path, data)
        return files


def prepare_source(case, directory, cache):
    repo = case["repository"]
    source = get_archive(cache, repo, case["base"], case["source"])
    updates = get_archive(cache, repo, case["fix"], [*case["editable"], *case["tests"], case["notice"]])
    fixture = {**source, **{name: updates[name] for name in (*case["tests"], case["notice"])}}
    selectors = [*case["fail_to_pass"], *case["pass_to_pass"]]
    manifest = normalize_manifest({"schema_version": 1, "project_name": "pinned-" + case["name"],
        "title": case["title"], "description": ("Repair the implementation. These tests must change from failing "
            "to passing: " + ", ".join(case["fail_to_pass"]) + ". Keep these tests passing: "
            + ", ".join(case["pass_to_pass"]) + "."),
        "files": sorted(fixture), "editable_files": case["editable"], "check_profile": "pytest", "test_paths": selectors,
        "provenance": f"https://github.com/{repo}; {case['license']}; upstream unit test nodes",
        "tags": ["operator", "dependencies"]})
    fixture_dir = directory / "sources" / case["name"]
    for name, content in fixture.items():
        _write_once(fixture_dir / name, content, editable=name in case["editable"])
    if any(updates[name] == source[name] for name in case["editable"]):
        raise ValueError("Reference repair has an unchanged editable file")
    return fixture_dir, manifest, {name: updates[name].decode("utf-8") for name in case["editable"]}


def image_id(reference):
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9./:_@-]{0,255}", reference):
        raise ValueError("Invalid local image reference")
    value = subprocess.check_output(["podman", "image", "inspect", "--format", "{{.Id}}", reference],
                                    text=True, timeout=20, env=DockerRunner._environment()).strip().removeprefix("sha256:")
    if not HEX.fullmatch(value):
        raise ValueError("An immutable local image ID is required")
    return value


def wheel_image(case_name, base_id, cache):
    if not HEX.fullmatch(base_id):
        raise ValueError("The pytest base must be an immutable local image")
    lock = (REGISTRY / (case_name + ".lock")).read_bytes()
    lines = lock.decode("ascii").splitlines()
    if not lines or any(not WHEEL.fullmatch(line) for line in lines):
        raise ValueError("Each wheel line requires an exact version and SHA256 hashes")
    recipe = (REGISTRY / "Containerfile").read_bytes()
    lock_hash = sha(lock)
    build_key = sha((base_id + lock_hash + sha(recipe)).encode())
    root = _safe_directory(cache / "images")
    receipt = root / (build_key + ".json")
    with exclusive(root / (build_key + ".lock")):
        if receipt.exists():
            if receipt.is_symlink():
                raise ValueError("Unexpected cache symlink")
            saved = json.loads(receipt.read_bytes())
            if (saved["build_key"] != build_key or saved["base_image"] != base_id or saved["lock_sha256"] != lock_hash
                    or saved["containerfile_sha256"] != sha(recipe) or not HEX.fullmatch(saved["image"])):
                raise ValueError("Cached dependency image metadata differs from the recipe")
            exists = subprocess.run(["podman", "image", "exists", saved["image"]], check=False,
                                    timeout=20, env=DockerRunner._environment())
            if exists.returncode == 0 and image_id(saved["image"]) == saved["image"]:
                return saved
            if exists.returncode != 1:
                raise ValueError("Cannot inspect the cached dependency image")
        with tempfile.TemporaryDirectory(dir=root) as temp:
            context = Path(temp)
            (context / "wheels.lock").write_bytes(lock)
            (context / "Containerfile").write_bytes(recipe)
            tag = "localhost/patchtrail-dependencies:" + build_key
            subprocess.run(["podman", "build", "--pull=never", "--build-arg", "BASE_IMAGE=" + base_id,
                            "--tag", tag, "--file", str(context / "Containerfile"), str(context)], check=True,
                           timeout=300, stdout=subprocess.DEVNULL, env=DockerRunner._environment())
            saved = {"build_key": build_key, "base_image": base_id, "lock_sha256": lock_hash,
                     "containerfile_sha256": sha(recipe), "image": image_id(tag)}
            publish_cache_file(receipt, (json.dumps(saved, sort_keys=True) + "\n").encode())
            return saved
