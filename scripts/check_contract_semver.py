"""Offline release fixture compatibility (spec05 release §§4–6, 05.42).

The publication caller authenticates the two release identities. This checker
only reads JSON fixture bytes; it never imports or runs previous-release code.
"""
from __future__ import annotations

import json
import hashlib
import argparse
from pathlib import Path
import re
import stat
import sys
import zipfile

from dataclasses import dataclass

SURFACE = "tests/contracts/golden/surface.json"
AGENT_SCHEMA = "agentogami/schemas/agentspec.schema.json"
WIRE_SCHEMA = "tests/contracts/golden/wire/schema.json"
MINOR_ENUMS = frozenset({"EventType", "Profile", "BudgetMode", "ReservationPurpose"})
ABSENT = object()
# NET-NEW: offline JSON artifact limits, not runtime/product defaults. Current
# fixture set is far smaller; oversized/unknown inputs refuse rather than unzip.
MAX_MEMBER = 4 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_MEMBERS = 2048
FIXED_FILES = frozenset({SURFACE, AGENT_SCHEMA, WIRE_SCHEMA, "tests/contracts/golden/wire/serialized.json"})
RECORD_PATH = re.compile(r"tests/contracts/golden/records/[A-Za-z0-9_]+\.[A-Za-z0-9_]+\.json")
MESSAGE_PATH = re.compile(r"tests/contracts/golden/messages/pydantic-ai-slim-([0-9]+\.[0-9]+\.[0-9]+)/[a-z0-9_]+\.json")


@dataclass
class Bundle:
    manifest: dict
    fixtures: dict


@dataclass(frozen=True)
class Change:
    bump: str
    where: str
    what: str


