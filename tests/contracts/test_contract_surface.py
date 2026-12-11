"""T01.08: the contract surface snapshot, and the bump rule that goes with it (work item 01.08; spec 01
section 4.2 "Versioning and golden fixtures"; section 5 row 01.08).

``tests/contracts/golden/surface.json`` holds the public surface of ``agentogami.contracts`` (every name in
``__all__``: its kind, and for a record each field with its type, whether it is required and its default;
for an enum its members, each name with its value; for a port each method's signature; and so on) next to ``CONTRACTS_VERSION``.
``surface_snapshot.py`` builds it (``contract_surface``), classifies a change to it by spec 01 section
4.2's table (``required_bump``) and checks the version moved enough (``check_bump``). Its ``--write``
refuses to regenerate the snapshot unless the bump covers the change, so the bump is enforced at the
moment the surface changes; this file enforces that the committed snapshot is current.

What this file proves, offline:

* ``test_contract_surface_change_requires_bump`` (the gate): one parametrized case for each row of the
  section 4.2 table (and for the rows the table is silent on, which are MAJOR by default). Each plants
  the change in a copy of the surface and asserts the bump and the exact changes that drove it.
* ``test_contract_surface_change_requires_bump_end_to_end`` (the spec's "done when"): in a temporary
  copy, a field removed from the surface with no version change is refused by ``--write`` and fails
  ``--check``; with the right bump ``--write`` succeeds and ``--check`` then passes. The committed files
  are never touched.
* ``test_check_bump_*``: the version rule, before and after 1.0.0, with no change, backwards, and a MAJOR
  change under a PATCH bump.
* ``test_the_committed_surface_snapshot_is_current``: the snapshot equals ``contract_surface()``, and its
  ``contracts_version`` equals ``CONTRACTS_VERSION``.
* ``test_the_surface_is_the_same_bytes_under_every_hash_seed``: child processes under PYTHONHASHSEED 0, 1
  and 7 print the same bytes, which are the committed file.
* ``test_the_type_renderer_is_canonical`` and the ``describe`` tests: the renderer does not depend on
  ``str(annotation)``, and each kind of name is described by what a caller can depend on.

Pattern from hermes-agent@0a374d167 scripts/ci/check_public_surface.py:diff_surface (L107-127), with
changes: Hermes lists the public names and methods a branch dropped against a git base and is advisory by
default; here the base is the committed snapshot, every kind of change is classified, and the check is a
gate. Pattern from codex@a956835 codex-rs/app-server-protocol/src/schema_fixtures_tests.rs:
json_schema_fixtures_match_generated (L40-44, L121-139), with changes: Codex regenerates the schema into a
temp dir and compares it with the vendored copy, and names the command that rewrites it; here the
generated side is ``contract_surface()``, the failure names the changes and the bump they need, and the
rewrite is refused unless the bump covers them.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import typing
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Union

import pytest
import typing_extensions
from pydantic import BaseModel, ConfigDict, Field

import surface_snapshot as snap
from agentogami import contracts as c

REPO_ROOT = Path(__file__).resolve().parents[2]
HASH_SEEDS = ("0", "1", "7")

Surface = dict[str, Any]


@pytest.fixture(scope="module")
def surface() -> Surface:
    return snap.contract_surface()


def planted(surface: Surface, mutate: Callable[[Surface, Surface], None]) -> tuple[Surface, Surface]:
    """An old and a new surface, both copies of the real one, with `mutate(old, new)` applied."""
    old, new = copy.deepcopy(surface), copy.deepcopy(surface)
    mutate(old, new)
    return old, new


def found(changes: list[snap.Change]) -> list[tuple[str, str]]:
    return sorted((change.bump, change.where) for change in changes)


# ---------------------------------------------------------------------------
# (a) The committed snapshot is current
# ---------------------------------------------------------------------------


def test_the_committed_surface_snapshot_is_current(surface: Surface, capsys: pytest.CaptureFixture[str]) -> None:
    """The snapshot equals `contract_surface()` and carries `CONTRACTS_VERSION`; `--check` agrees."""
    committed = json.loads(snap.SNAPSHOT.read_text(encoding="utf-8"))
    assert set(committed) == {"contracts_version", "surface"}
    assert committed["contracts_version"] == c.CONTRACTS_VERSION
    changes = snap.surface_changes(committed["surface"], surface)
    assert not changes, "the surface changed without its snapshot:\n  " + "\n  ".join(map(str, changes))
    assert committed["surface"] == surface
    assert snap.SNAPSHOT.read_text(encoding="utf-8") == snap.render_snapshot()
    code = snap.main(["--check"])
    assert code == 0, capsys.readouterr().err


def test_the_surface_covers_every_public_name(surface: Surface) -> None:
    """Every contracts name and API-only export has a canonical declaration."""
    from agentogami import api

    assert len(set(c.__all__)) == len(c.__all__), "a name is listed twice in __all__"
    assert set(surface) == set(c.__all__) | {"api." + name for name in set(api.__all__) - set(c.__all__)}
    kinds = {entry["kind"] for entry in surface.values()}
    assert kinds <= {"record", "enum", "port", "error", "class", "constant", "alias", "function", "exempt"}
    for expected in ("record", "enum", "port", "error", "class", "constant", "alias"):
        assert expected in kinds, f"the surface has no {expected} to describe"
    assert surface["Principal"]["kind"] == "record"
    assert surface["RunStatus"]["kind"] == "enum"
    assert surface["UnitOfWork"]["kind"] == "port"
    assert surface["Conflict"]["kind"] == "error"
    assert surface["Secret"]["kind"] == "class"
    assert surface["DIGEST_INPUTS"] == {"kind": "constant", "value": list(c.DIGEST_INPUTS)}
    assert surface["TERMINAL_RUN_STATUSES"]["value"] == ["cancelled", "completed", "failed", "limit_reached"]
    assert surface["CONTRACTS_VERSION"] == {"kind": "constant", "value": c.CONTRACTS_VERSION}
    assert surface["Decision"]["kind"] == "alias"
    assert surface["RunStatus"]["members"] == {status.name: status.value for status in c.RunStatus}
    assert list(surface["RunStatus"]["members"]) == sorted(status.name for status in c.RunStatus), "members are sorted by name"


def test_surface_api_only_declarations_capture_signatures_values_and_reachable_types(surface: Surface) -> None:
    assert surface["api.tool"]["kind"] == "function"
    assert surface["api.tool"]["params"] == [
        {"name": "spec", "kind": "positional_or_keyword", "annotation": "ToolSpec"},
    ]
    assert "ToolBinding" in surface["api.tool"]["returns"]
    assert surface["api.ALWAYS"] == {"kind": "constant", "value": {"kind": "always"}}
    assert surface["api.NEVER"] == {"kind": "constant", "value": {"kind": "never"}}
    volatile = surface["api.volatile"]
    assert volatile["params"][0]["name"] == "fn"
    assert "RunIdentity" in volatile["params"][0]["annotation"]
    assert volatile["returns"] == "VolatileBinding"
    binding = volatile["reachable"]["agentogami.kernel.context.volatile.VolatileBinding"]
    assert binding["init"]["params"][0]["name"] == "fn"
    assert "Awaitable[str | None]" in binding["init"]["params"][0]["annotation"]


def test_surface_check_refuses_rebound_contract_reexport(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from agentogami import api

    committed_before = snap.SNAPSHOT.read_bytes()
    monkeypatch.setattr(api, "ToolSpec", c.RunResult)
    assert snap.main(["--check"]) == 1
    error = capsys.readouterr().err
    assert "api.ToolSpec" in error and "agentogami.contracts.ToolSpec" in error
    assert snap.SNAPSHOT.read_bytes() == committed_before
    with pytest.raises(ValueError, match="api.ToolSpec"):
        snap.contract_surface()


def test_nothing_is_exempt_without_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """`EXEMPT` names what cannot be described, each with its reason; an exempt name is still listed, so
    removing it is seen."""
    assert all(reason.strip() for reason in snap.EXEMPT.values())
    assert not set(snap.EXEMPT) - set(c.__all__)
    monkeypatch.setattr(snap, "EXEMPT", {"Secret": "cannot be described"})
    assert snap.contract_surface()["Secret"] == {"kind": "exempt", "reason": "cannot be described"}


# ---------------------------------------------------------------------------
# (b) Each row of spec 01 section 4.2's table, planted in a copy of the surface
# ---------------------------------------------------------------------------


def add_enum_value(name: str, value: str = "x_new") -> Callable[[Surface, Surface], None]:
    def mutate(old: Surface, new: Surface) -> None:
        new[name]["members"] = dict(sorted({**new[name]["members"], value.upper(): value}.items()))

    return mutate


def add_widget_status(old: Surface, new: Surface) -> None:
    # An enum named `...Status` that the spec does not list by name: the pattern catches it.
    old["WidgetStatus"] = copy.deepcopy(old["RunStatus"])
    new["WidgetStatus"] = copy.deepcopy(old["RunStatus"])
    new["WidgetStatus"]["members"]["X_NEW"] = "x_new"


def remove_field(old: Surface, new: Surface) -> None:
    del new["Principal"]["fields"]["subject_id"]


def rename_field(old: Surface, new: Surface) -> None:
    fields = new["Principal"]["fields"]
    fields["subject"] = fields.pop("subject_id")


def retype_field(old: Surface, new: Surface) -> None:
    new["Limits"]["fields"]["spend"]["type"] = "float"


def add_required_field(old: Surface, new: Surface) -> None:
    new["Principal"]["fields"]["nickname"] = {"type": "str", "required": True}


def add_optional_field(old: Surface, new: Surface) -> None:
    new["RunRequest"]["fields"]["priority"] = {"type": "int", "required": False, "default": 0}


GOOGLE_SPEC = "agentogami.kernel.compose.deploy.GoogleSpec"
NEW_PART = "agentogami.kernel.compose.deploy.FuturePart"


def add_optional_field_to_reachable_record(old: Surface, new: Surface) -> None:
    new["api.load_client"]["reachable"][GOOGLE_SPEC]["fields"]["future_option"] = {
        "type": "int", "required": False, "default": 0,
    }


def add_required_field_to_reachable_record(old: Surface, new: Surface) -> None:
    new["api.load_client"]["reachable"][GOOGLE_SPEC]["fields"]["future_option"] = {"type": "int", "required": True}


def retype_reachable_field(old: Surface, new: Surface) -> None:
    new["api.load_client"]["reachable"][GOOGLE_SPEC]["fields"]["client_id"]["type"] = "int"


def add_reachable_record(old: Surface, new: Surface) -> None:
    new["api.load_client"]["reachable"][NEW_PART] = copy.deepcopy(new["api.load_client"]["reachable"][GOOGLE_SPEC])


def remove_reachable_record(old: Surface, new: Surface) -> None:
    del new["api.load_client"]["reachable"][GOOGLE_SPEC]


def add_optional_factory_field(old: Surface, new: Surface) -> None:
    new["CapabilityParts"]["fields"]["future_fixtures"] = {
        "type": "tuple[object, ...]", "required": False, "default_factory": "tuple",
    }


def remove_enum_value(old: Surface, new: Surface) -> None:
    del new["ApprovalStatus"]["members"]["DENIED"]


def rename_enum_member(name: str, member: str, renamed: str) -> Callable[[Surface, Surface], None]:
    """The member gets a new name and keeps its value: no value is added or removed, but `Enum.MEMBER` breaks."""

    def mutate(old: Surface, new: Surface) -> None:
        members = new[name]["members"]
        members[renamed] = members.pop(member)
        new[name]["members"] = dict(sorted(members.items()))

    return mutate


def change_enum_member_value(name: str, member: str, value: str) -> Callable[[Surface, Surface], None]:
    """The member keeps its name and gets a new value: the text a reader stores or compares changes."""

    def mutate(old: Surface, new: Surface) -> None:
        new[name]["members"][member] = value

    return mutate


def change_port_signature(old: Surface, new: Surface) -> None:
    new["ArtifactStore"]["methods"]["put"]["params"][2]["annotation"] = "int"


def make_port_method_async(old: Surface, new: Surface) -> None:
    new["ContextFitter"]["methods"]["fit"]["async"] = True


def add_port_method(old: Surface, new: Surface) -> None:
    new["ContextFitter"]["methods"]["refit"] = copy.deepcopy(new["ContextFitter"]["methods"]["fit"])


def remove_port_attribute(old: Surface, new: Surface) -> None:
    del new["CapabilityDescriptor"]["attributes"]["kernel_compat"]


def remove_port(old: Surface, new: Surface) -> None:
    del new["ContextFitter"]


def change_digest_inputs(old: Surface, new: Surface) -> None:
    new["DIGEST_INPUTS"]["value"] = [*new["DIGEST_INPUTS"]["value"], "tenant"]


def reorder_digest_inputs(old: Surface, new: Surface) -> None:
    new["DIGEST_INPUTS"]["value"] = new["DIGEST_INPUTS"]["value"][::-1]


def remove_name(name: str) -> Callable[[Surface, Surface], None]:
    def mutate(old: Surface, new: Surface) -> None:
        del new[name]

    return mutate


def add_name(entry: dict[str, Any]) -> Callable[[Surface, Surface], None]:
    def mutate(old: Surface, new: Surface) -> None:
        new["BrandNew"] = copy.deepcopy(entry)

    return mutate


def add_port(old: Surface, new: Surface) -> None:
    new["BrandNew"] = copy.deepcopy(new["ContextFitter"])


def add_record_method(old: Surface, new: Surface) -> None:
    new["Scope"]["methods"]["everyone"] = copy.deepcopy(new["Scope"]["methods"]["system"])


def remove_record_method(old: Surface, new: Surface) -> None:
    del new["RunScope"]["methods"]["narrow"]


def change_record_method(old: Surface, new: Surface) -> None:
    new["RunScope"]["methods"]["narrow"]["params"].pop()


def change_field_default(old: Surface, new: Surface) -> None:
    new["ToolSpec"]["fields"]["timeout_s"]["default"] = 60.0


def make_field_optional(old: Surface, new: Surface) -> None:
    new["Principal"]["fields"]["subject_id"].update(required=False, default="anon")


def change_alias(old: Surface, new: Surface) -> None:
    new["McpAllowEntry"]["fields"]["schema_hash"]["alias"] = "schema_digest"


def change_record_config(old: Surface, new: Surface) -> None:
    new["Principal"]["config"]["frozen"] = False


def change_error_bases(old: Surface, new: Surface) -> None:
    new["Cancelled"]["bases"] = ["Exception"]


def change_error_init(old: Surface, new: Surface) -> None:
    new["LimitReached"]["init"]["params"][0]["annotation"] = "str"


def change_terminal_statuses(old: Surface, new: Surface) -> None:
    new["TERMINAL_RUN_STATUSES"]["value"] = ["completed"]


def change_alias_value(old: Surface, new: Surface) -> None:
    new["Decision"]["value"] = new["Decision"]["value"].replace("Deny", "Refuse")


def change_kind(old: Surface, new: Surface) -> None:
    new["Allow"] = copy.deepcopy(new["RunStatus"])


def change_version_only(old: Surface, new: Surface) -> None:
    new["CONTRACTS_VERSION"]["value"] = "9.9.9"


def reorder_fields(old: Surface, new: Surface) -> None:
    new["Principal"]["fields"] = dict(reversed(list(new["Principal"]["fields"].items())))
    new["RunStatus"]["members"] = dict(reversed(list(new["RunStatus"]["members"].items())))


def no_change(old: Surface, new: Surface) -> None:
    return None


MAJOR_ENUMS = (
    # a status enum: any name ending in `Status`
    "RunStatus", "OperationStatus", "ApprovalStatus", "VerificationStatus", "ReservationStatus",
    # the named ones
    "EffectClass", "OutcomeKind", "LimitReason", "OperationResolution", "BudgetScopeKind", "ConflictKind",
)
MINOR_ENUMS = ("EventType", "Profile", "BudgetMode", "ReservationPurpose")
# The enums the table does not name, from the real surface: a new value is MAJOR until the table says more.
UNNAMED_ENUMS = ("PrincipalKind", "AuditMode", "SecretErrorKind", "GrantEndReason")  # GrantEndReason: 03.01

EXAMPLE_RECORD = {"kind": "record", "config": {"frozen": True}, "fields": {}, "methods": {}}
EXAMPLE_ENUM = {"kind": "enum", "members": {"A": "a", "B": "b"}}
EXAMPLE_ERROR = {"kind": "error", "bases": ["Exception"], "init": None}
EXAMPLE_FUNCTION = {"kind": "function", "async": False, "params": [], "returns": "None"}

ROWS: list[Any] = [
    # -- MAJOR rows of the table
    pytest.param(remove_field, "major", [("major", "Principal.fields.subject_id")], id="field-removed"),
    pytest.param(
        rename_field, "major",
        [("major", "Principal.fields.subject_id"), ("major", "Principal.fields.subject")],
        id="field-renamed",
    ),
    pytest.param(retype_field, "major", [("major", "Limits.fields.spend.type")], id="field-retyped"),
    pytest.param(add_required_field, "major", [("major", "Principal.fields.nickname")], id="required-field-added"),
    pytest.param(remove_enum_value, "major", [("major", "ApprovalStatus.members.DENIED")], id="enum-value-removed"),
    # M-3: a member's NAME is surface. `RunStatus.WAITING_APPROVAL` renamed with its value kept breaks every
    # `RunStatus.WAITING_APPROVAL` in a caller (`examples/approved_action/run_agent.py`), though the set of values
    # a reader can see is the same.
    pytest.param(
        rename_enum_member("RunStatus", "WAITING_APPROVAL", "AWAITING_APPROVAL"), "major",
        [("major", "RunStatus.members.WAITING_APPROVAL"), ("major", "RunStatus.members.AWAITING_APPROVAL")],
        id="enum-member-renamed-value-kept",
    ),
    pytest.param(
        rename_enum_member("EventType", "RUN_ADMITTED", "RUN_STARTED"), "major",
        [("major", "EventType.members.RUN_ADMITTED"), ("minor", "EventType.members.RUN_STARTED")],
        id="enum-member-renamed-in-a-MINOR-enum-is-still-major",
    ),
    pytest.param(
        rename_enum_member("PrincipalKind", "USER", "PERSON"), "major",
        [("major", "PrincipalKind.members.USER"), ("major", "PrincipalKind.members.PERSON")],
        id="enum-member-renamed-in-an-unnamed-enum",
    ),
    pytest.param(
        change_enum_member_value("RunStatus", "RUNNING", "in_progress"), "major",
        [("major", "RunStatus.members.RUNNING")],
        id="enum-member-value-changed",
    ),
    pytest.param(
        change_enum_member_value("EventType", "RUN_ADMITTED", "run.started"), "major",
        [("major", "EventType.members.RUN_ADMITTED")],
        id="enum-member-value-changed-in-a-MINOR-enum-is-still-major",
    ),
    *[
        pytest.param(add_enum_value(name), "major", [("major", f"{name}.members.X_NEW")], id=f"value-added-to-{name}")
        for name in MAJOR_ENUMS
    ],
    pytest.param(add_widget_status, "major", [("major", "WidgetStatus.members.X_NEW")], id="value-added-to-a-Status-by-name"),
    pytest.param(change_port_signature, "major", [("major", "ArtifactStore.methods.put.params")], id="port-signature-changed"),
    pytest.param(make_port_method_async, "major", [("major", "ContextFitter.methods.fit.async")], id="port-method-made-async"),
    pytest.param(add_port_method, "major", [("major", "ContextFitter.methods.refit")], id="port-method-added"),
    pytest.param(remove_port_attribute, "major", [("major", "CapabilityDescriptor.attributes.kernel_compat")], id="port-attribute-removed"),
    pytest.param(remove_port, "major", [("major", "ContextFitter")], id="port-removed"),
    pytest.param(change_digest_inputs, "major", [("major", "DIGEST_INPUTS.value")], id="DIGEST_INPUTS-changed"),
    pytest.param(reorder_digest_inputs, "major", [("major", "DIGEST_INPUTS.value")], id="DIGEST_INPUTS-reordered"),
    pytest.param(
        add_required_field_to_reachable_record, "major",
        [("major", f"api.load_client.reachable.{GOOGLE_SPEC}.fields.future_option")],
        id="required-field-added-to-a-reachable-record",
    ),
    pytest.param(
        retype_reachable_field, "major", [("major", f"api.load_client.reachable.{GOOGLE_SPEC}.fields.client_id.type")],
        id="reachable-field-retyped",
    ),
    pytest.param(remove_reachable_record, "major", [("major", f"api.load_client.reachable.{GOOGLE_SPEC}")], id="reachable-record-removed"),
    pytest.param(remove_name("NotFound"), "major", [("major", "NotFound")], id="public-name-removed-error"),
    pytest.param(remove_name("Principal"), "major", [("major", "Principal")], id="public-name-removed-record"),
    pytest.param(remove_name("RunStatus"), "major", [("major", "RunStatus")], id="public-name-removed-enum"),
    pytest.param(remove_name("ApprovalRule"), "major", [("major", "ApprovalRule")], id="public-name-removed-alias"),
    pytest.param(remove_name("Secret"), "major", [("major", "Secret")], id="public-name-removed-class"),
    # -- MINOR rows of the table
    pytest.param(add_optional_field, "minor", [("minor", "RunRequest.fields.priority")], id="optional-field-with-default-added"),
    pytest.param(
        add_optional_field_to_reachable_record, "minor",
        [("minor", f"api.load_client.reachable.{GOOGLE_SPEC}.fields.future_option")],
        id="optional-field-with-default-added-to-a-reachable-record",
    ),
    pytest.param(add_reachable_record, "minor", [("minor", f"api.load_client.reachable.{NEW_PART}")], id="reachable-record-added"),
    pytest.param(
        add_optional_factory_field, "minor", [("minor", "CapabilityParts.fields.future_fixtures")],
        id="optional-field-with-factory-added",
    ),
    *[
        pytest.param(add_enum_value(name), "minor", [("minor", f"{name}.members.X_NEW")], id=f"value-added-to-{name}")
        for name in MINOR_ENUMS
    ],
    pytest.param(add_port, "minor", [("minor", "BrandNew")], id="port-added"),
    pytest.param(add_name(EXAMPLE_RECORD), "minor", [("minor", "BrandNew")], id="new-public-name-record"),
    pytest.param(add_name(EXAMPLE_ENUM), "minor", [("minor", "BrandNew")], id="new-public-name-enum"),
    pytest.param(add_name(EXAMPLE_ERROR), "minor", [("minor", "BrandNew")], id="new-public-name-error"),
    pytest.param(add_name(EXAMPLE_FUNCTION), "minor", [("minor", "BrandNew")], id="new-public-name-function"),
    pytest.param(add_name({"kind": "constant", "value": 3}), "minor", [("minor", "BrandNew")], id="new-public-name-constant"),
    pytest.param(add_record_method, "minor", [("minor", "Scope.methods.everyone")], id="record-method-added"),
    # -- the conservative default: an enum the table does not name gains a value
    *[
        pytest.param(add_enum_value(name), "major", [("major", f"{name}.members.X_NEW")], id=f"unnamed-enum-{name}-gains-a-value")
        for name in UNNAMED_ENUMS
    ],
    # -- changes the table is silent on: MAJOR, because a caller or a reader may depend on them
    pytest.param(remove_record_method, "major", [("major", "RunScope.methods.narrow")], id="record-method-removed"),
    pytest.param(change_record_method, "major", [("major", "RunScope.methods.narrow.params")], id="record-method-changed"),
    pytest.param(change_field_default, "major", [("major", "ToolSpec.fields.timeout_s.default")], id="field-default-changed"),
    pytest.param(
        make_field_optional, "major",
        [("major", "Principal.fields.subject_id.default"), ("major", "Principal.fields.subject_id.required")],
        id="field-made-optional",
    ),
    pytest.param(change_alias, "major", [("major", "McpAllowEntry.fields.schema_hash.alias")], id="field-alias-changed"),
    pytest.param(change_record_config, "major", [("major", "Principal.config.frozen")], id="record-config-changed"),
    pytest.param(change_error_bases, "major", [("major", "Cancelled.bases")], id="error-bases-changed"),
    pytest.param(change_error_init, "major", [("major", "LimitReached.init.params")], id="error-init-changed"),
    pytest.param(change_terminal_statuses, "major", [("major", "TERMINAL_RUN_STATUSES.value")], id="constant-changed"),
    pytest.param(change_alias_value, "major", [("major", "Decision.value")], id="alias-changed"),
    pytest.param(change_kind, "major", [("major", "Allow")], id="name-changed-kind"),
    # -- no surface change
    pytest.param(change_version_only, "none", [], id="the-version-constant-alone-is-not-a-surface-change"),
    pytest.param(reorder_fields, "none", [], id="field-and-value-order-are-not-surface"),
    pytest.param(no_change, "none", [], id="nothing-changed"),
]


@pytest.mark.parametrize(("mutate", "bump", "expected"), ROWS)
def test_contract_surface_change_requires_bump(
    surface: Surface, mutate: Callable[[Surface, Surface], None], bump: str, expected: list[tuple[str, str]]
) -> None:
    """T01.08: a planted change is classified by spec 01 section 4.2's table, with the changes that drove it."""
    old, new = planted(surface, mutate)
    changes = snap.surface_changes(old, new)
    assert found(changes) == sorted(expected), "\n".join(map(str, changes))
    assert snap.required_bump(old, new) == bump


