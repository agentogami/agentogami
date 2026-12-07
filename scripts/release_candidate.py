"""05.41 / design 12.6: bind a release to its source and tested bytes.

remains Git version tags consumed by uv. GitHub release attachments are
matching immutable artifacts, not a new installation channel. This module never
creates/moves a tag, replaces/deletes an asset, or accepts a saved gate receipt.
"""

from __future__ import annotations

import ast
import argparse
from email.parser import BytesParser
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile


# NET-NEW bounds: fail closed on unexpectedly large release data, never extract
# an archive or import a runtime module to identify its release fixtures.
FIXTURE_LIMIT = 32 * 1024 * 1024
MEMBER_LIMIT = 4 * 1024 * 1024
WHEEL_LIMIT = 100 * 1024 * 1024
MEMBER_COUNT_LIMIT = 2048
REQUIRED_JOBS = (
    "gate / wheel-smoke", "gate / ui", "gate / playwright", "gate / ladder", "gate / docker-execution", "gate / import-linter", "gate / postgres", "gate / client-brain",
    *(f"gate / test ({os}, {version})" for os in ("ubuntu-latest", "windows-latest")
      for version in ("3.10", "3.11", "3.12", "3.13")),
    "candidate", "native-acceptance", "contract-semver",
)


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dry = sibling("release_dry_run")
metadata = sibling("check_release")
compatibility = sibling("check_contract_semver")


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) or not value.strip("0"):
        raise ValueError("Exact Git SHA-1 identity required")
    return value


def source_identity(root, git):
    with dry.git_context(git) as (cwd, env, command):
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
        command += ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + str(cwd), "-C", str(root)]
        def output(*args):
            code, data = dry.bounded_output(command + list(args), cwd, env)
            if code:
                raise ValueError("Source Git identity cannot be verified")
            return data.decode("ascii").strip()
        commit, tree = identity(output("rev-parse", "HEAD")), identity(output("rev-parse", "HEAD^{tree}"))
        if output("status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Source tracked inputs are modified")
        if output("status", "--porcelain", "--untracked-files=all", "--ignored=matching", "--",
                  "agentogami/_version.py", "agentogami/api.py", "agentogami/contracts.py", "agentogami/schemas",
                  "tests/contracts/golden", "CHANGELOG.md"):
            raise ValueError("Source release inputs include modified, untracked or ignored files")
        return commit, tree


