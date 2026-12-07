"""05.42 release compatibility: immutable actual fixtures, synthetic diffs in memory.

No golden writer runs and no previous-release Python is imported or executed.
"""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import inspect
import importlib.util
import json
from pathlib import Path
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_contract_semver.py"
COMMIT = "a" * 40
TREE = "b" * 40


def checker():
    assert SCRIPT.is_file(), "Contract semver gate is missing"
    spec = importlib.util.spec_from_file_location("_contract_semver", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def fixture_data():
    golden = ROOT / "tests/contracts/golden"
    paths = [golden / "surface.json", ROOT / "agentogami/schemas/agentspec.schema.json",
             golden / "wire/schema.json", golden / "wire/serialized.json"]
    paths += sorted((golden / "records").glob("*.json"))
    paths += sorted((golden / "messages").glob("*/*.json"))
    return {path.relative_to(ROOT).as_posix(): json.loads(path.read_text(encoding="utf-8"))
            for path in paths}


def api_names():
    module = ast.parse((ROOT / "agentogami/api.py").read_text(encoding="utf-8"))
    return sorted(ast.literal_eval(node.value) for node in module.body if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets))[0]


def bundle(tmp_path, name, *, version="4.0.0", api=None, data=None, manifest_change=None, members_change=None):
    data = deepcopy(fixture_data() if data is None else data)
    data["tests/contracts/golden/surface.json"]["contracts_version"] = version
    data["tests/contracts/golden/surface.json"]["surface"]["CONTRACTS_VERSION"]["value"] = version
    payloads = {key: json.dumps(value, sort_keys=True).encode() for key, value in data.items()}
    manifest = {"schema": 1, "version": "0.1.0", "contracts_version": version,
                "source_commit": COMMIT, "source_tree": TREE,
                "api_exports": sorted(api_names() if api is None else api),
                "files": [{"path": key, "sha256": hashlib.sha256(value).hexdigest()}
                          for key, value in sorted(payloads.items())]}
    if manifest_change:
        manifest_change(manifest)
    payloads["release-fixtures.json"] = json.dumps(manifest).encode()
    if members_change:
        members_change(payloads)
    path = tmp_path / (name + ".zip")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for key, value in payloads.items():
            archive.writestr(key, value)
    return checker().load_bundle(path, expected_commit=COMMIT, expected_tree=TREE)


def test_api_exports_match_release_fixture(tmp_path):
    before = bundle(tmp_path, "previous")
    removed = set(api_names()) - {"ToolSpec"}
    for version in ("4.0.1", "4.1.0"):
        after = bundle(tmp_path, "candidate" + version, version=version, api=removed)
        with pytest.raises(ValueError, match="MAJOR.*api.ToolSpec"):
            checker().require_compatible(before, after)
    after = bundle(tmp_path, "major", version="5.0.0", api=removed)
    checker().require_compatible(before, after)


AGENT_SCHEMA = "agentogami/schemas/agentspec.schema.json"
WIRE_SCHEMA = "tests/contracts/golden/wire/schema.json"
SURFACE = "tests/contracts/golden/surface.json"


def test_release_actual_api_signature_mutation_requires_major(tmp_path, monkeypatch):
    """A keyword-only tool parameter breaks callers while every export name stays."""
    monkeypatch.syspath_prepend(str(ROOT / "tests/contracts"))
    import surface_snapshot as snap
    from agentogami import api

    data = fixture_data()
    data[SURFACE]["surface"] = snap.contract_surface()
    before = bundle(tmp_path, "signature-before", data=data)
    signature = inspect.signature(api.tool, eval_str=True)
    changed = signature.replace(parameters=[
        parameter.replace(kind=inspect.Parameter.KEYWORD_ONLY)
        for parameter in signature.parameters.values()
    ])
    monkeypatch.setattr(api.tool, "__signature__", changed, raising=False)
    data[SURFACE]["surface"] = snap.contract_surface()
    for target in ("4.0.1", "4.1.0"):
        with pytest.raises(ValueError, match="MAJOR.*api.tool"):
            checker().require_compatible(before, bundle(tmp_path, target, version=target, data=data))
    checker().require_compatible(before, bundle(tmp_path, "signature-major", version="5.0.0", data=data))


