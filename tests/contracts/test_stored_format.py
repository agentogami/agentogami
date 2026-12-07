"""RF-03 (review finding K2): the stored-format tripwire. A persisted record that changes so older rows may not read
back fails here until ``STORED_FORMAT_VERSION`` is raised; a change outside what is stored (host settings, deploy-file
records: what moved the contract major to 6, 7 and 8) needs no stored-format bump. See ``stored_format_snapshot.py``.
"""

from __future__ import annotations

import copy
import json

import pytest

import stored_format_snapshot as stored
import surface_snapshot as snap
from agentogami import contracts as c
from agentogami.kernel.runtime import compatibility


@pytest.fixture(scope="module")
def surface():
    return snap.contract_surface()


def _table():
    return dict(compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR)


def _committed():
    return json.loads(stored.SNAPSHOT.read_text(encoding="utf-8"))


def test_the_committed_stored_format_snapshot_is_current(surface, capsys):
    committed = _committed()
    assert committed["stored_format_version"] == compatibility.STORED_FORMAT_VERSION
    persisted = stored.persisted_surface(surface)
    assert stored.refusals(committed, compatibility.STORED_FORMAT_VERSION, _table(), persisted) == []
    assert stored.SNAPSHOT.read_text(encoding="utf-8") == stored.render(surface=persisted)
    assert stored.main(["--check"]) == 0, capsys.readouterr().err


def test_the_persisted_part_is_the_stored_records_not_ports_errors_or_api(surface):
    persisted = stored.persisted_surface(surface)
    for name in ("Run", "Approval", "AgentSpec", "Event", "RunStatus", "DIGEST_INPUTS", "TERMINAL_RUN_STATUSES"):
        assert name in persisted, name
    assert not any(name.startswith("api.") for name in persisted)
    assert snap.VERSION_NAME not in persisted
    assert {entry["kind"] for entry in persisted.values()} <= stored.PERSISTED_KINDS
    assert all("methods" not in entry for entry in persisted.values())


def _plant(surface, change):
    planted = copy.deepcopy(surface)
    change(planted)
    return stored.persisted_surface(planted)


def _drop_run_field(s):
    del s["Run"]["fields"]["contracts_version"]


def _retype_approval_digest(s):
    s["Approval"]["fields"]["digest"]["type"] = "int"


def _remove_status_member(s):
    s["RunStatus"]["members"].pop(next(iter(s["RunStatus"]["members"])))


def _change_digest_inputs(s):
    s["DIGEST_INPUTS"]["value"] = ["client"]


@pytest.mark.parametrize("change", [_drop_run_field, _retype_approval_digest, _remove_status_member,
                                    _change_digest_inputs])
def test_a_persisted_change_without_the_stored_format_bump_is_refused(surface, change):
    committed, version = _committed(), compatibility.STORED_FORMAT_VERSION
    planted = _plant(surface, change)
    [problem] = stored.refusals(committed, version, _table(), planted)
    assert "raise STORED_FORMAT_VERSION" in problem
    # With the bump and the next major mapped to it, the same change is accepted.
    bumped = {**_table(), int(c.CONTRACTS_VERSION.split(".")[0]) + 1: version + 1}
    assert stored.refusals(committed, version + 1, bumped, planted) == []


def test_an_optional_persisted_field_needs_no_stored_format_bump(surface):
    def add_optional(s):
        s["Run"]["fields"]["planted_note"] = {"default": None, "required": False, "type": "str | None"}
    planted = _plant(surface, add_optional)
    assert planted != stored.persisted_surface(surface)
    assert stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(), planted) == []


def test_a_change_to_host_or_deploy_file_records_is_not_a_stored_format_change(surface):
    """The kind of change behind contracts 6.0.0, 7.0.0 and 8.0.0 leaves the persisted part as
    it is, so it needs a contract major but no stored-format bump."""
    api_names = [name for name in surface if name.startswith("api.")]
    assert api_names
    def change_api(s):
        for name in api_names:
            s[name] = {"kind": "function", "planted": True}
        s["IncompatibleContract"] = {"kind": "error", "bases": ["Planted"], "init": None}
    assert _plant(surface, change_api) == stored.persisted_surface(surface)