def test_an_enum_the_table_does_not_name_says_so(surface: Surface) -> None:
    """The conservative default is visible in the change itself, and the unnamed enums are the ones the
    table (status enums, the named ones, the MINOR ones) leaves out."""
    unnamed = sorted(name for name, entry in surface.items() if entry["kind"] == "enum" and not snap.enum_is_named(name))
    assert unnamed == sorted(UNNAMED_ENUMS)
    for name in MAJOR_ENUMS + MINOR_ENUMS:
        assert snap.enum_is_named(name), name
    old, new = planted(surface, add_enum_value("PrincipalKind"))
    (change,) = snap.surface_changes(old, new)
    assert "not named" in change.what and "MAJOR" in change.what
    old, new = planted(surface, add_enum_value("RunStatus"))
    (change,) = snap.surface_changes(old, new)
    assert "not named" not in change.what


def test_an_enum_member_change_names_the_member_and_what_happened(surface: Surface) -> None:
    """M-3: a rename reads as the old name removed and the new one added (the value is the same, so it says
    nothing about values); a changed value shows both texts."""
    old, new = planted(surface, rename_enum_member("RunStatus", "WAITING_APPROVAL", "AWAITING_APPROVAL"))
    removed, added = sorted(snap.surface_changes(old, new), key=lambda change: change.where)
    assert (removed.where, removed.what) == ("RunStatus.members.AWAITING_APPROVAL", "member added")
    assert (added.where, added.what) == ("RunStatus.members.WAITING_APPROVAL", "member removed")
    old, new = planted(surface, change_enum_member_value("RunStatus", "RUNNING", "in_progress"))
    (change,) = snap.surface_changes(old, new)
    assert change.what == 'value changed: "running" -> "in_progress"'