def optional_run_bundle_data():
    data = fixture_data()
    data[SURFACE]["surface"]["Run"]["fields"]["synthetic_optional"] = {
        "type": "bool", "required": False, "default": False,
    }
    for path, fixture in data.items():
        if path.startswith("tests/contracts/golden/records/Run."):
            fixture["synthetic_optional"] = False
    return data


def test_release_complete_serialized_optional_default_addition_accepts_minor(tmp_path):
    before = bundle(tmp_path, "previous")
    data = optional_run_bundle_data()
    assert sum(path.startswith("tests/contracts/golden/records/Run.") for path in data) == 3
    changes = checker().require_compatible(before, bundle(tmp_path, "minor", version="4.1.0", data=data))
    assert changes and all(change.bump == "minor" for change in changes)
    with pytest.raises(ValueError, match="MINOR"):
        checker().require_compatible(before, bundle(tmp_path, "patch", version="4.0.1", data=data))


@pytest.mark.parametrize("attack", ["undeclared", "required", "no-default", "wrong-value", "false-is-not-zero",
                                 "invalid-default-type", "existing-value", "existing-retype", "removed"])
def test_release_record_optional_addition_cannot_hide_breaking_values(tmp_path, attack):
    before = bundle(tmp_path, "previous")
    data = optional_run_bundle_data()
    field = data[SURFACE]["surface"]["Run"]["fields"]["synthetic_optional"]
    samples = [fixture for path, fixture in data.items() if path.startswith("tests/contracts/golden/records/Run.")]
    if attack == "undeclared":
        del data[SURFACE]["surface"]["Run"]["fields"]["synthetic_optional"]
    elif attack == "required":
        field["required"] = True
    elif attack == "no-default":
        del field["default"]
    elif attack == "wrong-value":
        samples[0]["synthetic_optional"] = True
    elif attack == "false-is-not-zero":
        samples[0]["synthetic_optional"] = 0
    elif attack == "invalid-default-type":
        field["default"] = 1
        for sample in samples:
            sample["synthetic_optional"] = 1
    elif attack == "existing-value":
        samples[0]["run_id"] = "changed-existing-value"
    elif attack == "existing-retype":
        samples[0]["cancel_requested"] = 0
    else:
        del samples[0]["run_id"]
    with pytest.raises(ValueError, match="MAJOR"):
        checker().require_compatible(before, bundle(tmp_path, "attack", version="4.1.0", data=data))


@pytest.mark.parametrize("attack", [None, "false-is-not-zero", "invalid-default-type", "undeclared", "required",
                                 "no-default", "existing-value", "existing-retype", "removed"])
def test_release_wire_optional_default_addition_uses_schema_and_strict_values(tmp_path, attack):
    before = bundle(tmp_path, "previous")
    data = fixture_data()
    model = data[WIRE_SCHEMA]["$defs"]["RunResult"]
    model["properties"]["synthetic_optional"] = {"type": "boolean", "default": False}
    sample = data["tests/contracts/golden/wire/serialized.json"]["RunResult"]
    sample["synthetic_optional"] = False
    if attack == "false-is-not-zero":
        sample["synthetic_optional"] = 0
    elif attack == "invalid-default-type":
        model["properties"]["synthetic_optional"]["default"] = 1
        sample["synthetic_optional"] = 1
    elif attack == "undeclared":
        del model["properties"]["synthetic_optional"]
    elif attack == "required":
        model["required"].append("synthetic_optional")
    elif attack == "no-default":
        del model["properties"]["synthetic_optional"]["default"]
    elif attack == "existing-value":
        sample["run_id"] = "changed-existing-value"
    elif attack == "existing-retype":
        sample["usage"]["settled"]["amount"] = False
    elif attack == "removed":
        del sample["run_id"]
    after = bundle(tmp_path, "candidate", version="4.1.0", data=data)
    if attack:
        with pytest.raises(ValueError, match="MAJOR"):
            checker().require_compatible(before, after)
    else:
        changes = checker().require_compatible(before, after)
        assert changes and all(change.bump == "minor" for change in changes)
        with pytest.raises(ValueError, match="MINOR"):
            checker().require_compatible(before, bundle(tmp_path, "patch", version="4.0.1", data=data))