@pytest.mark.parametrize("edit", ["changed", "dropped"])
def test_the_major_to_format_table_is_append_only(surface, edit):
    table = _table()
    if edit == "changed":
        table[6] = 2
    else:
        del table[6]
    problems = stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, table, stored.persisted_surface(surface))
    assert any("never edit or drop an entry" in problem for problem in problems)


def test_the_stored_format_never_goes_backwards(surface):
    committed = {**_committed(), "stored_format_version": compatibility.STORED_FORMAT_VERSION + 1}
    problems = stored.refusals(committed, compatibility.STORED_FORMAT_VERSION, _table(), stored.persisted_surface(surface))
    assert any("goes backwards" in problem for problem in problems)


def test_write_refuses_a_persisted_change_without_the_bump_and_leaves_the_file(tmp_path, monkeypatch, surface, capsys):
    copy_path = tmp_path / "stored_format.json"
    copy_path.write_text(stored.SNAPSHOT.read_text(encoding="utf-8"), encoding="utf-8")
    planted = _plant(surface, _drop_run_field)
    monkeypatch.setattr(stored, "persisted_surface", lambda surface=None: planted)
    before = copy_path.read_text(encoding="utf-8")
    assert stored.main(["--write"], path=copy_path) == 1
    assert "raise STORED_FORMAT_VERSION" in capsys.readouterr().err
    assert copy_path.read_text(encoding="utf-8") == before
    assert stored.main(["--check"], path=copy_path) == 1


# RF-03 review finding 1: kernel event payloads are stored rows too (`outbox_events.payload`), and `run.admitted` is
# validated again when it is read back (`workspace_reads.py:_admission_payload`). Each registered payload schema is in
# the tripwire, keyed by its event type, with the agentogami models its fields reach.

from pydantic import ConfigDict, Field  # noqa: E402

from agentogami.contracts import EventType  # noqa: E402
from agentogami.kernel.events import registry  # noqa: E402


class _AdmittedHostBodyShorter(registry.RunAdmittedPayload):
    host_body: str | None = Field(default=None, min_length=1, max_length=64)


class _ResumeRequestedGenerationAsText(registry.OpenPayload):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    generation: str


class _HoldReleasedClosed(registry.OpenPayload):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


@pytest.mark.parametrize("event_type, schema", [
    (EventType.RUN_ADMITTED, _AdmittedHostBodyShorter),          # a bound tightened: an old row may be too long
    (EventType.RUN_RESUME_REQUESTED, _ResumeRequestedGenerationAsText),  # a field retyped
    (EventType.HOLD_RELEASED, _HoldReleasedClosed),              # an open payload closed: old rows had any keys
])
def test_an_event_payload_change_without_the_stored_format_bump_is_refused(surface, monkeypatch, capsys, event_type,
                                                                            schema):
    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, event_type, schema)
    problems = stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(),
                               stored.persisted_surface(surface))
    assert len(problems) == 1 and "raise STORED_FORMAT_VERSION" in problems[0], problems
    assert f"event.{event_type.value}" in problems[0]
    assert stored.main(["--check"]) == 1
    capsys.readouterr()


def test_a_changed_nested_event_model_is_refused(surface):
    """`run.admitted`'s `workspace` is a kernel model of its own; its fields are in the tripwire too."""
    events = stored.event_payload_surface()
    key = "event_model.agentogami.kernel.events.registry.WorkspaceAttribution"
    assert set(events[key]["fields"]) >= {"workspace_id", "client_id", "tenant_id", "subject_id", "kind"}
    del events[key]["fields"]["subject_id"]
    [problem] = stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(),
                                stored.persisted_surface(surface), events)
    assert "raise STORED_FORMAT_VERSION" in problem and key in problem


def test_every_event_type_s_payload_is_in_the_committed_snapshot():
    committed = _committed()["event_payloads"]
    assert {f"event.{member.value}" for member in EventType} <= set(committed)
    assert committed["event.run.admitted"]["fields"]["host_body"]["required"] is False
    assert all("methods" not in entry and entry["kind"] == "record" for entry in committed.values())