def legacy_form(surface: Surface) -> Surface:
    """The surface as the snapshot recorded it before M-3 (2026-10-12): an enum was `{"kind": "enum",
    "values": [its values, sorted]}`, with no member names."""
    old = copy.deepcopy(surface)
    for entry in old.values():
        if entry["kind"] == "enum":
            entry["values"] = sorted(entry.pop("members").values())
    return old


def test_a_snapshot_in_the_old_enum_form_is_the_same_surface_when_the_values_match(surface: Surface) -> None:
    """M-3's format change needs no bump: the old form holds the same values, so it is no surface change.
    With no member names to compare, a removed value is MAJOR and an added one follows the table, as before."""
    assert any(entry["kind"] == "enum" for entry in surface.values())
    old = legacy_form(surface)
    assert all("values" in entry for entry in old.values() if entry["kind"] == "enum")
    assert snap.surface_changes(old, surface) == []
    assert snap.required_bump(old, surface) == "none"

    gone = legacy_form(surface)
    gone["ApprovalStatus"]["values"] = sorted([*gone["ApprovalStatus"]["values"], "x_gone"])
    assert found(snap.surface_changes(gone, surface)) == [("major", "ApprovalStatus.values.x_gone")]

    for name, bump in (("EventType", "minor"), ("RunStatus", "major"), ("PrincipalKind", "major")):
        grew = legacy_form(surface)
        grew[name]["values"].remove(sorted(surface[name]["members"].values())[0])
        (change,) = snap.surface_changes(grew, surface)
        first = min(surface[name]["members"], key=surface[name]["members"].__getitem__)
        assert (change.bump, change.where, change.what.split(" (")[0]) == (bump, f"{name}.members.{first}", "member added")