def test_release_old_baseline_without_api_declarations_is_not_assumed_compatible(tmp_path):
    data = fixture_data()
    for key in tuple(data[SURFACE]["surface"]):
        if key.startswith("api."):
            del data[SURFACE]["surface"][key]
    previous = bundle(tmp_path, "legacy-baseline", data=data)
    with pytest.raises(ValueError, match="MAJOR.*api.tool"):
        checker().require_compatible(previous, bundle(tmp_path, "patch", version="4.0.1"))


def test_agentspec_schema_breaking_change_needs_major(tmp_path):
    before = bundle(tmp_path, "previous")
    changed = fixture_data()
    changed[AGENT_SCHEMA]["required"].append("skill_search")
    after = bundle(tmp_path, "minor", version="4.1.0", data=changed)
    with pytest.raises(ValueError, match="MAJOR.*required"):
        checker().require_compatible(before, after)
    checker().require_compatible(before, bundle(tmp_path, "major", version="5.0.0", data=changed))


@pytest.mark.parametrize("attack", ["type", "enum", "additionalProperties", "ref", "unknown", "contract", "message", "event"])
def test_release_fixture_breaking_forms_refuse_minor(tmp_path, attack):
    before = bundle(tmp_path, "previous")
    data = fixture_data()
    schema = data[AGENT_SCHEMA]
    if attack == "type":
        schema["properties"]["skill_search"]["type"] = "string"
    elif attack == "enum":
        schema["properties"]["audience"]["enum"] = ["customer"]
    elif attack == "additionalProperties":
        schema["additionalProperties"] = True
    elif attack == "ref":
        schema["properties"]["budget"]["$ref"] = "#/$defs/LimitsSpec"
    elif attack == "unknown":
        schema["x-unknown-constraint"] = "unproved"
    elif attack == "contract":
        data[SURFACE]["surface"]["ToolSpec"]["fields"]["name"]["type"] = "int"
    elif attack == "message":
        key = next(key for key in data if key.endswith("/tool_call.json"))
        data[key]["messages"][0]["parts"][0]["part_kind"] = "unreadable"
    else:
        data[WIRE_SCHEMA]["$defs"]["Event"]["required"].remove("payload")
    with pytest.raises(ValueError, match="MAJOR"):
        checker().require_compatible(before, bundle(tmp_path, "changed", version="4.1.0", data=data))
    checker().require_compatible(before, bundle(tmp_path, "major", version="5.0.0", data=data))


def test_release_fixture_additive_requires_minor_and_docs_need_no_bump(tmp_path):
    before = bundle(tmp_path, "previous")
    data = fixture_data()
    data[AGENT_SCHEMA]["properties"]["synthetic_optional"] = {"type": "string", "default": ""}
    for target in ("4.0.0", "4.0.1"):
        with pytest.raises(ValueError, match="MINOR"):
            checker().require_compatible(before, bundle(tmp_path, target, version=target, data=data))
    checker().require_compatible(before, bundle(tmp_path, "minor", version="4.1.0", data=data))
    docs = fixture_data()
    docs[AGENT_SCHEMA]["description"] = "Updated schema documentation."
    assert checker().require_compatible(before, bundle(tmp_path, "docs", data=docs)) == []


@pytest.mark.parametrize("enum,expected", [("EventType", "minor"), ("Profile", "minor"),
                                         ("RunStatus", "major"), ("EffectClass", "major"),
                                         ("OutcomeKind", "major"), ("LimitReason", "major")])