def test_an_optional_event_payload_field_needs_no_stored_format_bump(surface, monkeypatch):
    class _AdmittedWithNote(registry.RunAdmittedPayload):
        planted_note: str | None = None
    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, EventType.RUN_ADMITTED, _AdmittedWithNote)
    assert stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(),
                           stored.persisted_surface(surface)) == []


# RF-03 second review, finding A: the surface tool's MAJOR is about callers; for stored rows only the direction matters.
# A change that new code reads every old row through is accepted (MINOR for the stored direction); its opposite, and
# anything the classifier cannot prove is a loosening, stays MAJOR.

from typing import Annotated, Literal  # noqa: E402

_ADMITTED_ATTACHMENTS = "event.run.admitted"


def _committed_with(edit):
    committed = _committed()
    edit(committed)
    return committed


def test_the_real_6_0_attachment_bound_widening_is_accepted(surface):
    """Contracts 6.0.0 admitted at most 4 attachments (registry.py at da5b67ed: `max_length=4`); the owner's 2026-11-03
    decision raised it to 8 inside the range the table calls format 1. Replayed against today's registry: accepted."""
    def old_bound(committed):
        field = committed["event_payloads"][_ADMITTED_ATTACHMENTS]["fields"]["attachment_refs"]
        assert field["type"].endswith(", max_length=8]")
        field["type"] = field["type"][: -len("8]")] + "4]"
    assert stored.refusals(_committed_with(old_bound), compatibility.STORED_FORMAT_VERSION, _table(),
                           stored.persisted_surface(surface)) == []


class _AdmittedFourAttachments(registry.RunAdmittedPayload):
    attachment_refs: list[Annotated[str, Field(strict=True, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")]] = (
        Field(default_factory=list, max_length=4))


class _AdmittedOriginNarrowed(registry.RunAdmittedPayload):
    origin: Literal["unclassified"] = "unclassified"


class _AdmittedFreshFromRequired(registry.RunAdmittedPayload):
    fresh_from: str | None


class _AdmittedRevisionGreaterThan(registry.RunAdmittedPayload):
    policy_revision: int = Field(gt=0)   # ge=0 -> gt=0: another bound kind, not provably looser


class _AdmittedOriginWidened(registry.RunAdmittedPayload):
    origin: Literal["authenticated_human", "unclassified", "planted_service"] = "unclassified"


class _AdmittedHostBodyLonger(registry.RunAdmittedPayload):
    host_body: str | None = Field(default=None, min_length=0, max_length=256)


class _ClaimedWorkerOptional(registry.OpenPayload):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)
    generation: int = Field(ge=1)
    segment_id: str
    worker_id: str | None = None


class _ClaimedOpenAndLax(registry.OpenPayload):
    model_config = ConfigDict(extra="allow", frozen=True, hide_input_in_errors=True)
    generation: int = Field(ge=1)
    segment_id: str
    worker_id: str


@pytest.mark.parametrize("event_type, schema", [
    (EventType.RUN_ADMITTED, _AdmittedFourAttachments),      # max_length 8 -> 4
    (EventType.RUN_ADMITTED, _AdmittedOriginNarrowed),       # a Literal loses a value
    (EventType.RUN_ADMITTED, _AdmittedFreshFromRequired),    # optional -> required
    (EventType.RUN_ADMITTED, _AdmittedRevisionGreaterThan),   # ge -> gt: not proven looser
    (EventType.ATTEMPT_ADMITTED, _HoldReleasedClosed),       # extra allow -> forbid
], ids=["bound-8-to-4", "literal-narrowed", "optional-to-required", "ge-to-gt", "allow-to-forbid"])
def test_a_change_old_rows_may_not_pass_still_needs_the_bump(surface, monkeypatch, event_type, schema):
    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, event_type, schema)
    problems = stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(),
                               stored.persisted_surface(surface))
    assert len(problems) == 1 and "raise STORED_FORMAT_VERSION" in problems[0], problems