def test_the_old_enum_form_is_rewritten_in_place_with_no_bump(
    surface: Surface, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The committed snapshot of M-3's day, in the old form at the same version: `--check` says only that the
    file is not canonical, `--write` rewrites it with `members`, and `--check` then passes."""
    work = tmp_path / "surface.json"
    write_snapshot(work, c.CONTRACTS_VERSION, legacy_form(surface))
    argv = ["--snapshot", str(work)]

    assert snap.main([*argv, "--check"]) == 1
    err = capsys.readouterr().err
    assert "not in canonical form" in err and "MAJOR" not in err and "MINOR" not in err
    assert snap.main([*argv, "--write"]) == 0, capsys.readouterr().err
    capsys.readouterr()
    assert work.read_text(encoding="utf-8") == snap.render_snapshot()
    assert json.loads(work.read_text(encoding="utf-8"))["contracts_version"] == c.CONTRACTS_VERSION
    assert snap.main([*argv, "--check"]) == 0


def test_the_most_severe_change_decides(surface: Surface) -> None:
    """Several changes at once: the bump is the largest, and every change is listed."""

    def several(old: Surface, new: Surface) -> None:
        add_optional_field(old, new)
        add_enum_value("EventType")(old, new)
        remove_field(old, new)

    old, new = planted(surface, several)
    assert snap.required_bump(old, new) == "major"
    assert found(snap.surface_changes(old, new)) == [
        ("major", "Principal.fields.subject_id"),
        ("minor", "EventType.members.X_NEW"),
        ("minor", "RunRequest.fields.priority"),
    ]

    def only_minor(old: Surface, new: Surface) -> None:
        add_optional_field(old, new)
        add_enum_value("Profile")(old, new)

    assert snap.required_bump(*planted(surface, only_minor)) == "minor"


# ---------------------------------------------------------------------------
# (c) The version rule
# ---------------------------------------------------------------------------

CHECK_BUMP_CASES = [
    # (old, new, required, passes)
    # no surface change: the version may stay put, or rise
    ("0.1.0", "0.1.0", "none", True),
    ("0.1.0", "0.1.1", "none", True),
    ("1.2.3", "1.2.3", "none", True),
    ("1.2.3", "2.0.0", "none", True),
    # before 1.0.0, any surface change needs at least a MINOR, and a MINOR may break
    ("0.1.0", "0.1.0", "minor", False),
    ("0.1.0", "0.1.0", "major", False),
    ("0.1.0", "0.1.1", "minor", False),
    ("0.1.0", "0.1.1", "major", False),
    ("0.1.0", "0.1.0", "patch", False),
    ("0.1.0", "0.2.0", "patch", True),
    ("0.1.0", "0.2.0", "minor", True),
    ("0.1.0", "0.2.0", "major", True),
    ("0.1.0", "1.0.0", "major", True),
    ("0.9.0", "1.0.0", "major", True),
    # from 1.0.0 on, the table applies exactly
    ("1.0.0", "1.0.0", "patch", False),
    ("1.0.0", "1.0.1", "patch", True),
    ("1.4.2", "1.5.0", "patch", True),
    ("1.0.0", "1.0.0", "minor", False),
    ("1.0.0", "1.0.1", "minor", False),
    ("1.0.0", "1.1.0", "minor", True),
    ("1.4.2", "1.5.0", "minor", True),
    ("1.4.2", "2.0.0", "minor", True),
    ("1.0.0", "1.0.0", "major", False),
    ("1.0.0", "1.0.1", "major", False),  # a MAJOR change with only a PATCH bump
    ("1.0.0", "1.1.0", "major", False),
    ("1.9.9", "1.10.0", "major", False),
    ("1.0.0", "2.0.0", "major", True),
    ("1.4.2", "2.0.0", "major", True),
    # a version that goes backwards always fails
    ("0.2.0", "0.1.0", "none", False),
    ("0.2.0", "0.1.0", "minor", False),
    ("1.2.0", "1.1.9", "none", False),
    ("1.2.3", "1.2.2", "patch", False),
    ("1.0.0", "0.9.9", "major", False),
    ("2.0.0", "1.9.9", "major", False),
]


@pytest.mark.parametrize(("old", "new", "required", "passes"), CHECK_BUMP_CASES, ids=lambda value: str(value))
def test_check_bump_covers_the_change_or_says_why_not(old: str, new: str, required: str, passes: bool) -> None:
    message = snap.check_bump(old, new, required)  # type: ignore[arg-type]
    if passes:
        assert message is None
    else:
        assert isinstance(message, str) and message.strip(), "a refusal says why"


def test_check_bump_messages_name_the_versions_and_the_bump() -> None:
    message = snap.check_bump("1.2.0", "1.2.1", "major")
    assert message is not None and "MAJOR" in message and "1.2.0" in message and "1.2.1" in message and "2.0.0" in message
    message = snap.check_bump("0.1.0", "0.1.0", "major")
    assert message is not None and "MINOR" in message and "0.2.0" in message and "1.0.0" in message
    message = snap.check_bump("1.2.0", "1.1.0", "none")
    assert message is not None and "backwards" in message


def test_check_bump_refuses_a_version_it_cannot_read() -> None:
    for bad in ("1.0", "v1.0.0", "1.0.0-rc1", "", "one.two.three"):
        message = snap.check_bump("1.0.0", bad, "none")
        assert message is not None and "MAJOR.MINOR.PATCH" in message, bad
        message = snap.check_bump(bad, "1.0.0", "none")
        assert message is not None and "MAJOR.MINOR.PATCH" in message, bad
    with pytest.raises(ValueError, match="bump"):
        snap.check_bump("1.0.0", "1.0.0", "huge")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# (d) The spec's "done when": a planted change without its bump fails, end to end
# ---------------------------------------------------------------------------


def write_snapshot(path: Path, version: str, surface: Surface) -> None:
    path.write_text(snap.render_snapshot(version, surface), encoding="utf-8", newline="\n")


def test_surface_missing_baseline_requires_intentional_first_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "surface.json"
    argv = ["--snapshot", str(path)]
    assert snap.main(["--write", *argv]) == 1
    assert "--first-write" in capsys.readouterr().err
    assert not path.exists()
    assert snap.main(["--write", "--first-write", *argv]) == 0
    before = path.read_bytes()
    assert snap.main(["--write", "--first-write", *argv]) == 1
    assert path.read_bytes() == before


def test_surface_non_utf8_snapshot_is_refused_without_rewrite(tmp_path: Path) -> None:
    path = tmp_path / "surface.json"
    path.write_bytes(b"\xff")
    for mode in ("--check", "--write"):
        assert snap.main([mode, "--snapshot", str(path)]) == 1
        assert path.read_bytes() == b"\xff"


@pytest.fixture
def surface_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Callable[..., str]]:
    """Real local Git history; no checkout or mutation of the product repository."""
    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-c", "user.name=Surface test", "-c", "user.email=surface@example.invalid", *args],
            cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        return result.stdout.strip()

    git("init", "--initial-branch=topic")
    monkeypatch.setattr(snap, "REPO_ROOT", tmp_path)
    path = tmp_path / "tests" / "contracts" / "golden" / "surface.json"
    path.parent.mkdir(parents=True)
    return path, git


@pytest.mark.parametrize("mode", ["--check", "--write"])
def test_surface_base_uses_merge_base_even_when_local_snapshot_is_current(
    surface_git_repo: tuple[Path, Callable[..., str]], surface: Surface,
    capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    path, git = surface_git_repo
    old = {**surface, "RemovedName": {"kind": "constant", "value": 1}}
    write_snapshot(path, c.CONTRACTS_VERSION, old)
    git("add", ".")
    git("commit", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    baseline_bytes = git("show", f"{baseline}:tests/contracts/golden/surface.json")
    write_snapshot(path, c.CONTRACTS_VERSION, surface)
    git("add", ".")
    git("commit", "-m", "current local snapshot without bump")
    # main diverged after the common baseline and already has the current snapshot.
    main_tip = git("commit-tree", "HEAD^{tree}", "-p", baseline, "-m", "divergent main")
    git("update-ref", "refs/heads/main", main_tip)
    before = path.read_bytes()
    assert snap.main([mode, "--base", "main", "--snapshot", str(path)]) == 1
    error = capsys.readouterr().err
    assert "RemovedName" in error and "MAJOR bump" in error
    assert baseline in error
    assert path.read_bytes() == before
    assert git("show", f"{baseline}:tests/contracts/golden/surface.json") == baseline_bytes


@pytest.mark.parametrize("baseline", [None, "{broken", "[]"])
def test_surface_base_refuses_missing_or_unreadable_committed_snapshot(
    surface_git_repo: tuple[Path, Callable[..., str]], baseline: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, git = surface_git_repo
    if baseline is not None:
        path.write_text(baseline, encoding="utf-8")
        git("add", ".")
    git("commit", "--allow-empty", "-m", "untrusted baseline")
    git("update-ref", "refs/heads/main", "HEAD")
    path.write_text(snap.render_snapshot(), encoding="utf-8")
    before = path.read_bytes()
    for mode in ("--check", "--write"):
        assert snap.main([mode, "--base", "main", "--snapshot", str(path)]) == 1
        assert ("missing or unreadable baseline" if baseline is None else "unreadable:") in capsys.readouterr().err
        assert path.read_bytes() == before


@pytest.mark.parametrize("mode", ["--check", "--write"])
def test_surface_base_refuses_invalid_utf8_in_committed_constant_without_rewrite(
    surface_git_repo: tuple[Path, Callable[..., str]], surface: Surface,
    capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    path, git = surface_git_repo
    corrupt = copy.deepcopy(surface)
    corrupt["CONTRACTS_VERSION"]["value"] = "\ufffd"
    blob = snap.render_snapshot(c.CONTRACTS_VERSION, corrupt).encode("utf-8").replace(b"\xef\xbf\xbd", b"\xff")
    assert blob.count(b"\xff") == 1
    path.write_bytes(blob)
    git("add", ".")
    git("commit", "-m", "invalid UTF8 inside a committed snapshot constant")
    git("update-ref", "refs/heads/main", "HEAD")
    committed_blob = git("rev-parse", "main:tests/contracts/golden/surface.json")
    path.write_text(snap.render_snapshot(), encoding="utf-8", newline="\n")
    before = path.read_bytes()
    assert snap.main([mode, "--base", "main", "--snapshot", str(path)]) == 1
    error = capsys.readouterr().err
    assert "cannot read Git baseline" in error and "utf-8" in error
    assert path.read_bytes() == before
    assert git("rev-parse", "main:tests/contracts/golden/surface.json") == committed_blob


def test_surface_base_accepts_sufficient_bump_and_check_never_rewrites(
    surface_git_repo: tuple[Path, Callable[..., str]], surface: Surface,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path, git = surface_git_repo
    write_snapshot(path, "0.8.0", {**surface, "RemovedName": {"kind": "constant", "value": 1}})
    git("add", ".")
    git("commit", "-m", "baseline before sufficient minor bump")
    git("update-ref", "refs/heads/main", "HEAD")
    argv = ["--base", "main", "--snapshot", str(path)]
    before = path.read_bytes()
    assert snap.main(["--check", *argv]) == 1
    assert path.read_bytes() == before
    assert snap.main(["--write", *argv]) == 0
    before = path.read_bytes()
    assert snap.main(["--check", *argv]) == 0
    assert path.read_bytes() == before
    assert snap.main(["--check", "--base", "missing-ref", "--snapshot", str(path)]) == 1
    assert "merge-base" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_contract_surface_change_requires_bump_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A field removed from the surface with no version change: `--write` refuses and `--check` exits 1.
    With the right bump `--write` succeeds and `--check` then passes. Everything happens in a temporary copy."""
    committed_before = snap.SNAPSHOT.read_bytes()
    work = tmp_path / "surface.json"
    # The copy starts at 0.1.0 whatever version is committed, so the bumps below stay the ones it names
    # (the surface is read again: it holds `CONTRACTS_VERSION`'s value).
    monkeypatch.setattr(c, "CONTRACTS_VERSION", "0.1.0")
    at_0_1_0 = snap.contract_surface()
    write_snapshot(work, "0.1.0", at_0_1_0)
    argv = ["--snapshot", str(work)]

    def run(*flags: str) -> tuple[int, str]:
        code = snap.main([*argv, *flags])
        return code, capsys.readouterr().err

    # The copy is current to begin with.
    assert run("--check")[0] == 0

    # Plant: the code now lacks a field, and CONTRACTS_VERSION is where it was.
    removed = copy.deepcopy(at_0_1_0)
    del removed["Principal"]["fields"]["subject_id"]
    monkeypatch.setattr(snap, "contract_surface", lambda: copy.deepcopy(removed))
    before = work.read_bytes()

    code, err = run("--write")
    assert code == 1
    assert work.read_bytes() == before, "a refused --write must leave the snapshot alone"
    assert "Principal.fields.subject_id" in err and "MAJOR" in err
    assert "0.1.0" in err and "0.2.0" in err, "the refusal names the version it needs"

    code, err = run("--check")
    assert code == 1
    assert "Principal.fields.subject_id" in err and "MAJOR" in err and "--write" in err

    # A PATCH bump does not cover it before 1.0.0 either.
    monkeypatch.setattr(c, "CONTRACTS_VERSION", "0.1.1")
    assert run("--write")[0] == 1
    assert work.read_bytes() == before

    # The right bump: before 1.0.0 a MINOR may break.
    monkeypatch.setattr(c, "CONTRACTS_VERSION", "0.2.0")
    code, err = run("--write")
    assert code == 0, err
    assert work.read_bytes() != before
    assert work.read_text(encoding="utf-8") == snap.render_snapshot("0.2.0", removed)
    assert json.loads(work.read_text(encoding="utf-8"))["contracts_version"] == "0.2.0"
    assert run("--check") == (0, "")
    assert run("--write") == (0, ""), "writing a current snapshot again changes nothing"

    # The committed files were never touched.
    assert snap.SNAPSHOT.read_bytes() == committed_before


def test_from_1_0_0_the_write_follows_the_table(
    surface: Surface, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After 1.0.0 the bump must match the change: a MINOR change needs a MINOR bump, a MAJOR one a MAJOR bump."""
    work = tmp_path / "surface.json"
    write_snapshot(work, "1.0.0", surface)
    argv = ["--snapshot", str(work)]
    minor, major = copy.deepcopy(surface), copy.deepcopy(surface)
    minor["RunRequest"]["fields"]["priority"] = {"type": "int", "required": False, "default": 0}
    del major["Principal"]["fields"]["subject_id"]

    def attempt(new_surface: Surface, version: str) -> int:
        monkeypatch.setattr(snap, "contract_surface", lambda: copy.deepcopy(new_surface))
        monkeypatch.setattr(c, "CONTRACTS_VERSION", version)
        code = snap.main([*argv, "--write"])
        capsys.readouterr()
        return code

    start = work.read_bytes()
    assert attempt(minor, "1.0.1") == 1 and work.read_bytes() == start
    assert attempt(minor, "1.1.0") == 0 and json.loads(work.read_text(encoding="utf-8"))["contracts_version"] == "1.1.0"

    write_snapshot(work, "1.0.0", surface)
    start = work.read_bytes()
    assert attempt(major, "1.0.1") == 1 and work.read_bytes() == start
    assert attempt(major, "1.1.0") == 1 and work.read_bytes() == start
    assert attempt(major, "0.9.0") == 1 and work.read_bytes() == start, "backwards"
    assert attempt(major, "2.0.0") == 0 and json.loads(work.read_text(encoding="utf-8"))["contracts_version"] == "2.0.0"

    # No surface change: the version may stay, or rise; it may not fall.
    write_snapshot(work, "1.3.0", surface)
    assert attempt(surface, "1.3.0") == 0
    assert attempt(surface, "1.3.1") == 0
    assert attempt(surface, "1.2.0") == 1


def test_the_writer_never_passes_on_a_snapshot_it_cannot_trust(
    surface: Surface, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing snapshot needs `--write --first-write`; an unreadable one fails both (there is
    no baseline to classify against, so deleting it is a decision); a snapshot whose bytes are not the
    canonical form fails `--check` (Codex's per-file comparison)."""
    work = tmp_path / "golden" / "surface.json"
    argv = ["--snapshot", str(work)]

    assert snap.main([*argv, "--check"]) == 1
    assert "missing" in capsys.readouterr().err
    assert snap.main([*argv, "--write", "--first-write"]) == 0
    capsys.readouterr()
    assert work.read_text(encoding="utf-8") == snap.render_snapshot()
    assert snap.main([*argv, "--check"]) == 0
    capsys.readouterr()

    # The same content, written another way: not canonical.
    work.write_text(json.dumps(json.loads(work.read_text(encoding="utf-8"))), encoding="utf-8", newline="\n")
    assert snap.main([*argv, "--check"]) == 1
    assert "canonical" in capsys.readouterr().err
    assert snap.main([*argv, "--write"]) == 0, "the same content in canonical form is a rewrite, not a change"
    capsys.readouterr()

    for garbage in ("{not json", "[]", json.dumps({"contracts_version": "0.1.0"}), json.dumps({"surface": {}})):
        work.write_text(garbage, encoding="utf-8", newline="\n")
        assert snap.main([*argv, "--check"]) == 1
        assert "unreadable" in capsys.readouterr().err
        assert snap.main([*argv, "--write"]) == 1
        assert "unreadable" in capsys.readouterr().err
        assert work.read_text(encoding="utf-8") == garbage

    # A version move with the same surface fails `--check` until `--write` records it.
    write_snapshot(work, "0.1.0", surface)
    monkeypatch.setattr(c, "CONTRACTS_VERSION", "0.1.1")
    assert snap.main([*argv, "--check"]) == 1
    assert "contracts_version" in capsys.readouterr().err
    assert snap.main([*argv, "--write"]) == 0
    capsys.readouterr()
    assert snap.main([*argv, "--check"]) == 0


# ---------------------------------------------------------------------------
# (e) The same bytes under every hash seed
# ---------------------------------------------------------------------------

# `frozenset` constants and defaults are written sorted, but the probe is the proof: the seed is fixed
# when the interpreter starts, so each run is a child process (as in test_contract_goldens.py).
SNAPSHOT_PROBE = """
import sys
sys.path.insert(0, {tests_dir!r})
import surface_snapshot
sys.stdout.buffer.write(surface_snapshot.render_snapshot().encode("utf-8"))
"""


def snapshot_under(seed: str) -> bytes:
    done = subprocess.run(
        [sys.executable, "-c", SNAPSHOT_PROBE.format(tests_dir=str(Path(__file__).resolve().parent))],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONHASHSEED": seed},
        capture_output=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, f"PYTHONHASHSEED={seed}: {done.stderr.decode('utf-8', 'replace')[-2000:]}"
    return done.stdout


def test_the_surface_is_the_same_bytes_under_every_hash_seed() -> None:
    outputs = {seed: snapshot_under(seed) for seed in HASH_SEEDS}
    assert len(set(outputs.values())) == 1, "the surface snapshot changes with PYTHONHASHSEED:\n" + "\n".join(
        f"  seed {seed}: {hashlib.sha256(text).hexdigest()}" for seed, text in outputs.items()
    )
    committed = snap.SNAPSHOT.read_bytes().replace(b"\r\n", b"\n")
    assert outputs[HASH_SEEDS[0]] == committed, "the bytes of the committed snapshot are not what the writer prints"


# ---------------------------------------------------------------------------
# The renderer and the extraction (Hermes tui_gateway/contracts: no str(annotation))
# ---------------------------------------------------------------------------


class _Color(str, Enum):  # a closed string enum, like the contracts' own
    RED = "red"
    BLUE = "blue"


class _Shade(str, Enum):
    RED = "red"
    CRIMSON = "red"  # an alias of RED


class _Probe(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = Field(ge=0, strict=True)
    label: str | None = None
    tags: tuple[Annotated[str, Field(pattern="x")], ...] = ()
    ratio: Annotated[float, Field(gt=0)] = Field(default=1.0, alias="r")
    kind: Literal["a", "b"] = "a"
    colors: frozenset[_Color] = frozenset()
    hidden: object = Field(default=None, exclude=True)


class _Port(typing.Protocol):
    scope: str

    async def fetch(self, key: str, *, limit: int = 3) -> bytes | None: ...

    def size(self) -> int: ...

    def __call__(self, x: int) -> str: ...


class _Boom(RuntimeError):
    def __init__(self, reason: str, code: int = 7) -> None:
        super().__init__(reason, code)


class _Plain:
    def __init__(self, value: str) -> None:
        self.value = value

    def reveal(self) -> str:
        return self.value

    def _hidden(self) -> None: ...


def _plain_function(a: int, /, b: str = "x", *rest: float, flag: bool = False, **extra: object) -> dict[str, int]:
    return {}


TYPE_CASES = [
    # (annotation, canonical text)
    (int, "int"),
    (type(None), "None"),
    (None, "None"),
    (typing.Any, "Any"),
    (object, "object"),
    (int | str, "int | str"),
    (str | int, "str | int"),  # members keep the order they are declared in
    (Union[int, str], "int | str"),
    (Optional[int], "int | None"),
    (int | None, "int | None"),
    (typing.List[int], "list[int]"),
    (list[int], "list[int]"),
    (typing.Mapping[str, int], "Mapping[str, int]"),
    (Mapping[str, int], "Mapping[str, int]"),
    (typing.Tuple[int, ...], "tuple[int, ...]"),
    (tuple[int, str], "tuple[int, str]"),
    (frozenset[str], "frozenset[str]"),
    (dict[str, list[int]], "dict[str, list[int]]"),
    (type[BaseModel], "type[BaseModel]"),
    (typing.Callable[[int, str], bool], "Callable[[int, str], bool]"),
    (Callable[[], None], "Callable[[], None]"),
    (Callable[..., Any], "Callable[..., Any]"),
    (typing.Literal["a", "b"], "Literal[\"a\", \"b\"]"),
    (typing.Literal[1], "Literal[1]"),
    (Annotated[int, Field(ge=0)], "Annotated[int, ge=0]"),
    (typing_extensions.Annotated[int, Field(ge=0)], "Annotated[int, ge=0]"),
    (Annotated[int, Field(ge=0, strict=True)], "Annotated[int, strict=True, ge=0]"),
    (Annotated[str, Field(pattern=r"^\S+$")], "Annotated[str, pattern=\"^\\\\S+$\"]"),
    (Annotated[int, "a doc string"], "int"),  # docs never appear
    (Annotated[int, typing_extensions.Doc("a doc")], "int"),
    (Annotated[int, Field(description="a doc", ge=1)], "Annotated[int, ge=1]"),
    (Optional[Annotated[int, Field(ge=0)]], "Annotated[int, ge=0] | None"),
    (Annotated[int | str, Field(discriminator="kind")], "Annotated[int | str, discriminator=\"kind\"]"),
    (_Color, "_Color"),
    (c.RunStatus, "RunStatus"),
    (c.Principal, "Principal"),
]


@pytest.mark.parametrize(("annotation", "text"), TYPE_CASES, ids=[text for _, text in TYPE_CASES])
def test_the_type_renderer_is_canonical(annotation: Any, text: str) -> None:
    """The text is the same for `typing` and `collections.abc` spellings, for `Optional` and `| None`, and
    for `typing` and `typing_extensions`; a union keeps its declared order; metadata shows as constraints."""
    assert snap.render_type(annotation) == text


def test_a_type_it_cannot_render_is_an_error_not_a_guess() -> None:
    with pytest.raises(TypeError, match="canonically"):
        snap.render_type(typing.ParamSpec("P"))
    with pytest.raises(TypeError, match="canonically"):
        snap.render_type(3.5)


def test_a_contracts_alias_is_expanded_and_a_recursive_one_stops(surface: Surface) -> None:
    """`Pin` and `Name` are the module's own aliases: their pattern is part of every field that uses them.
    `ConfigValue` refers to itself, so the second reference is its name. `JsonValue` is pydantic's: a name."""
    fields = surface["McpAllowEntry"]["fields"]
    assert fields["schema_hash"]["type"] == 'Annotated[str, pattern="^sha256:[0-9a-f]{64}$"]'
    capabilities = surface["AgentSpec"]["fields"]["capabilities"]["type"]
    assert "ConfigValue" in capabilities and capabilities.count("list[ConfigValue]") == 1
    assert surface["PreparedAction"]["fields"]["args"]["type"].startswith("Annotated[Mapping[str, JsonValue]")


def test_describe_a_record() -> None:
    entry = snap.describe("_Probe", _Probe)
    assert entry["kind"] == "record"
    assert entry["config"] == {"extra": "forbid", "frozen": True}
    assert entry["methods"] == {}
    fields = entry["fields"]
    assert fields["count"] == {"type": "Annotated[int, strict=True, ge=0]", "required": True}
    assert fields["label"] == {"type": "str | None", "required": False, "default": None}
    assert fields["tags"] == {"type": 'tuple[Annotated[str, pattern="x"], ...]', "required": False, "default": []}
    assert fields["ratio"] == {
        "type": "Annotated[float, gt=0]", "required": False, "default": 1.0, "alias": "r",
    }
    assert fields["kind"] == {"type": 'Literal["a", "b"]', "required": False, "default": "a"}
    assert fields["colors"] == {"type": "frozenset[_Color]", "required": False, "default": []}
    assert fields["hidden"] == {"type": "object", "required": False, "default": None, "exclude": True}


def test_describe_a_port() -> None:
    entry = snap.describe("_Port", _Port)
    assert entry["kind"] == "port"
    assert entry["attributes"] == {"scope": "str"}
    assert set(entry["methods"]) == {"fetch", "size", "__call__"}, "private names are not surface; a dunder the port declares is"
    assert entry["methods"]["fetch"] == {
        "kind": "method",
        "async": True,
        "params": [
            {"name": "key", "kind": "positional_or_keyword", "annotation": "str"},
            {"name": "limit", "kind": "keyword_only", "annotation": "int", "default": 3},
        ],
        "returns": "bytes | None",
    }
    assert entry["methods"]["size"]["async"] is False and entry["methods"]["size"]["params"] == []
    assert entry["methods"]["__call__"]["returns"] == "str"


def test_describe_an_error_a_class_a_function_and_a_constant() -> None:
    assert snap.describe("_Boom", _Boom) == {
        "kind": "error",
        "bases": ["RuntimeError"],
        "init": {
            "kind": "method",
            "async": False,
            "params": [
                {"name": "reason", "kind": "positional_or_keyword", "annotation": "str"},
                {"name": "code", "kind": "positional_or_keyword", "annotation": "int", "default": 7},
            ],
            "returns": "None",
        },
    }
    assert snap.describe("Cancelled", c.Cancelled)["init"] is None, "an error with no __init__ of its own"
    plain = snap.describe("_Plain", _Plain)
    assert plain["kind"] == "class" and set(plain["methods"]) == {"reveal"} and plain["init"]["params"][0]["name"] == "value"
    assert snap.describe("_plain_function", _plain_function) == {
        "kind": "function",
        "async": False,
        "params": [
            {"name": "a", "kind": "positional_only", "annotation": "int"},
            {"name": "b", "kind": "positional_or_keyword", "annotation": "str", "default": "x"},
            {"name": "rest", "kind": "var_positional", "annotation": "float"},
            {"name": "flag", "kind": "keyword_only", "annotation": "bool", "default": False},
            {"name": "extra", "kind": "var_keyword", "annotation": "object"},
        ],
        "returns": "dict[str, int]",
    }
    assert snap.describe("N", 3) == {"kind": "constant", "value": 3}
    assert snap.describe("S", frozenset({"b", "a", "c"})) == {"kind": "constant", "value": ["a", "b", "c"]}
    assert snap.describe("T", ("b", "a")) == {"kind": "constant", "value": ["b", "a"]}, "a tuple keeps its order"
    assert snap.describe("E", {_Color.RED}) == {"kind": "constant", "value": ["red"]}
    assert snap.describe("Alias", int | None) == {"kind": "alias", "value": "int | None"}
    with pytest.raises(TypeError, match="describe"):
        snap.describe("Odd", object())


def test_describe_an_enum_and_the_methods_of_a_record(surface: Surface) -> None:
    assert snap.describe("_Color", _Color) == {"kind": "enum", "members": {"BLUE": "blue", "RED": "red"}}
    assert list(snap.describe("_Color", _Color)["members"]) == ["BLUE", "RED"], "declared RED first: sorted by name"
    # An alias (a second name for a value) is a name a caller can use too, so it is a member.
    assert snap.describe("_Shade", _Shade) == {"kind": "enum", "members": {"CRIMSON": "red", "RED": "red"}}
    narrow = surface["RunScope"]["methods"]["narrow"]
    assert narrow["kind"] == "method" and narrow["returns"] == "RunScope"
    assert [param["name"] for param in narrow["params"]] == ["tools", "limits", "depth", "deadline"], "self is not a parameter"
    assert all(param["kind"] == "keyword_only" for param in narrow["params"])
    assert surface["Scope"]["methods"]["system"]["kind"] == "classmethod"
    assert surface["BudgetSpec"]["methods"]["per_run_micro"] == {"kind": "property", "returns": "int | None"}
    assert surface["Conflict"]["init"]["params"][2] == {
        "name": "active_run_id", "kind": "positional_or_keyword", "annotation": "str | None", "default": None,
    }
    assert surface["UnitOfWork"]["methods"]["__aenter__"]["async"] is True
    assert surface["UnitOfWorkFactory"]["methods"]["__call__"]["returns"] == "UnitOfWork"
    assert surface["ToolSpec"]["fields"]["audit"] == {"type": "AuditMode", "required": False, "default": "batched"}
    assert surface["ToolSpec"]["fields"]["approval"]["type"] == (
        'Annotated[ApprovalNever | ApprovalAlways | ApprovalWhen, discriminator="kind"]'
    )
    assert surface["AgentSpec"]["fields"]["capabilities"]["default_factory"] == "dict"
    assert surface["AssembledAgent"]["fields"]["engine"]["exclude"] is True
    assert surface["McpAllowEntry"]["fields"]["schema_hash"]["alias"] == "schema"