# Ported from hermes-agent@0a374d167 scripts/releases/sequencer.py:discover
# (L237-278), with changes: admit an existing source tag, keep its object and
# peeled commit separate, and never retarget/create tags or release claims.
def admit(root, repository, ref, commit, git, listing):
    dry.require_repository(repository)
    identity(commit)
    version = metadata.read_version(root)
    tag = "v" + version
    if ref != "refs/tags/" + tag:
        raise ValueError("Source ref must exactly match the version tag")
    dates = re.findall(r"^## \[" + re.escape(version) + r"\] - (.+)$",
                       (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.MULTILINE)
    if len(dates) != 1:
        raise ValueError("Exactly one dated changelog section required")
    metadata.require_date(dates[0])
    metadata.require_changelog(root, version, dates[0])
    names = dry.tag_names(listing, repository)
    # Reuse the builtin ref verifier for every remote name, without filtering
    # the admitted tag out of require_unpublished's input. That PR-only rule
    # intentionally is not called here: existing source != published assets.
    with dry.git_context(git) as (cwd, env, command):
        for name in names:
            code, _ = dry.bounded_output(command + ["check-ref-format", "refs/tags/" + name], cwd, env)
            if code:
                raise ValueError("Invalid remote tag name")
    refs = {ref.decode(): sha.decode() for sha, ref in (line.split(b"\t") for line in listing.stdout.splitlines())}
    source_ref = "refs/tags/" + tag
    if source_ref not in refs or refs.get(source_ref + "^{}", refs[source_ref]) != commit:
        raise ValueError("Remote source tag is missing or moved")
    head, tree = source_identity(root, git)
    if head != commit:
        raise ValueError("Source HEAD differs from the exact release commit")
    return {"repository": repository, "tag": tag, "version": version,
            "commit": commit, "tree": tree, "tag_object": refs[source_ref]}


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def parse_json(data):
    return json.loads(data, object_pairs_hook=metadata.unique_fields)


def read_source(root, path):
    file = root / path
    if not file.is_file() or file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
        raise ValueError("Release input must be a regular source file")
    with file.open("rb") as stream:
        data = stream.read(MEMBER_LIMIT + 1)
    if len(data) > MEMBER_LIMIT:
        raise ValueError("Release fixture exceeds bound")
    return data


def fixture_bundle(root, candidate):
    paths = {"tests/contracts/golden/surface.json", "agentogami/schemas/agentspec.schema.json",
             "tests/contracts/golden/wire/schema.json", "tests/contracts/golden/wire/serialized.json"}
    visited = 0
    for directory in ("tests/contracts/golden/records", "tests/contracts/golden/messages"):
        found = False
        pending = [root / directory]
        # Adapted from hermes-agent@0a374d167 tools/checkpoint_maintenance.py:
        # _dir_has_any_entry and our skill_pins.py:_listing: stream scandir and
        # count every entry before accumulating paths, including non-JSON files
        # and directories. Never recurse through a link or Windows reparse point.
        while pending:
            folder = pending.pop()
            info = folder.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or not stat.S_ISDIR(info.st_mode)
                    or not folder.resolve().is_relative_to(root.resolve())):
                raise ValueError("Release fixture directory must be a regular source directory")
            with os.scandir(folder) as entries:
                for entry in entries:
                    visited += 1
                    if visited > MEMBER_COUNT_LIMIT:
                        raise ValueError("Release fixture traversal exceeds bound")
                    file = folder / entry.name
                    info = file.lstat()
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        raise ValueError("Release fixture input must not be a link or reparse point")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(file)
                    elif file.match("*.json"):
                        found = True
                        paths.add(file.relative_to(root).as_posix())
                        # Reserve the generated manifest member before collecting inputs.
                        if len(paths) >= MEMBER_COUNT_LIMIT:
                            raise ValueError("Release fixture inventory exceeds bound")
        if not found:
            raise ValueError("Release fixture inventory is missing")
    files, total = {}, 0
    for path in sorted(paths):
        data = read_source(root, path)
        total += len(data)
        if total > FIXTURE_LIMIT:
            raise ValueError("Release fixture bundle exceeds bound")
        parse_json(data)
        files[path] = data
    module = ast.parse(read_source(root, "agentogami/api.py"))
    exports = [node for node in module.body if isinstance(node, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)]
    if len(exports) != 1:
        raise ValueError("API exports must be one literal assignment")
    api_exports = ast.literal_eval(exports[0].value)
    if (not isinstance(api_exports, list) or not api_exports
            or any(not isinstance(name, str) or not name.isidentifier() for name in api_exports)
            or len(api_exports) != len(set(api_exports))):
        raise ValueError("API exports must be unique literal names")
    surface = parse_json(files["tests/contracts/golden/surface.json"])
    contracts_version = surface["contracts_version"]
    contract_module = ast.parse(read_source(root, "agentogami/contracts.py"))
    constants = [node for node in contract_module.body if isinstance(node, ast.Assign)
                 and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                 and node.targets[0].id == "CONTRACTS_VERSION"]
    if (not isinstance(contracts_version, str) or not metadata.STABLE_VERSION.fullmatch(contracts_version)
            or len(constants) != 1 or ast.literal_eval(constants[0].value) != contracts_version
            or surface.get("surface", {}).get("CONTRACTS_VERSION") != {"kind": "constant", "value": contracts_version}):
        raise ValueError("Contract version claims must match the literal source constant")
    manifest = {"schema": 1, "version": candidate["version"], "contracts_version": contracts_version,
                "source_commit": identity(candidate["commit"]), "source_tree": identity(candidate["tree"]),
                "api_exports": sorted(api_exports), "files": [
                    {"path": path, "sha256": hashlib.sha256(data).hexdigest()} for path, data in files.items()]}
    files["release-fixtures.json"] = json_bytes(manifest)
    if sum(map(len, files.values())) > FIXTURE_LIMIT:
        raise ValueError("Release fixture bundle exceeds bound")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for path, data in sorted(files.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    data = output.getvalue()
    if len(files) > 2048 or len(data) > FIXTURE_LIMIT:
        raise ValueError("Release fixture archive exceeds bound")
    return data


def positive_id(value):
    if type(value) is not int or value < 1:
        raise ValueError("Positive workflow identity required")
    return value


def artifact(name, data):
    return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def require_wheel(name, data, version):
    if name != f"agentogami-{version}-py3-none-any.whl" or not 0 < len(data) <= WHEEL_LIMIT:
        raise ValueError("Wheel artifact identity is invalid")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        metadata_path = f"agentogami-{version}.dist-info/METADATA"
        if len(set(names)) != len(names) or metadata_path not in names:
            raise ValueError("Wheel artifact metadata is invalid")
        for path in (metadata_path, "agentogami/_version.py"):
            if archive.getinfo(path).file_size > FIXTURE_LIMIT:
                raise ValueError("Wheel artifact metadata exceeds bound")
        package = BytesParser().parsebytes(archive.read(metadata_path))
        if package.get_all("Name") != ["agentogami"] or package.get_all("Version") != [version]:
            raise ValueError("Wheel artifact version differs from source")
        module = ast.parse(archive.read("agentogami/_version.py"))
        assignments = [node for node in module.body if isinstance(node, ast.Assign)]
        if len(assignments) != 1 or ast.literal_eval(assignments[0].value) != version:
            raise ValueError("Wheel artifact source version differs")


def seal(root, candidate, wheel, *, run_id, run_attempt, wheel_artifact_id):
    data = read_artifact(wheel, WHEEL_LIMIT)
    require_wheel(wheel.name, data, candidate["version"])
    fixtures = fixture_bundle(root, candidate)
    manifest = {"schema": 1, "candidate": candidate, "run_id": positive_id(run_id),
                "run_attempt": positive_id(run_attempt), "wheel_artifact_id": positive_id(wheel_artifact_id),
                "wheel": artifact(wheel.name, data), "fixtures": artifact("release-fixtures.zip", fixtures)}
    return json_bytes(manifest), fixtures


def validate_seal(root, candidate, manifest, wheel, fixtures, *, run_id, run_attempt, wheel_artifact_id):
    if len(manifest) > FIXTURE_LIMIT:
        raise ValueError("Release manifest exceeds bound")
    record = parse_json(manifest)
    fields = {"schema", "candidate", "run_id", "run_attempt", "wheel_artifact_id", "wheel", "fixtures"}
    if (not isinstance(record, dict) or set(record) != fields or type(record["schema"]) is not int
            or record["schema"] != 1 or json_bytes(record) != manifest):
        raise ValueError("Release manifest must be exact canonical JSON")
    if (record["candidate"] != candidate or record["run_id"] != positive_id(run_id)
            or record["run_attempt"] != positive_id(run_attempt)
            or record["wheel_artifact_id"] != positive_id(wheel_artifact_id)):
        raise ValueError("Release source/run/artifact binding differs")
    for field in ("run_id", "run_attempt", "wheel_artifact_id"):
        positive_id(record[field])
    name = f"agentogami-{candidate['version']}-py3-none-any.whl"
    if record["wheel"] != artifact(name, wheel) or record["fixtures"] != artifact("release-fixtures.zip", fixtures):
        raise ValueError("Release artifact digest/size/name differs")
    require_wheel(name, wheel, candidate["version"])
    if fixtures != fixture_bundle(root, candidate):
        raise ValueError("Release fixture bytes differ from the exact source")
    return record


def require_tested_digest(manifest, wheel, expected):
    # expected is a job output from the successful wheel-smoke job, passed
    # directly by the workflow; the downloaded seal cannot redefine it.
    if (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or hashlib.sha256(wheel).hexdigest() != expected
            or parse_json(manifest).get("wheel", {}).get("sha256") != expected):
        raise ValueError("Artifact differs from the original smoke-tested wheel digest")


def require_gate(api, candidate, *, run_id, run_attempt, wheel_artifact_id, candidate_artifact_id):
    """Query authoritative current-attempt jobs; no caller-supplied green flag."""
    _require_gate_evidence(api, candidate, run_id=run_id, run_attempt=run_attempt,
                           wheel_artifact_id=wheel_artifact_id, candidate_artifact_id=candidate_artifact_id,
                           required_jobs=REQUIRED_JOBS, status="completed", conclusion="success")


def _require_gate_evidence(api, candidate, *, run_id, run_attempt, wheel_artifact_id,
                           candidate_artifact_id, required_jobs, status, conclusion):
    positive_id(run_id)
    positive_id(run_attempt)
    base = "/repos/" + candidate["repository"]
    run = api.request("GET", f"{base}/actions/runs/{run_id}")
    expected = {"id": run_id, "run_attempt": run_attempt, "head_sha": candidate["commit"],
                "head_branch": candidate["tag"], "event": "push", "path": ".github/workflows/release.yml",
                "status": status, "conclusion": conclusion}
    if (not isinstance(run, dict) or any(run.get(key) != value for key, value in expected.items())
            or run.get("repository", {}).get("full_name") != candidate["repository"]
            or run.get("head_repository", {}).get("full_name") != candidate["repository"]):
        raise ValueError("Release gate run identity is invalid")
    jobs, total = [], None
    # NET-NEW: 1,000 jobs is beyond this fixed matrix; larger/incomplete views
    # require review rather than accepting a prefix of a paginated response.
    for page in range(1, 11):
        result = api.request("GET", f"{base}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100&page={page}")
        if (not isinstance(result, dict) or type(result.get("total_count")) is not int
                or not 0 <= result["total_count"] <= 1000 or not isinstance(result.get("jobs"), list)
                or len(result["jobs"]) > 100 or (total is not None and result["total_count"] != total)):
            raise ValueError("Release gate job listing is unknown")
        total = result["total_count"]
        jobs.extend(result["jobs"])
        if len(jobs) == total:
            break
        if len(result["jobs"]) != 100 or len(jobs) > total:
            raise ValueError("Release gate job listing is truncated")
    if total != len(jobs):
        raise ValueError("Release gate job listing is incomplete")
    if any(not isinstance(job, dict) for job in jobs):
        raise ValueError("Release gate job shape is invalid")
    ids = [job.get("id") for job in jobs]
    if any(type(value) is not int or value < 1 for value in ids) or len(ids) != len(set(ids)):
        raise ValueError("Release gate job identities conflict")
    for name in required_jobs:
        matching = [job for job in jobs if job.get("name") == name]
        if len(matching) != 1 or any(matching[0].get(key) != value for key, value in {
            # The authenticated run and attempt-scoped endpoint bind attempt;
            # GitHub's documented job object has no run_attempt field.
            "run_id": run_id, "head_sha": candidate["commit"],
            "status": "completed", "conclusion": "success",
        }.items()):
            raise ValueError("Required release gate job did not succeed on this exact run")
    for artifact_id, name in ((wheel_artifact_id, "release-wheel"), (candidate_artifact_id, "release-candidate")):
        positive_id(artifact_id)
        result = api.request("GET", f"{base}/actions/artifacts/{artifact_id}")
        if (not isinstance(result, dict) or result.get("id") != artifact_id or result.get("name") != name
                or result.get("expired") is not False or not isinstance(result.get("workflow_run"), dict)
                or result["workflow_run"].get("id") != run_id
                or result["workflow_run"].get("head_sha") != candidate["commit"]):
            raise ValueError("Release artifact is not owned by the tested run")


def prepared_data(directory, version):
    """Read only the exact prepared artifact inventory, without unbounded listing."""
    if (directory.is_symlink() or not directory.is_dir()
            or getattr(directory.lstat(), "st_file_attributes", 0) & 0x400):
        raise ValueError("Exact prepared candidate directory required")
    expected = {f"agentogami-{version}-py3-none-any.whl": WHEEL_LIMIT,
                "release-manifest.json": MEMBER_LIMIT, "release-fixtures.zip": FIXTURE_LIMIT}
    files = {}
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name not in expected or entry.name in files:
                raise ValueError("Exact prepared candidate inventory required")
            path = directory / entry.name
            if getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError("Prepared candidate file must not be a reparse point")
            files[entry.name] = read_artifact(path, expected[entry.name])
    if files.keys() != expected.keys():
        raise ValueError("Prepared candidate artifact is missing")
    return files


# Adapted from hermes-agent@0a374d167 scripts/releases/stable.py:
# _published_baseline (L644-655): require published stable metadata; never infer
# absence from a missing asset or accept a caller-selected baseline/receipt.
def previous_release(api, candidate):
    releases, ids, tags = [], set(), set()
    # NET-NEW: at most 1,000 remote records, including drafts/nonmatches. An
    # explicit final empty page proves completion when the count is a multiple.
    for page in range(1, 12):
        rows = api.request("GET", f"/repos/{candidate['repository']}/releases?per_page=100&page={page}")
        if not isinstance(rows, list) or len(rows) > 100 or len(releases) + len(rows) > 1000:
            raise ValueError("Published release inventory is unknown or exceeds bound")
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] < 1
                    or row["id"] in ids or not isinstance(row.get("tag_name"), str)
                    or row["tag_name"] in tags or type(row.get("draft")) is not bool
                    or type(row.get("prerelease")) is not bool):
                raise ValueError("Published release inventory is malformed or conflicting")
            ids.add(row["id"])
            tags.add(row["tag_name"])
        releases.extend(rows)
        if len(rows) < 100:
            break
    else:
        raise ValueError("Published release inventory is incomplete")
    published = []
    for row in releases:
        if row["draft"]:
            continue
        tag = row["tag_name"]
        if row["prerelease"] or not re.fullmatch(r"v" + metadata.STABLE_VERSION.pattern, tag):
            raise ValueError("Published release has no comparable stable baseline")
        if compatibility.version(tag[1:]) >= compatibility.version(candidate["version"]):
            raise ValueError("Candidate version is already published or precedes a published release")
        published.append(row)
    return max(published, key=lambda row: compatibility.version(row["tag_name"][1:]), default=None)