def load_bundle(path: Path, *, expected_commit: str, expected_tree: str,
                expected_version: str | None = None) -> Bundle:
    """Read a complete ZIP bound to identities authenticated by the caller.

    Hashes prove consistency, not authenticity. Caller05.41 owns tag acquisition
    and verifies that these bytes are the immutable published source's fixtures.
    """
    try:
        if path.stat().st_size > MAX_TOTAL:
            raise ValueError("Fixture archive exceeds byte limit")
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)):
                raise ValueError("Duplicate fixture archive member")
            if len(entries) > MAX_MEMBERS or sum(entry.file_size for entry in entries) > MAX_TOTAL:
                raise ValueError("Fixture archive exceeds inventory limits")
            for entry in entries:
                name = entry.filename
                if name != "release-fixtures.json" and not fixture_path(name):
                    raise ValueError("Unknown or unsafe fixture archive path")
                mode = entry.external_attr >> 16
                if (entry.file_size > MAX_MEMBER or entry.is_dir() or stat.S_ISLNK(mode)
                        or entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise ValueError("Unsupported or oversized fixture archive member")
            manifest = read_json(archive.read("release-fixtures.json"))
            exact_fields(manifest, {"schema", "version", "contracts_version", "source_commit", "source_tree", "api_exports", "files"})
            if type(manifest["schema"]) is not int or manifest["schema"] != 1:
                raise ValueError("Unknown fixture manifest schema")
            version(manifest["version"])
            version(manifest["contracts_version"])
            for field, expected in (("source_commit", expected_commit), ("source_tree", expected_tree)):
                if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40}", expected) or manifest[field] != expected:
                    raise ValueError("Fixture provenance differs from the authenticated " + field)
            if expected_version is not None and manifest["version"] != expected_version:
                raise ValueError("Fixture package version differs from authenticated release version")
            exports = manifest["api_exports"]
            if (not isinstance(exports, list) or not exports or any(not isinstance(name, str) or not name.isidentifier() for name in exports)
                    or exports != sorted(set(exports))):
                raise ValueError("API exports must be a sorted unique name list")
            files = manifest["files"]
            if not isinstance(files, list):
                raise ValueError("Unknown fixture inventory")
            digests = {}
            for item in files:
                exact_fields(item, {"path", "sha256"})
                name, digest = item["path"], item["sha256"]
                if not fixture_path(name) or name in digests or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("Duplicate, unsafe or unverified fixture inventory")
                digests[name] = digest
            if set(names) != set(digests) | {"release-fixtures.json"} or not FIXED_FILES <= digests.keys():
                raise ValueError("Fixture inventory differs from archive contents or lacks a required contract")
            if not any(RECORD_PATH.fullmatch(name) for name in digests) or not any(MESSAGE_PATH.fullmatch(name) for name in digests):
                raise ValueError("Fixture inventory lacks records or versioned messages")
            fixtures = {}
            for name, digest in digests.items():
                content = archive.read(name)
                if hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError("Fixture digest mismatch: " + name)
                fixtures[name] = read_json(content)
        validate_fixtures(manifest, fixtures)
        return Bundle(manifest, fixtures)
    except (OSError, KeyError, TypeError, AttributeError, RecursionError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Fixture bundle cannot be verified") from exc


def fixture_path(name) -> bool:
    return isinstance(name, str) and (name in FIXED_FILES or bool(RECORD_PATH.fullmatch(name) or MESSAGE_PATH.fullmatch(name)))


def exact_fields(value, fields: set[str]) -> None:
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError("Unknown or missing fixture metadata fields")


def read_json(content: bytes):
    # Reuse check_release.py:unique_fields: duplicates are conflicting evidence.
    def unique(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("Duplicate JSON field")
            result[name] = value
        return result

    def nonfinite(_value):
        raise ValueError("Nonfinite JSON value")

    return json.loads(content.decode("utf-8"), object_pairs_hook=unique, parse_constant=nonfinite)


def validate_fixtures(manifest: dict, fixtures: dict) -> None:
    surface = fixtures[SURFACE]
    exact_fields(surface, {"contracts_version", "surface"})
    if surface["contracts_version"] != manifest["contracts_version"] or surface["surface"]["CONTRACTS_VERSION"]["value"] != manifest["contracts_version"]:
        raise ValueError("Fixture contracts_version disagrees with manifest")
    schema, wire = fixtures[AGENT_SCHEMA], fixtures[WIRE_SCHEMA]
    if schema.get("title") != "AgentSpec" or not isinstance(schema.get("properties"), dict) or "Event" not in wire["$defs"]:
        raise ValueError("Fixture schema does not describe the published contract")
    for document in (schema, wire):
        check_refs(document, document)
    for field in schema["properties"].values():
        if "deprecated" in field or "x-deprecated-since" in field:
            try:
                since = version(field.get("x-deprecated-since"))
            except ValueError as exc:
                raise ValueError("AgentSpec deprecation needs its contract minor version") from exc
            if field.get("deprecated") is not True or since > version(manifest["contracts_version"]):
                raise ValueError("AgentSpec deprecation cannot begin in a future contract release")
    spec_version = schema["properties"]["spec_version"].get("const")
    if type(spec_version) is not int or spec_version < 1:
        raise ValueError("AgentSpec schema spec_version must be a positive integer")
    if surface["surface"]["AgentSpec"]["fields"]["spec_version"]["type"] != f"Literal[{spec_version}]":
        raise ValueError("AgentSpec surface spec_version disagrees with schema")
    message_versions = {MESSAGE_PATH.fullmatch(name)[1] for name in fixtures if MESSAGE_PATH.fullmatch(name)}
    for name, fixture in fixtures.items():
        if not isinstance(fixture, dict):
            raise ValueError("Fixture must be a JSON object: " + name)
        if name.startswith("tests/contracts/golden/records/AgentSpec.") and not same_json(fixture.get("spec_version"), spec_version):
            raise ValueError("AgentSpec fixture spec_version disagrees with schema")
        if name.startswith("tests/contracts/golden/records/Event."):
            envelope_version = fixture.get("schema_version")
            if type(envelope_version) is not int or envelope_version < 1:
                raise ValueError("Event fixture schema_version must be a positive integer")
        if name.startswith("tests/contracts/golden/records/MessageRow.") and fixture.get("sdk_version") not in message_versions:
            raise ValueError("MessageRow SDK version has no corresponding message fixtures")
        message = MESSAGE_PATH.fullmatch(name)
        if message and (fixture.get("sdk_version") != message[1] or not isinstance(fixture.get("messages"), list)):
            raise ValueError("Message fixture SDK version/format disagrees with path")


def check_refs(node, root) -> None:
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
                raise ValueError("Only local published schema refs are supported")
            target = root
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    raise ValueError("Unknown local schema ref")
                target = target[part]
        for value in node.values():
            check_refs(value, root)
    elif isinstance(node, list):
        for value in node:
            check_refs(value, root)


def version(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value):
        raise ValueError("Version must be canonical X.Y.Z")
    return tuple(map(int, value.split(".")))


def same_json(left, right) -> bool:
    """JSON strict records distinguish true,1 and1.0; Python equality does not."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_json(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_json(a, b) for a, b in zip(left, right))
    return left == right


# Ported from openclaw@c074824a src/plugin-sdk/api-diff.ts:diffPluginSdkApi,
# with changes: one Python export list; spec01's contract version owns bumps.
def compare_bundles(previous: Bundle, current: Bundle) -> list[Change]:
    before, after = set(previous.manifest["api_exports"]), set(current.manifest["api_exports"])
    changes = ([Change("major", "api." + name, "export removed") for name in sorted(before - after)]
            + [Change("minor", "api." + name, "export added") for name in sorted(after - before)])
    old, new = previous.fixtures, current.fixtures
    for name in sorted(before & after):
        if any(name not in fixtures[SURFACE]["surface"] and "api." + name not in fixtures[SURFACE]["surface"]
               for fixtures in (old, new)):
            changes.append(Change("major", "api." + name, "API declaration absent; compatibility unproved"))
    for path in sorted(old.keys() | new.keys()):
        if path not in new:
            changes.append(Change("major", path, "fixture removed"))
        elif path not in old:
            changes.append(Change("minor", path, "fixture added"))
        elif path == SURFACE:
            changes += surface_changes(old[path]["surface"], new[path]["surface"])
        elif path in (AGENT_SCHEMA, WIRE_SCHEMA):
            changes += schema_changes(old[path], new[path], path)
        elif not same_json(old[path], new[path]):
            safe = optional_serialized_additions(path, old, new)
            changes.append(Change("minor" if safe else "major", path,
                                  "optional defaults serialized" if safe else "serialized fixture changed; compatibility unproved"))
    return changes


JSON_TYPES = {"boolean": bool, "integer": int, "number": float, "string": str,
              "null": type(None), "array": list, "object": dict}


def optional_serialized_additions(path: str, old: dict, new: dict) -> bool:
    """Only declared new optional defaults explain sample additions.

    Existing values, removals, list lengths and strict JSON types stay fixed.
    Records use their surface; wire samples use their local published schemas.
    Unknown/nested record forms are conservatively unproved, never guessed.
    """
    before, after = old[path], new[path]
    if RECORD_PATH.fullmatch(path):
        name = Path(path).name.split(".", 1)[0]
        left = old[SURFACE]["surface"].get(name, {})
        right = new[SURFACE]["surface"].get(name, {})
        if left.get("kind") != "record" or right.get("kind") != "record":
            return False
        def fields(record):
            return {field.get("serialization_alias", field.get("alias", name)): field
                    for name, field in record["fields"].items() if not field.get("exclude")}
        old_fields, new_fields = fields(left), fields(right)
        if not before.keys() <= after.keys():
            return False
        for key, value in after.items():
            if key in before:
                if not same_json(before[key], value):
                    return False
            else:
                field = new_fields.get(key, {})
                kinds = {"bool": bool, "int": int, "float": float, "str": str, "None": type(None)}
                if (key in old_fields or field.get("required") is not False or "default" not in field
                        or not same_json(value, field["default"])
                        or not any(type(value) is kinds.get(part.strip()) for part in field.get("type", "").split(" | "))):
                    return False
        return True
    if path != "tests/contracts/golden/wire/serialized.json":
        return False

    old_root, new_root = old[WIRE_SCHEMA], new[WIRE_SCHEMA]

    def resolve(schema, root):
        seen = set()
        while isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if ref in seen or set(schema) != {"$ref"}:
                return {}
            seen.add(ref)
            target = root
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            schema = target
        return schema if isinstance(schema, dict) else {}

    def walk(was, now, left, right):
        if same_json(was, now):
            return True
        left, right = resolve(left, old_root), resolve(right, new_root)
        if type(was) is not type(now):
            return False
        if isinstance(was, list):
            return (len(was) == len(now) and "items" in left and "items" in right
                    and all(walk(a, b, left["items"], right["items"]) for a, b in zip(was, now)))
        if not isinstance(was, dict) or not was.keys() <= now.keys():
            return False
        old_fields, new_fields = left.get("properties", {}), right.get("properties", {})
        for key, value in now.items():
            if key in was:
                if not walk(was[key], value, old_fields.get(key, {}), new_fields.get(key, {})):
                    return False
            else:
                field = resolve(new_fields.get(key, {}), new_root)
                field_type = field.get("type")
                if (key in old_fields or key in right.get("required", []) or "default" not in field
                        or not same_json(value, field["default"])
                        or not isinstance(field_type, str) or type(value) is not JSON_TYPES.get(field_type)):
                    return False
        return True

    return walk(before, after, {"properties": old_root["models"]}, {"properties": new_root["models"]})


def surface_changes(old: dict, new: dict) -> list[Change]:
    """Reuse spec01's surface_snapshot.py rules without importing runtime code."""
    changes = []
    for name in sorted(old.keys() | new.keys()):
        if name == "CONTRACTS_VERSION" or same_json(old.get(name), new.get(name)):
            continue
        if name not in old:
            changes.append(Change("minor", name, "public name added"))
        elif name not in new:
            changes.append(Change("major", name, "public name removed"))
        else:
            before, after = old[name], new[name]
            if before.get("kind") == after.get("kind") == "enum":
                left, right = before["members"], after["members"]
                safe = all(key in right and same_json(value, right[key]) for key, value in left.items()) and name in MINOR_ENUMS
                changes.append(Change("minor" if safe else "major", name, "enum members changed"))
            elif before.get("kind") == after.get("kind") == "record":
                for key in sorted(before.keys() | after.keys()):
                    left, right = before.get(key), after.get(key)
                    if same_json(left, right):
                        continue
                    if key in ("fields", "methods") and isinstance(left, dict) and isinstance(right, dict):
                        for field in sorted(left.keys() | right.keys()):
                            if same_json(left.get(field), right.get(field)):
                                continue
                            added = field not in left
                            optional = (key == "methods" or (right[field].get("required") is False
                                        and ("default" in right[field] or "default_factory" in right[field]))) if added else False
                            changes.append(Change("minor" if added and optional else "major",
                                                  f"{name}.{key}.{field}", "surface changed"))
                    else:
                        changes.append(Change("major", f"{name}.{key}", "surface changed"))
            else:
                changes.append(Change("major", name, "signature or declaration changed"))
    return changes


def schema_changes(old, new, where: str, enum_name: str = "") -> list[Change]:
    """Bounded actual schema forms; unfamiliar changed constraints need MAJOR.

    Refs are compared as values and every local definition is walked, including
    reachable recursive definitions. No remote resolution or schema execution.
    """
    if same_json(old, new):
        return []
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [Change("major", where, "schema form changed; compatibility unproved")]
    changes = []
    for key in sorted(old.keys() | new.keys()):
        left, right = old.get(key, ABSENT), new.get(key, ABSENT)
        if same_json(left, right) or key in {"title", "description", "$comment", "examples"}:
            continue
        path = where + "." + key
        if key in {"properties", "$defs", "models"} and isinstance(left, dict) and isinstance(right, dict):
            for name in sorted(left.keys() | right.keys()):
                place = path + "." + name
                if name not in right:
                    changes.append(Change("major", place, "schema member removed"))
                elif name not in left:
                    optional = key != "properties" or (name not in new.get("required", []) and "default" in right[name])
                    changes.append(Change("minor" if optional else "major", place, "schema member added"))
                else:
                    changes += schema_changes(left[name], right[name], place, name if key == "$defs" else enum_name)
        elif key == "required" and isinstance(left, list) and isinstance(right, list) and set(left) == set(right):
            continue
        elif key == "enum" and isinstance(left, list) and isinstance(right, list):
            additive = all(any(same_json(item, candidate) for candidate in right) for item in left)
            changes.append(Change("minor" if additive and enum_name in MINOR_ENUMS else "major", path, "enum values changed"))
        elif key == "deprecated" and left is ABSENT and right is True:
            changes.append(Change("minor", path, "field deprecated"))
        elif key == "x-deprecated-since" and left is ABSENT:
            changes.append(Change("minor", path, "deprecation introduced"))
        else:
            changes.append(Change("major", path, "constraint changed; compatibility unproved"))
    return changes


def require_compatible(previous: Bundle, current: Bundle) -> list[Change]:
    changes = compare_bundles(previous, current)
    old, new = version(previous.manifest["contracts_version"]), version(current.manifest["contracts_version"])
    required = max((item.bump for item in changes), key={"minor": 1, "major": 2}.__getitem__, default="none")
    before = previous.fixtures[AGENT_SCHEMA]["properties"]
    after = current.fixtures[AGENT_SCHEMA]["properties"]
    # One published minor containing the warning is enough. No arbitrary extra
    # release wait: the authenticated previous fixture is the notice evidence;
    # a declaration in the candidate cannot backdate that published notice.
    for field in sorted(before.keys() - after.keys()):
        if before[field].get("deprecated") is not True:
            raise ValueError("AgentSpec removal needs prior published minor deprecation warning: " + field)
    if old[0] == 0 and required != "none":
        required = "minor"  # spec01 §4.2: before1.0 a MINOR may break.
    if new < old:
        raise ValueError("contracts_version goes backwards")
    if (required == "major" and new[0] <= old[0]) or (required == "minor" and new[:2] <= old[:2]):
        raise ValueError(f"Needs {required.upper()} contracts_version bump: " + "; ".join(item.where for item in changes))
    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--current-commit", required=True)
    parser.add_argument("--current-tree", required=True)
    parser.add_argument("--current-version", required=True)
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--previous", type=Path)
    baseline.add_argument("--first-release", action="store_true",
                          help="caller has verified that no previous published release exists")
    parser.add_argument("--previous-commit")
    parser.add_argument("--previous-tree")
    parser.add_argument("--previous-version")
    args = parser.parse_args(argv)
    try:
        if args.previous is None and not args.first_release:
            raise ValueError("A verified previous release or explicit --first-release is required")
        current = load_bundle(args.current, expected_commit=args.current_commit, expected_tree=args.current_tree,
                              expected_version=args.current_version)
        if args.first_release:
            if any((args.previous_commit, args.previous_tree, args.previous_version)):
                raise ValueError("First release conflicts with previous-release provenance")
            print("Explicit first release: fixture bundle verified; no invented compatibility baseline.")
            return 0
        if not args.previous_version:
            raise ValueError("Previous release version is required")
        previous = load_bundle(args.previous, expected_commit=args.previous_commit, expected_tree=args.previous_tree,
                               expected_version=args.previous_version)
        changes = require_compatible(previous, current)
    except ValueError as exc:
        print(f"Contract release refused: {exc}", file=sys.stderr)
        return 1
    print(f"Contract fixtures compatible ({len(changes)} changes; contracts_version {current.manifest['contracts_version']}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