def test_release_contract_enum_rules_follow_spec01(tmp_path, enum, expected):
    before = bundle(tmp_path, "previous")
    data = fixture_data()
    data[SURFACE]["surface"][enum]["members"]["SYNTHETIC"] = "synthetic"
    if expected == "major":
        with pytest.raises(ValueError, match="MAJOR"):
            checker().require_compatible(before, bundle(tmp_path, "minor", version="4.1.0", data=data))
    else:
        with pytest.raises(ValueError, match="MINOR"):
            checker().require_compatible(before, bundle(tmp_path, "patch", version="4.0.1", data=data))
        checker().require_compatible(before, bundle(tmp_path, "minor", version="4.1.0", data=data))


@pytest.mark.parametrize("attack", ["commit", "tree", "unknown", "manifest-version", "duplicates", "hash", "missing", "traversal", "unlisted", "duplicate-json", "nan", "oversize", "surface-version", "sdk-version", "unknown-ref"])
def test_release_bundle_refuses_unverifiable_fixture_provenance(tmp_path, attack):
    def manifest_change(manifest):
        if attack in ("commit", "tree"):
            manifest["source_" + attack] = "c" * 40
        elif attack == "unknown":
            manifest["untrusted_option"] = True
        elif attack == "manifest-version":
            manifest["schema"] = True
        elif attack == "duplicates":
            manifest["files"].append(deepcopy(manifest["files"][0]))
        elif attack == "hash":
            manifest["files"][0]["sha256"] = "0" * 64
        elif attack == "traversal":
            manifest["files"][0]["path"] = "../outside.json"

    def members_change(members):
        if attack == "missing":
            del members[AGENT_SCHEMA]
        elif attack == "unlisted":
            members["unexpected.py"] = b"raise RuntimeError('never execute')"
        elif attack == "duplicate-json":
            members["release-fixtures.json"] = members["release-fixtures.json"][:-1] + b',"schema":1}'
        elif attack == "nan":
            members["release-fixtures.json"] = members["release-fixtures.json"][:-1] + b',"unknown":NaN}'
        elif attack == "oversize":
            members["release-fixtures.json"] += b" " * (4 * 1024 * 1024 + 1)

    data = fixture_data()
    if attack == "surface-version":
        manifest_change = lambda manifest: manifest.update(contracts_version="99.0.0")
    elif attack == "sdk-version":
        key = next(key for key in data if key.endswith("/tool_call.json"))
        data[key]["sdk_version"] = "99.0.0"
    elif attack == "unknown-ref":
        data[AGENT_SCHEMA]["properties"]["budget"]["$ref"] = "https://untrusted.invalid/schema.json"
    with pytest.raises(ValueError):
        bundle(tmp_path, "invalid", data=data, manifest_change=manifest_change, members_change=members_change)


def test_release_bundle_refuses_duplicate_archive_members(tmp_path):
    bundle(tmp_path, "valid")
    path = tmp_path / "valid.zip"
    with pytest.warns(UserWarning, match="Duplicate name"):
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr(AGENT_SCHEMA, b"{}")
    with pytest.raises(ValueError, match="Duplicate"):
        checker().load_bundle(path, expected_commit=COMMIT, expected_tree=TREE)


def test_release_bundle_requires_complete_contract_inventory_and_version_identity(tmp_path):
    data = fixture_data()
    del data[WIRE_SCHEMA]
    with pytest.raises(ValueError, match="inventory"):
        bundle(tmp_path, "incomplete", data=data)
    bundle(tmp_path, "valid")
    with pytest.raises(ValueError, match="version"):
        checker().load_bundle(tmp_path / "valid.zip", expected_commit=COMMIT, expected_tree=TREE,
                              expected_version="0.2.0")