def check_semver(root, repository, ref, commit, git, directory, *, run_id, run_attempt,
                 wheel_artifact_id, candidate_artifact_id, wheel_sha256, api,
                 transport=dry.remote_tags, token=None):
    listing = transport(repository, git) if token is None else transport(repository, git, token=token)
    candidate = admit(root, repository, ref, commit, git, listing)
    files = prepared_data(directory, candidate["version"])
    wheel = files[f"agentogami-{candidate['version']}-py3-none-any.whl"]
    manifest, fixtures = files["release-manifest.json"], files["release-fixtures.zip"]
    require_tested_digest(manifest, wheel, wheel_sha256)
    validate_seal(root, candidate, manifest, wheel, fixtures, run_id=run_id,
                  run_attempt=run_attempt, wheel_artifact_id=wheel_artifact_id)
    _require_gate_evidence(api, candidate, run_id=run_id, run_attempt=run_attempt,
                           wheel_artifact_id=wheel_artifact_id, candidate_artifact_id=candidate_artifact_id,
                           required_jobs=("gate / wheel-smoke", "candidate"), status="in_progress", conclusion=None)
    return verify_contract_fixtures(api, candidate, fixtures, listing)


def published_fixtures(api, row, candidate, listing):
    base = "/repos/" + candidate["repository"]
    tag = row["tag_name"]
    refs = {ref.decode(): sha.decode() for sha, ref in (line.split(b"\t") for line in listing.stdout.splitlines())}
    ref = "refs/tags/" + tag
    commit = identity(row.get("target_commitish"))
    if ref not in refs or refs.get(ref + "^{}", refs[ref]) != commit:
        raise ValueError("Published release tag is missing or moved")
    source = api.request("GET", base + "/git/commits/" + commit)
    if not isinstance(source, dict) or source.get("sha") != commit:
        raise ValueError("Published release commit identity differs")
    previous = {"repository": candidate["repository"], "version": tag[1:], "tag": tag,
                "commit": commit, "tree": identity(source.get("tree", {}).get("sha")), "tag_object": refs[ref]}
    release_id = require_release(row, previous, draft=False)
    endpoint = base + "/releases/" + str(release_id)
    if row.get("url") != "https://api.github.com" + endpoint:
        raise ValueError("Published release repository identity differs")
    observed = api.request("GET", endpoint)
    require_release(observed, previous, draft=False, release_id=release_id)
    if any(observed.get(key) != row.get(key) for key in ("url", "published_at", "immutable")):
        raise ValueError("Published release identity changed")
    rows = api.request("GET", endpoint + "/assets?per_page=100")
    expected_names = {"release-manifest.json", "release-fixtures.zip", f"agentogami-{tag[1:]}-py3-none-any.whl"}
    if not isinstance(rows, list) or len(rows) != 3:
        raise ValueError("Published release asset inventory is missing or conflicting")
    assets, ids = {}, set()
    for asset in rows:
        if not isinstance(asset, dict) or asset.get("name") not in expected_names or asset["name"] in assets:
            raise ValueError("Published release asset inventory is ambiguous")
        asset_id = positive_id(asset.get("id"))
        digest = asset.get("digest")
        limit = WHEEL_LIMIT if asset["name"].endswith(".whl") else MEMBER_LIMIT if asset["name"].endswith(".json") else FIXTURE_LIMIT
        if (asset_id in ids or asset.get("url") != "https://api.github.com" + base + "/releases/assets/" + str(asset_id)
                or type(asset.get("size")) is not int or not 0 < asset["size"] <= limit
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            raise ValueError("Published release asset identity/digest is invalid")
        expected = {"name": asset["name"], "size": asset["size"], "sha256": digest[7:]}
        require_asset(asset, expected)
        ids.add(asset_id)
        assets[asset["name"]] = (asset_id, expected)
    def download(name):
        asset_id, expected = assets[name]
        data = api.download_asset(asset_id, expected)
        if not isinstance(data, bytes) or artifact(name, data) != expected:
            raise ValueError("Published release asset bytes differ from immutable digest")
        return data
    manifest = download("release-manifest.json")
    record = parse_json(manifest)
    if (not isinstance(record, dict) or set(record) != {"schema", "candidate", "run_id", "run_attempt",
            "wheel_artifact_id", "wheel", "fixtures"} or type(record.get("schema")) is not int
            or record["schema"] != 1 or json_bytes(record) != manifest or record["candidate"] != previous):
        raise ValueError("Published release manifest provenance differs")
    for field in ("run_id", "run_attempt", "wheel_artifact_id"):
        positive_id(record[field])
    # Immutable published assets outlive Actions retention. Keep the exact
    # original run/attempt/wheel ID, but never depend on expired CI artifacts.
    if (record["wheel"] != assets[f"agentogami-{tag[1:]}-py3-none-any.whl"][1]
            or record["fixtures"] != assets["release-fixtures.zip"][1]):
        raise ValueError("Published release manifest artifact binding differs")
    return previous, download("release-fixtures.zip")


def verify_contract_fixtures(api, candidate, fixtures, listing):
    dry.tag_names(listing, candidate["repository"])
    with tempfile.TemporaryDirectory(prefix="agentogami-contract-") as folder:
        current_path = Path(folder) / "current.zip"
        current_path.write_bytes(fixtures)
        current = compatibility.load_bundle(current_path, expected_commit=candidate["commit"],
                                            expected_tree=candidate["tree"], expected_version=candidate["version"])
        previous = previous_release(api, candidate)
        if previous is None:
            return None
        previous, data = published_fixtures(api, previous, candidate, listing)
        previous_path = Path(folder) / "previous.zip"
        previous_path.write_bytes(data)
        baseline = compatibility.load_bundle(previous_path, expected_commit=previous["commit"],
                                              expected_tree=previous["tree"], expected_version=previous["version"])
        return compatibility.require_compatible(baseline, current)


def require_trusted_source(api, candidate, *, root, trusted_root):
    base = "/repos/" + candidate["repository"]
    repository = api.request("GET", base)
    branch = api.request("GET", base + "/branches/main")
    if (not isinstance(repository, dict) or repository.get("full_name") != candidate["repository"]
            or repository.get("default_branch") != "main" or not isinstance(branch, dict)
            or branch.get("name") != "main" or branch.get("protected") is not True):
        raise ValueError("Release requires protected trusted default main")
    main_commit = identity(branch.get("commit", {}).get("sha"))
    commit = api.request("GET", base + "/git/commits/" + candidate["commit"])
    comparison = api.request("GET", base + "/compare/" + candidate["commit"] + "..." + main_commit)
    if (not isinstance(commit, dict) or commit.get("sha") != candidate["commit"]
            or commit.get("tree", {}).get("sha") != candidate["tree"]
            or not isinstance(comparison, dict) or comparison.get("status") not in ("ahead", "identical")):
        raise ValueError("Release source is not an exact commit reachable from trusted main")
    # Names and green jobs cannot authenticate their implementation. The exact
    # original run must use the trusted controller's gate and seal implementation.
    # Candidate checkout is data only; never import/execute it with write authority.
    for path in (".github/workflows/release.yml", ".github/workflows/ci.yml", "scripts/release_candidate.py",
                 "scripts/check_contract_semver.py", "scripts/release_dry_run.py", "scripts/check_release.py"):
        if read_source(root, path) != read_source(trusted_root, path):
            raise ValueError("Release gate implementation differs from trusted main")


def discover_artifacts(api, candidate, *, run_id, run_attempt):
    base = "/repos/" + candidate["repository"]
    record = api.request("GET", f"{base}/actions/runs/{positive_id(run_id)}/artifacts?per_page=100")
    # A fixed release produces two artifacts. Refuse a partial paginated view.
    if (not isinstance(record, dict) or type(record.get("total_count")) is not int
            or not isinstance(record.get("artifacts"), list)
            or not 0 <= record["total_count"] <= 100 or len(record["artifacts"]) != record["total_count"]
            or any(not isinstance(item, dict) for item in record["artifacts"])):
        raise ValueError("Release gate artifact inventory is incomplete")
    identities = {}
    for name in ("release-wheel", "release-candidate"):
        matching = [item for item in record["artifacts"] if item.get("name") == name]
        if len(matching) != 1:
            raise ValueError("Release gate artifact identity is ambiguous")
        identities[name] = positive_id(matching[0].get("id"))
    if len(set(identities.values())) != 2:
        raise ValueError("Release gate artifact identities conflict")
    require_gate(api, candidate, run_id=run_id, run_attempt=run_attempt,
                 wheel_artifact_id=identities["release-wheel"], candidate_artifact_id=identities["release-candidate"])
    return identities


def require_release(record, candidate, *, draft, release_id=None):
    if (not isinstance(record, dict) or type(record.get("id")) is not int or record["id"] < 1
            or (release_id is not None and record["id"] != release_id)
            or record.get("tag_name") != candidate["tag"] or record.get("draft") is not draft
            or record.get("prerelease") is not False
            or record.get("target_commitish") != candidate["commit"]
            or (not draft and not record.get("published_at"))):
        raise ValueError("Release identity or draft/published state differs")
    if not draft and record.get("immutable") is not True:
        raise ValueError("Published release is not authoritatively immutable")
    return record["id"]


def require_immutability(api, repository):
    # Official REST repos#get-immutable-releases-settings (2026-03-10):
    # GET /repos/{owner}/{repo}/immutable-releases needs Administration:read.
    # Disabled is 404; never treat missing/permission errors as enabled.
    record = api.request("GET", "/repos/" + repository + "/immutable-releases")
    if (not isinstance(record, dict) or record.get("enabled") is not True
            or type(record.get("enforced_by_owner")) is not bool):
        raise ValueError("Authoritative repository release immutability is unavailable")


def require_asset(record, expected):
    if (not isinstance(record, dict) or type(record.get("id")) is not int or record["id"] < 1
            or record.get("state") != "uploaded" or record.get("name") != expected["name"]
            or type(record.get("size")) is not int or record["size"] != expected["size"]
            or record.get("digest") != "sha256:" + expected["sha256"]):
        raise ValueError("Uploaded release asset identity/digest is unknown or conflicting")
    return record["id"]


# Adapted from hermes-agent@0a374d167 scripts/releases/sequencer.py:
# classify_final_release (L159-176), discover (L237-278): distinguish the source
# tag, exact release ID and published state. No retries, retargeting or deletion.
def publish(root, repository, ref, commit, git, manifest, wheel, fixtures, *,
            run_id, run_attempt, wheel_artifact_id, candidate_artifact_id, wheel_sha256, api,
            transport=dry.remote_tags, token=None, settings_api=None, original_wheel=None,
            trusted_root=Path(__file__).resolve().parents[1]):
    require_tested_digest(manifest, wheel, wheel_sha256)
    if not isinstance(original_wheel, bytes) or original_wheel != wheel:
        raise ValueError("Candidate differs from original run's immutable wheel artifact")
    def current_source():
        listing = transport(repository, git) if token is None else transport(repository, git, token=token)
        return admit(root, repository, ref, commit, git, listing), listing
    candidate, listing = current_source()
    record = validate_seal(root, candidate, manifest, wheel, fixtures, run_id=run_id,
                           run_attempt=run_attempt, wheel_artifact_id=wheel_artifact_id)
    require_trusted_source(api, candidate, root=root, trusted_root=trusted_root)
    gate_options = dict(run_id=run_id, run_attempt=run_attempt, wheel_artifact_id=wheel_artifact_id,
                        candidate_artifact_id=candidate_artifact_id)
    if discover_artifacts(api, candidate, run_id=run_id, run_attempt=run_attempt) != {
            "release-wheel": wheel_artifact_id, "release-candidate": candidate_artifact_id}:
        raise ValueError("Original release gate artifact identities changed")
    require_immutability(settings_api or api, repository)
    base = "/repos/" + repository + "/releases"
    tag_endpoint = base + "/tags/" + candidate["tag"]
    if api.request("GET", tag_endpoint, optional=True) is not None:
        raise ValueError("Version already has a release; never replace or resume it")
    # The trusted publisher serializes all versions repository-wide. Re-read the
    # authoritative applicable baseline immediately before any mutation: another
    # version may have published since the candidate's read-only contract job.
    verify_contract_fixtures(api, candidate, fixtures, listing)
    created = api.request("POST", base, {"tag_name": candidate["tag"], "target_commitish": commit,
                                       "name": candidate["tag"], "draft": True, "prerelease": False,
                                       "body": "Exact tested source and artifacts: " + hashlib.sha256(manifest).hexdigest()})
    release_id = require_release(created, candidate, draft=True)
    endpoint = base + "/" + str(release_id)
    expected_assets = [(record["wheel"], wheel), (record["fixtures"], fixtures),
                       (artifact("release-manifest.json", manifest), manifest)]
    uploaded = {}
    for expected, data in expected_assets:
        # POST only: a concurrent duplicate/unknown response stops here. The
        # API client never retries writes, and no existing asset can be deleted.
        response = api.request("POST", endpoint + "/assets?name=" + expected["name"], data,
                               upload=True, content_type="application/octet-stream")
        asset_id = require_asset(response, expected)
        if asset_id in uploaded:
            raise ValueError("Conflicting uploaded asset IDs")
        uploaded[asset_id] = expected
    assets = api.request("GET", endpoint + "/assets?per_page=100")
    if not isinstance(assets, list) or len(assets) != len(uploaded):
        raise ValueError("Release asset inventory is missing or conflicting")
    observed = set()
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("id") not in uploaded or asset["id"] in observed:
            raise ValueError("Release asset inventory is ambiguous")
        observed.add(require_asset(asset, uploaded[asset["id"]]))
    require_release(api.request("GET", endpoint), candidate, draft=True, release_id=release_id)
    observed_source, listing = current_source()
    if observed_source != candidate:
        raise ValueError("Remote source tag changed before publication")
    require_gate(api, candidate, **gate_options)
    require_immutability(settings_api or api, repository)
    # A concurrent publisher must still own neither this draft nor its tag.
    same_tag = api.request("GET", tag_endpoint, optional=True)
    if same_tag is not None:
        require_release(same_tag, candidate, draft=True, release_id=release_id)
    verify_contract_fixtures(api, candidate, fixtures, listing)
    published = api.request("PATCH", endpoint, {"draft": False})
    require_release(published, candidate, draft=False, release_id=release_id)
    return release_id


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Release API redirect refused")


class AssetHandoff(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Surface the API's 302 as HTTPError; never forward its Authorization.
        return None


class GitHub:
    """Fixed HTTPS authority; ephemeral header only, no ambient proxy or retry.

    Like release_dry_run.git_context, unknown transport is a refusal. A failed
    write may have succeeded remotely: leave the draft and stop, never replay.
    """

    def __init__(self, repository, token):
        dry.require_repository(repository)
        if not isinstance(token, str) or not dry.TOKEN.fullmatch(token):
            raise ValueError("Explicit ephemeral repository token required")
        self.repository, self._token = repository, token
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def request(self, method, path, data=None, *, optional=False, upload=False, content_type="application/json"):
        base = "/repos/" + self.repository
        prefix = base + "/"
        # GitHub compares immutable commits with a literal triple-dot separator.
        # This exact route is the sole exception to the path-traversal guard.
        comparison = isinstance(path, str) and re.fullmatch(
            re.escape(prefix) + r"compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}", path)
        if (method not in ("GET", "POST", "PATCH") or not isinstance(path, str)
                or (path != base and not path.startswith(prefix))
                or any(char in path for char in ("\r", "\n", "#", "\\", "@"))
                or (".." in path and not comparison)
                or (path.startswith(prefix + "compare/") and not comparison)
                or (upload and (method != "POST" or "/assets?name=" not in path))
                or (optional and (method != "GET" or not path.startswith(prefix + "releases/tags/")))):
            raise ValueError("Release API endpoint is not allowed")
        body = data if isinstance(data, bytes) else None if data is None else json_bytes(data)
        host = "uploads.github.com" if upload else "api.github.com"
        request = urllib.request.Request("https://" + host + path, data=body, method=method, headers={
            "Authorization": "Bearer " + self._token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agentogami-release",
            "Content-Type": content_type,
        })
        try:
            with self.opener.open(request, timeout=dry.TIMEOUT) as response:
                if response.status != (201 if method == "POST" else 200):
                    raise ValueError("Release API status is unknown")
                data = response.read(dry.OUTPUT_LIMIT + 1)
                length = response.headers.get("Content-Length")
                if (len(data) > dry.OUTPUT_LIMIT
                        or (length is not None and (not length.isdecimal() or int(length) != len(data)))):
                    raise ValueError("Release API response is truncated or exceeds bound")
                return parse_json(data)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and optional:
                return None
            raise ValueError("Release API request refused; outcome may be unknown") from None
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            # Never leak URLs, server diagnostics, headers or credential details.
            raise ValueError("Release API evidence unavailable; outcome may be unknown") from None

    def download_asset(self, asset_id, expected):
        """One explicit credential-free GitHub asset handoff, never a redirect chain.

        No signed location, token or remote diagnostic is logged or persisted.
        Ordinary API JSON requests retain their independent no-redirect policy.
        """
        positive_id(asset_id)
        if (not isinstance(expected, dict) or set(expected) != {"name", "size", "sha256"}
                or expected["name"] not in ("release-manifest.json", "release-fixtures.zip")
                or type(expected["size"]) is not int or not 0 < expected["size"] <= (
                    MEMBER_LIMIT if expected["name"] == "release-manifest.json" else FIXTURE_LIMIT)
                or not isinstance(expected["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", expected["sha256"])):
            raise ValueError("Exact bounded release asset descriptor required")
        def opener(handler):
            return urllib.request.build_opener(urllib.request.ProxyHandler({}), handler,
                urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        def read(response):
            if response.status != 200:
                raise ValueError("Release asset response status is unknown")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isdecimal() or int(length) != expected["size"]):
                raise ValueError("Release asset length differs")
            chunks, size = [], 0
            while True:
                chunk = response.read(min(65536, expected["size"] + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > expected["size"]:
                    raise ValueError("Release asset exceeds bound")
            data = b"".join(chunks)
            if artifact(expected["name"], data) != expected:
                raise ValueError("Release asset digest or size differs")
            return data
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.repository}/releases/assets/{asset_id}",
            headers={"Authorization": "Bearer " + self._token, "Accept": "application/octet-stream",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agentogami-release"})
        try:
            try:
                response = opener(AssetHandoff()).open(request, timeout=dry.TIMEOUT)
            except urllib.error.HTTPError as exc:
                try:
                    location = exc.headers.get("Location")
                    if (exc.code != 302 or not isinstance(location, str) or len(location) > 8192
                            or any(ord(char) < 33 or ord(char) > 126 for char in location)):
                        raise ValueError("Release asset handoff refused")
                    target = urllib.parse.urlsplit(location)
                    if (target.scheme != "https" or target.hostname != "release-assets.githubusercontent.com"
                            or target.username is not None or target.password is not None
                            or target.port not in (None, 443) or target.fragment
                            or target.netloc not in ("release-assets.githubusercontent.com", "release-assets.githubusercontent.com:443")):
                        raise ValueError("Release asset handoff authority refused")
                finally:
                    exc.close()
                # A fresh Request and opener carry no authorization, cookies or
                # referrer. NoRedirect refuses a second hop before another send.
                response = opener(NoRedirect()).open(urllib.request.Request(location,
                    headers={"User-Agent": "agentogami-release"}), timeout=dry.TIMEOUT)
            with response:
                return read(response)
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            raise ValueError("Immutable release asset evidence unavailable") from None


def read_artifact(path, limit):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Release artifact must be a regular file")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release artifact exceeds bound")
    return data


def main(argv=None):
    # Only these explicit inputs confer authority; never GH_TOKEN, checkout
    # credentials or a token in argv/files. Pop both before any child command.
    read_token = os.environ.pop("RELEASE_READ_TOKEN", None)
    write_token = os.environ.pop("RELEASE_WRITE_TOKEN", None)
    settings_token = os.environ.pop("RELEASE_SETTINGS_TOKEN", None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "inspect", "semver", "publish"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--trusted-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--original-wheel-dir", type=Path)
    parser.add_argument("--wheel-dir", type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--git", required=True, type=Path)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--run-attempt", required=True, type=int)
    parser.add_argument("--wheel-artifact-id", type=int)
    parser.add_argument("--wheel-sha256")
    parser.add_argument("--candidate-artifact-id", type=int)
    args = parser.parse_args(argv)
    try:
        dry.require_repository(args.repository)
        identity(args.commit)
        token = write_token if args.mode == "publish" else read_token
        api = GitHub(args.repository, token)
        binding = dict(run_id=args.run_id, run_attempt=args.run_attempt, wheel_artifact_id=args.wheel_artifact_id)
        if args.mode == "semver":
            changes = check_semver(args.root, args.repository, args.ref, args.commit, args.git, args.directory,
                                   **binding, candidate_artifact_id=args.candidate_artifact_id,
                                   wheel_sha256=args.wheel_sha256, api=api, token=token, transport=dry.remote_tags)
            print("Authoritative first release: exact fixture bundle verified." if changes is None else
                  f"Published release contract fixtures compatible ({len(changes)} changes).")
        elif args.mode in ("prepare", "inspect"):
            listing = dry.remote_tags(args.repository, args.git, token=token)
            candidate = admit(args.root, args.repository, args.ref, args.commit, args.git, listing)
            require_trusted_source(api, candidate, root=args.root, trusted_root=args.trusted_root)
            if args.mode == "inspect":
                found = discover_artifacts(api, candidate, run_id=args.run_id, run_attempt=args.run_attempt)
                print("wheel-artifact-id=" + str(found["release-wheel"]))
                print("candidate-artifact-id=" + str(found["release-candidate"]))
                return 0
            if (args.wheel_dir is None or args.directory is None
                    or args.directory.exists() or args.directory.is_symlink()):
                raise ValueError("Prepare requires a wheel directory and fresh output directory")
            wheels = list(args.wheel_dir.iterdir())
            if len(wheels) != 1:
                raise ValueError("Exactly one smoke-tested wheel required")
            read_artifact(wheels[0], WHEEL_LIMIT)
            manifest, fixtures = seal(args.root, candidate, wheels[0], **binding)
            wheel = read_artifact(wheels[0], WHEEL_LIMIT)
            require_tested_digest(manifest, wheel, args.wheel_sha256)
            validate_seal(args.root, candidate, manifest, wheel, fixtures, **binding)
            args.directory.mkdir(parents=True, exist_ok=False)
            for name, data in ((wheels[0].name, wheel), ("release-fixtures.zip", fixtures), ("release-manifest.json", manifest)):
                (args.directory / name).write_bytes(data)
            print("Exact source and tested wheel sealed; no publication.")
        else:
            positive_id(args.candidate_artifact_id)
            version = metadata.read_version(args.root)
            wheel_name = f"agentogami-{version}-py3-none-any.whl"
            if (args.directory is None or args.directory.is_symlink() or not args.directory.is_dir()
                    or {file.name for file in args.directory.iterdir()} != {wheel_name, "release-fixtures.zip", "release-manifest.json"}):
                raise ValueError("Exact candidate artifact inventory required")
            if (args.original_wheel_dir is None or args.original_wheel_dir.is_symlink()
                    or not args.original_wheel_dir.is_dir()
                    or {file.name for file in args.original_wheel_dir.iterdir()} != {wheel_name}):
                raise ValueError("Exact original run wheel artifact required")
            original_wheel = read_artifact(args.original_wheel_dir / wheel_name, WHEEL_LIMIT)
            publish(args.root, args.repository, args.ref, args.commit, args.git,
                    read_artifact(args.directory / "release-manifest.json", FIXTURE_LIMIT),
                    read_artifact(args.directory / wheel_name, WHEEL_LIMIT),
                    read_artifact(args.directory / "release-fixtures.zip", FIXTURE_LIMIT),
                    **binding, candidate_artifact_id=args.candidate_artifact_id,
                    wheel_sha256=hashlib.sha256(original_wheel).hexdigest(), original_wheel=original_wheel,
                    trusted_root=args.trusted_root, api=api, settings_api=GitHub(args.repository, settings_token),
                    token=token, transport=dry.remote_tags)
            print("Matching immutable release artifacts published.")
        return 0
    except (OSError, ValueError, SyntaxError, KeyError, TypeError, AttributeError,
            zipfile.BadZipFile, subprocess.TimeoutExpired):
        print("Release refused: exact source, artifact or authoritative gate evidence is unavailable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
