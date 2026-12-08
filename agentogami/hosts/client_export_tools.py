"""05.44 domain tools in an INTERNAL client export: approved scaffold sources only, as inert files.

What leaves the workspace: for each tool name the owner lists in the export request, the three source
files of its registered, non-revoked revision (`manifest.json`, `tool.py`, `test_tool.py`), read back from the
immutable registration (04.95) and checked against its record: the registration hash, each file's hash, the
reviewed approval hash and the manifest hash. A tool is never taken by listing the workspace's folders, so a
draft, an unapproved revision or a swapped file cannot cross. A manifest that names a credential is refused
(registration already refuses it; this is the second check). Nothing is imported or executed here, and nothing in
the delivered project runs these files: they are the reviewed sources, for the client's own reading.
W7b: a custom tool reaches a delivered agent another way: when its tests pass it is registered as its
generated module (hosts/custom_tools.stage), the spec lists that module, and every export carries it
(client_export.custom_tool_sources); the delivered host runs it in its own process.

Customer exports exclude generated code altogether: the request is refused, not silently narrowed.
"""
from __future__ import annotations

import hashlib
import json
import re

from agentogami.contracts import _text_leak
from brain.ext.scaffold import ScaffoldManifest, manifest_hash
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.scaffold_registration import ScaffoldRegistrationHost, reviewed_hash
from agentogami.hosts.skill_packages import SkillPackageStore

_FILES = ("manifest.json", "tool.py", "test_tool.py")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_TOOLS = 16


def read_registered_tools(store, workspace_id, names):
    """`{name: {"record": ..., "files": {relative path: text}}}`; the caller holds the workspace writer."""
    if len(names) > MAX_TOOLS or len(set(names)) != len(names):
        raise WorkspaceError("domain tools: too many or repeated names")
    registry = store.status(workspace_id).get("scaffold_registry") or {}
    found = {}
    for name in names:
        record = registry.get(name) if _NAME.fullmatch(name) else None
        if (not isinstance(record, dict) or record.get("revoked") is not False or not record.get("approval_id")
                or type(record.get("version")) is not int):
            raise WorkspaceError("domain tools: each tool must be registered and not revoked")
        path = ScaffoldRegistrationHost._location(store, workspace_id, record["registration_id"])
        raw = SkillPackageStore._skill_manifest_bytes(path)
        if hashlib.sha256(raw).hexdigest() != record.get("registration_sha256"):
            raise WorkspaceError("domain tools: registration differs from its record")
        document = json.loads(raw)
        if document["record"] != {key: value for key, value in record.items() if key != "registration_sha256"}:
            raise WorkspaceError("domain tools: registration record changed")
        snapshot = document["snapshot"]
        files = snapshot["files"]
        if set(files) != set(_FILES) or (snapshot["name"], snapshot["version"]) != (name, record["version"]):
            raise WorkspaceError("domain tools: registered files changed")
        for relative in _FILES:
            if hashlib.sha256(files[relative]["content"].encode("utf-8")).hexdigest() != files[relative]["sha256"]:
                raise WorkspaceError("domain tools: registered file differs from its hash")
        if any(_text_leak(files[relative]["content"], prose=True) == "holds a secret-shaped literal" for relative in _FILES):
            # Generated code is model-written: a credential pasted into it must not ship, even though it was approved.
            raise WorkspaceError("domain tools: a source file holds a secret-shaped literal")
        manifest = ScaffoldManifest.from_dict(json.loads(files["manifest.json"]["content"]))
        if ((manifest.name, manifest.version) != (name, record["version"]) or manifest.secret_refs
                or manifest_hash(manifest) != record["manifest_hash"]
                or reviewed_hash(snapshot) != record["approval_hash"]):
            raise WorkspaceError("domain tools: approval or credential boundary changed")
        base = f"tools/{name}/v{record['version']}/"
        found[name] = {"record": {key: record[key] for key in ("name", "version", "approval_hash", "manifest_hash",
            "registration_id", "side_effects", "egress")},
            "files": {base + relative: files[relative]["content"] for relative in _FILES}}
    return found