def test_agentspec_deprecation_requires_prior_minor_warning_and_major_removal(tmp_path):
    initial = bundle(tmp_path, "previous")
    data = fixture_data()
    field = data[AGENT_SCHEMA]["properties"]["skill_search"]
    field.update(deprecated=True, **{"x-deprecated-since": "4.1.0"})
    with pytest.raises(ValueError, match="deprecat"):
        bundle(tmp_path, "future-warning", version="4.0.1", data=data)
    warned = bundle(tmp_path, "warned", version="4.1.0", data=data)
    checker().require_compatible(initial, warned)
    removed = deepcopy(data)
    del removed[AGENT_SCHEMA]["properties"]["skill_search"]
    with pytest.raises(ValueError, match="MAJOR"):
        checker().require_compatible(warned, bundle(tmp_path, "minor-removal", version="4.2.0", data=removed))
    checker().require_compatible(warned, bundle(tmp_path, "major-removal", version="5.0.0", data=removed))
    invalid = fixture_data()
    invalid[AGENT_SCHEMA]["properties"]["skill_search"]["deprecated"] = True
    with pytest.raises(ValueError, match="deprecat"):
        bundle(tmp_path, "missing-since", data=invalid)


def test_agentspec_removal_cannot_declare_notice_in_same_candidate(tmp_path):
    previous = bundle(tmp_path, "previous")
    data = fixture_data()
    del data[AGENT_SCHEMA]["properties"]["skill_search"]
    with pytest.raises(ValueError, match="prior.*deprecation"):
        checker().require_compatible(previous, bundle(tmp_path, "removed", version="5.0.0", data=data))


def test_release_semver_cli_requires_previous_or_explicit_first_release(tmp_path, capsys):
    module = checker()
    assert callable(getattr(module, "main", None)), "Release comparison CLI is missing"
    bundle(tmp_path, "current")
    args = ["--current", str(tmp_path / "current.zip"), "--current-commit", COMMIT,
            "--current-tree", TREE, "--current-version", "0.1.0"]
    assert module.main(args) == 1
    assert "previous" in capsys.readouterr().err.lower()
    assert module.main(args + ["--first-release"]) == 0
    assert "first release" in capsys.readouterr().out.lower()
    bundle(tmp_path, "previous")
    assert module.main(args + ["--previous", str(tmp_path / "previous.zip"),
                              "--previous-commit", COMMIT, "--previous-tree", TREE,
                              "--previous-version", "0.1.0"]) == 0
    assert "compatible" in capsys.readouterr().out.lower()


def test_release_semver_preserves_pre_one_minor_break_rule(tmp_path):
    before = bundle(tmp_path, "previous", version="0.1.0")
    after = bundle(tmp_path, "candidate", version="0.2.0", api=set(api_names()) - {"ToolSpec"})
    checker().require_compatible(before, after)


@pytest.mark.parametrize("attack", ["boolean-record-version", "boolean-schema-version", "numeric-default"])
def test_release_json_boolean_and_number_identity_cannot_hide_changes(tmp_path, attack):
    data = fixture_data()
    if attack == "numeric-default":
        before = bundle(tmp_path, "before")
        data[AGENT_SCHEMA]["properties"]["skill_search"]["default"] = 1
        with pytest.raises(ValueError, match="MAJOR"):
            checker().require_compatible(before, bundle(tmp_path, "after", version="4.1.0", data=data))
    else:
        if attack == "boolean-record-version":
            data["tests/contracts/golden/records/AgentSpec.minimal.json"]["spec_version"] = True
        else:
            data[AGENT_SCHEMA]["properties"]["spec_version"]["const"] = True
        with pytest.raises(ValueError, match="spec_version"):
            bundle(tmp_path, "invalid", data=data)


@pytest.mark.parametrize("attack", ["cross-schema", "event-boolean", "message-row-sdk"])
def test_release_fixture_versions_bind_surface_and_serialized_envelopes(tmp_path, attack):
    data = fixture_data()
    if attack == "cross-schema":
        data[AGENT_SCHEMA]["properties"]["spec_version"]["const"] = 2
        for key, value in data.items():
            if key.startswith("tests/contracts/golden/records/AgentSpec."):
                value["spec_version"] = 2
    elif attack == "event-boolean":
        data["tests/contracts/golden/records/Event.minimal.json"]["schema_version"] = True
    else:
        data["tests/contracts/golden/records/MessageRow.user_prompt.json"]["sdk_version"] = "99.0.0"
    with pytest.raises(ValueError, match="version"):
        bundle(tmp_path, "invalid", data=data)