@pytest.mark.parametrize("event_type, schema", [
    (EventType.RUN_ADMITTED, _AdmittedOriginWidened),        # a Literal grows
    (EventType.RUN_ADMITTED, _AdmittedHostBodyLonger),       # bounds loosen
    (EventType.RUN_CLAIMED, _ClaimedWorkerOptional),         # required -> optional (and str -> str | None)
    (EventType.RUN_CLAIMED, _ClaimedOpenAndLax),             # extra forbid -> allow, strict removed
], ids=["literal-widened", "bounds-loosened", "required-to-optional", "forbid-to-allow-strict-removed"])
def test_a_change_every_old_row_still_passes_needs_no_bump(surface, monkeypatch, event_type, schema):
    monkeypatch.setitem(registry.PAYLOAD_SCHEMAS, event_type, schema)
    assert stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(),
                           stored.persisted_surface(surface)) == []


def test_a_member_added_to_a_status_enum_needs_no_stored_format_bump(surface):
    """The surface tool calls it MAJOR (a caller must handle the new state); every stored row still holds an old one."""
    def add_member(s):
        s["RunStatus"]["members"]["PLANTED"] = "planted"
    assert stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(), _plant(surface, add_member)) == []


@pytest.mark.parametrize("edit", ["validator-added", "default-changed", "alias-added", "union-member-dropped"])
def test_what_the_classifier_cannot_prove_looser_stays_major(surface, edit):
    def change(s):
        field = s["Run"]["fields"]["contracts_version"]
        if edit == "validator-added":
            field["type"] = f"Annotated[{field['type']}, AfterValidator()]"
        elif edit == "default-changed":
            assert field["required"] is False
            field["default"] = "8.0.0"
        elif edit == "alias-added":
            field["alias"] = "planted"
        else:
            assert field["type"] == "str | None", field["type"]
            field["type"] = "str"
    [problem] = stored.refusals(_committed(), compatibility.STORED_FORMAT_VERSION, _table(), _plant(surface, change))
    assert "raise STORED_FORMAT_VERSION" in problem


def test_the_type_reader_respects_quoted_brackets():
    """A pattern holds brackets and commas inside its quotes; the bound outside them is still read."""
    old = 'Annotated[str, pattern="^ws_[0-9a-f]{12}$", max_length=12]'
    assert stored.type_loosens(old, 'Annotated[str, pattern="^ws_[0-9a-f]{12}$", max_length=40]')
    assert not stored.type_loosens(old, 'Annotated[str, pattern="^ws_[0-9a-f]{13}$", max_length=40]')
    assert not stored.type_loosens(old, 'Annotated[str, pattern="^ws_[0-9a-f]{12}$", max_length=11]')
    assert stored.type_loosens('Literal["a", "b"] | None', 'Literal["a", "b", "c"] | int | None')
    assert not stored.type_loosens('Literal["a, b"]', 'Literal["a", "b"]')


# RF-03 review round 3: a union keeps its order (pydantic's smart mode can settle a tie by member order), and a row
# written under `extra="ignore"` may hold keys the old model dropped, so ignore -> allow is not a loosening.

@pytest.mark.parametrize("old, new, accepted", [
    ("str | int", "int | str", False),                 # reordered
    ("str | int", "str | int | None", True),           # appended
    ("str | int", "str | bytes | int", True),          # inserted between, order kept
    ("str | int", "int | bytes | str", False),         # inserted and reordered
    ("str | None", "None | str | bytes", False),
])
def test_a_union_loosens_only_when_its_old_members_keep_their_order(old, new, accepted):
    assert stored.type_loosens(old, new) is accepted


@pytest.mark.parametrize("old, new, accepted", [
    ("forbid", "ignore", True), ("forbid", "allow", True), ("ignore", "allow", False), (None, "allow", False),
    ("allow", "ignore", False), ("ignore", "forbid", False),
])
def test_extra_loosens_only_from_forbid(surface, old, new, accepted):
    def config(s):
        s["Run"]["config"].pop("extra", None)
        if old is not None:
            s["Run"]["config"]["extra"] = old
    def changed(s):
        config(s)
        s["Run"]["config"]["extra"] = new
    committed = {**_committed(), "surface": _plant(surface, config)}
    problems = stored.refusals(committed, compatibility.STORED_FORMAT_VERSION, _table(), _plant(surface, changed))
    assert (problems == []) is accepted, problems
