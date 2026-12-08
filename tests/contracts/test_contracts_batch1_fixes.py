"""Stage-1 batch-1 contract fixes (the Opus review of 01.01-01.04 and 01.09, "approved with fixes").

The fixes land in `agentogami/contracts.py` before spec 02's skeleton items (02.10, 02.11, 02.20, 02.60)
start, so none of them needs a MAJOR bump later (spec 01 section 4.2; nothing is released, so a name
changes now at no cost). The review IDs are in each docstring:

* I-1: `RunFence`, the predicate every fenced write takes (runtime-hosts.md L45), and `StaleGeneration`.
* I-2: the errors spec 02 names (state-events.md L39; runtime-hosts.md L43): `StateUnavailable`,
  `Conflict` with a closed `ConflictKind`, `NotFound`, `StaleGeneration`; the old `NotDurable`,
  `Fenced` and `RunConflict` are gone.
* `EventDraft`: what `emit(uow, EventDraft)` takes (state-events.md L41).
* M-2, M-7: how a row's JSON payload is reloaded, and what a record holding a read-only JSON object
  cannot do (copy deeply, pickle, hash).
* M-6, M-9: wording and citations in `contracts.py` itself.

The EventType, Reservation and Operation fixes (M-4, M-1, M-3) are tested next to their records in
`test_contracts_runs_events.py`; the old-name error tests were changed in place in
`test_contracts_core.py`.

Contracts carry no behaviour (spec 01 section 4.1), so these are unit tests on the records and the
errors. Expected values are literals from the specs, never recomputed from the module.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import pickle
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentogami import contracts as c

NOW = dt.datetime(2026, 10, 12, 9, 0, tzinfo=dt.timezone.utc)
SOURCE = Path(c.__file__).read_text(encoding="utf-8")
GOLDEN_MESSAGES = Path(__file__).parent / "golden" / "messages"

# ---------------------------------------------------------------------------------------------
# I-1: RunFence.
# ---------------------------------------------------------------------------------------------


def test_a_run_fence_is_a_run_and_its_generation():
    """Runtime-hosts.md L45: "`RunFence(run_id, generation)` is the predicate every fenced write takes,
    part 2's admissions included; a mismatch raises `StaleGeneration`" (I9; design section 8.2: every
    transition is a conditional write on `generation`). It holds those two fields and nothing else."""
    fence = c.RunFence(run_id="run-1", generation=0)
    assert (fence.run_id, fence.generation) == ("run-1", 0)
    assert list(c.RunFence.model_fields) == ["run_id", "generation"]
    assert c.RunFence(run_id="run-1", generation=7) != fence
    assert c.RunFence.model_validate(fence.model_dump(mode="json")) == fence
    with pytest.raises(ValidationError):
        fence.generation = 1  # frozen


@pytest.mark.parametrize("generation", [-1, 1.0, 2.5, "1", True, None])
def test_a_run_fence_generation_is_a_strict_non_negative_int(generation):
    """A fencing token read from loose text, a float or a bool could match the wrong generation (review
    01.02 M-1: counters are strict ints). `Run.generation` and `RunSegment.generation` are the same
    type, so a fence built from a run row is always valid."""
    with pytest.raises(ValidationError):
        c.RunFence(run_id="run-1", generation=generation)


@pytest.mark.parametrize("run_id", ["", " ", "\t", None, 7])
def test_a_run_fence_names_a_run(run_id):
    """A blank run id would fence nothing and match every blank id (review 01.03 M-1)."""
    with pytest.raises(ValidationError):
        c.RunFence(run_id=run_id, generation=1)


@pytest.mark.parametrize("missing", ["run_id", "generation"])
def test_a_run_fence_has_no_defaults(missing):
    fields = {"run_id": "run-1", "generation": 1}
    with pytest.raises(ValidationError):
        c.RunFence(**{name: value for name, value in fields.items() if name != missing})


# ---------------------------------------------------------------------------------------------
# I-2: the errors spec 02 names.
# ---------------------------------------------------------------------------------------------

# State-events.md L39-40 and runtime-hosts.md L43, L45: every error the stage-2 ports raise.
SPEC_02_ERRORS = ("StateUnavailable", "Conflict", "NotFound", "StaleGeneration", "ArtifactMissing")
# runtime-hosts.md L43, and `not_resumable` (the manager's ruling D1 on the 02.35 review: `resume` of an ended run).
CONFLICT_KINDS = ("request_key_reused", "session_busy", "cancel_first", "resolve_first", "not_resumable")
OLD_ERROR_NAMES = ("NotDurable", "Fenced", "RunConflict")


def test_every_error_spec_02_names_is_exported():
    """State-events.md L39 (`StateUnavailable(commit_unknown: bool)`, `Conflict(kind, detail)`,
    `NotFound`), L40 (`ArtifactMissing`) and runtime-hosts.md L45 (`StaleGeneration`): each is in
    `agentogami.contracts` and its `__all__`, none is a `KernelStop` (a refused admission is; these are
    for the caller to map), and `ConflictKind` is exported with them."""
    for name in (*SPEC_02_ERRORS, "ConflictKind", "RunFence", "EventDraft"):
        assert name in c.__all__, name
        assert hasattr(c, name), name
    for name in SPEC_02_ERRORS:
        error = getattr(c, name)
        assert issubclass(error, Exception) and not issubclass(error, c.KernelStop), name
    assert issubclass(c.NotFound, Exception) and issubclass(c.StaleGeneration, Exception)


@pytest.mark.parametrize("name", OLD_ERROR_NAMES)
def test_the_old_error_names_are_gone(name):
    """Review I-2: `NotDurable` is `StateUnavailable`, `Fenced` is `StaleGeneration` and `RunConflict`
    is `Conflict`, with no alias (nothing is released, so no caller needs one). Not in the module, its
    `__all__` or its text, where a docstring would keep the old name alive."""
    assert not hasattr(c, name)
    assert name not in c.__all__
    assert re.search(rf"\b{name}\b", SOURCE) is None


def test_conflict_kinds_are_the_five_the_host_maps_to_409():
    """Runtime-hosts.md L43 (`Conflict(kind)` with kind `request_key_reused`, `session_busy`,
    `cancel_first` or `resolve_first`), `not_resumable` (`resume` of an ended run, the manager's ruling D1
    on the 02.35 review) and L67 (the 409 body is `{kind, active_run_id?, status?}`). A kind outside the
    five is refused, so a caller cannot invent a status the host cannot map."""
    assert tuple(kind.value for kind in c.ConflictKind) == CONFLICT_KINDS
    assert [kind.name for kind in c.ConflictKind] == [kind.upper() for kind in CONFLICT_KINDS]
    for kind in ("request_key_reused", "cancel_first", "resolve_first", "not_resumable"):
        error = c.Conflict(kind, "no run is named")
        assert (error.kind, error.detail, error.active_run_id, error.status) == (
            c.ConflictKind(kind), "no run is named", None, None)
        assert isinstance(error, Exception) and not isinstance(error, c.KernelStop)
    assert c.Conflict(c.ConflictKind.CANCEL_FIRST, "cancel the run first").kind is c.ConflictKind.CANCEL_FIRST
    for bad in ("busy", "Session_Busy", "session busy", "", "conflict", None, 3):
        with pytest.raises(ValueError):
            c.Conflict(bad, "detail")
    with pytest.raises(TypeError):
        c.Conflict()  # a conflict has a kind and a detail


def test_session_busy_names_the_active_run_and_its_status():
    """Runtime-hosts.md L43 (`session_busy(active_run_id, status)`) and the L67 body: the busy-session
    conflict names the run that holds the session and that run's status (scenario J3 "names
    that run"). They are typed attributes, not text in `detail`, so the host builds the 409 body
    without parsing a message. Both are required for this kind; `status` is a `RunStatus`."""
    busy = c.Conflict("session_busy", "the session already has a run", "run-7", "waiting_approval")
    assert (busy.kind, busy.active_run_id, busy.status) == (
        c.ConflictKind.SESSION_BUSY, "run-7", c.RunStatus.WAITING_APPROVAL)
    named = c.Conflict("session_busy", "busy", active_run_id="run-7", status=c.RunStatus.RUNNING)
    assert named.status is c.RunStatus.RUNNING
    for fields in (dict(), dict(active_run_id="run-7"), dict(status="running"), dict(active_run_id=None, status=None)):
        with pytest.raises(ValueError):
            c.Conflict("session_busy", "busy", **fields)
    for bad in ("paused", "Running", "", 4):
        with pytest.raises(ValueError):
            c.Conflict("session_busy", "busy", active_run_id="run-7", status=bad)
    for blank in ("", " "):
        with pytest.raises(ValueError):
            c.Conflict("session_busy", "busy", active_run_id=blank, status="running")


@pytest.mark.parametrize("kind", ["request_key_reused", "cancel_first", "resolve_first", "not_resumable"])
def test_only_session_busy_names_a_run(kind):
    """Only `session_busy` takes `(active_run_id, status)` in the specs (runtime-hosts.md L43), so the
    other kinds refuse them rather than carry a half-specified body to the host."""
    with pytest.raises(ValueError):
        c.Conflict(kind, "detail", active_run_id="run-7")
    with pytest.raises(ValueError):
        c.Conflict(kind, "detail", status="running")


def test_a_conflict_reads_as_its_kind_and_detail():
    assert str(c.Conflict("request_key_reused", "the key was used with another body")) == (
        "request_key_reused: the key was used with another body")


def test_state_unavailable_says_whether_the_commit_may_have_landed():
    """State-events.md L39 and L64, (5) and I12: `StateUnavailable(commit_unknown: bool)`. A lost
    COMMIT acknowledgement is `commit_unknown=True`: the caller stops and never retries, because the
    transaction may have committed. `commit_unknown` has no default, so a raise site cannot forget the
    distinction, and only a bool is accepted (a truthy string would read as "unknown")."""
    assert c.StateUnavailable(True).commit_unknown is True
    assert c.StateUnavailable(commit_unknown=False).commit_unknown is False
    assert not isinstance(c.StateUnavailable(False), c.KernelStop)
    with pytest.raises(TypeError):
        c.StateUnavailable()
    for bad in ("yes", "", 1, 0, None, 1.0):
        with pytest.raises(ValueError):
            c.StateUnavailable(bad)


def test_stale_generation_and_not_found_are_plain_errors():
    """Runtime-hosts.md L45 (`StaleGeneration`) and state-events.md L39 (`NotFound`) carry no fields:
    the fence says only that the caller is stale (I9), and a missing row says only that it is missing
    (a cross-tenant id is `NotFound` too, scenario 12). Neither is a conflict or a kernel stop."""
    for error in (c.StaleGeneration, c.NotFound):
        assert issubclass(error, Exception)
        assert not issubclass(error, (c.KernelStop, c.Conflict))
        assert error().args == ()
        with pytest.raises(error):
            raise error()


@pytest.mark.parametrize("make", [
    pytest.param(lambda: c.Conflict("session_busy", "busy", "run-7", "running"), id="Conflict-busy"),
    pytest.param(lambda: c.Conflict("resolve_first", "resolve the operation"), id="Conflict-resolve"),
    pytest.param(lambda: c.StateUnavailable(True), id="StateUnavailable"),
    pytest.param(lambda: c.StaleGeneration(), id="StaleGeneration"),
    pytest.param(lambda: c.NotFound(), id="NotFound"),
])
def test_the_new_errors_keep_their_fields_through_pickle(make):
    """Review 01.02 M-5: raw args, so a pickle round trip rebuilds the error with its fields (the host
    and the worker may live in other processes)."""
    error = make()
    copied = pickle.loads(pickle.dumps(error))
    assert type(copied) is type(error)
    assert (copied.args, vars(copied), str(copied)) == (error.args, vars(error), str(error))


def test_the_unit_of_work_raises_state_unavailable():
    """The port's contract names the renamed error (state-events.md L39)."""
    assert "StateUnavailable" in c.UnitOfWork.__doc__


# ---------------------------------------------------------------------------------------------
# EventDraft.
# ---------------------------------------------------------------------------------------------

DRAFT = dict(
    type="run.admitted", run_id="run-1", segment_id=None, op_id=None, attempt_id=None, payload={"status": "admitted"},
)
EVENT = dict(
    schema_version=1, event_id="evt-1", seq=1, ts=NOW, type="run.admitted", client_id="acme", session_id="session-1",
    run_id="run-1", segment_id=None, root_run_id="run-1", parent_run_id=None, op_id=None, attempt_id=None,
    payload={"status": "admitted"},
)
ASSIGNED_BY_EVENTS = {"schema_version", "event_id", "seq", "ts"}
FROM_THE_RUN_ROW = {"client_id", "session_id", "root_run_id", "parent_run_id"}


def test_an_event_draft_is_the_callers_part_of_an_event():
    """State-events.md L41 (`emit(uow, EventDraft)`) and 02.20: events allocates `seq` (per run, under the
    sequence lock, in the control transaction), `event_id`, `ts` and `schema_version`; the caller says
    what happened: the type, the run, the segment, operation and attempt it concerns, and the redacted
    payload. The envelope's client, session, root run and parent run are the run's own columns, which
    events reads in the same transaction (an emitter cannot forge another client's id, and budget,
    which holds no session id, needs none). Pattern from opencode `packages/core/src/event.ts:
    commitDurableEvent` (the caller gives the data; the committer assigns `seq`). Every field a draft
    shares with `Event` has the same type."""
    draft = c.EventDraft(**DRAFT)
    assert draft.type is c.EventType.RUN_ADMITTED
    assert set(c.EventDraft.model_fields) == {"type", "run_id", "segment_id", "op_id", "attempt_id", "payload"}
    assert set(c.Event.model_fields) - set(c.EventDraft.model_fields) == ASSIGNED_BY_EVENTS | FROM_THE_RUN_ROW
    for name, field in c.EventDraft.model_fields.items():
        assert field.annotation == c.Event.model_fields[name].annotation, name
    assert c.EventDraft.model_validate_json(draft.model_dump_json()) == draft


@pytest.mark.parametrize("field", sorted(DRAFT))
def test_every_event_draft_field_is_required(field):
    """Like the envelope (design section 5 L481-486): a correlation id that does not apply is `None`,
    given, so an emitter cannot forget a segment, operation or attempt by leaving it out."""
    with pytest.raises(ValidationError):
        c.EventDraft(**{name: value for name, value in DRAFT.items() if name != field})


@pytest.mark.parametrize("assigned", sorted(ASSIGNED_BY_EVENTS | FROM_THE_RUN_ROW))
def test_a_caller_cannot_set_what_events_assigns(assigned):
    """`extra="forbid"`: a draft carrying a `seq`, an `event_id`, a timestamp or the run's identity is
    refused, never dropped, so an emitter cannot choose its place in the order."""
    with pytest.raises(ValidationError):
        c.EventDraft(**DRAFT, **{assigned: EVENT[assigned]})


def test_an_event_draft_names_a_type_in_the_closed_set_and_holds_a_read_only_payload():
    for bad in ("run.status_changed", "tool.decided", "unknown", "", "RUN.ADMITTED"):
        with pytest.raises(ValidationError):
            c.EventDraft(**{**DRAFT, "type": bad})
    for blank in ("", " "):
        for field in ("run_id", "segment_id", "op_id", "attempt_id"):
            with pytest.raises(ValidationError):
                c.EventDraft(**{**DRAFT, field: blank})
    draft = c.EventDraft(**{**DRAFT, "payload": {"lines": [1, 2]}})
    with pytest.raises(TypeError):
        draft.payload["lines"] = []
    with pytest.raises(ValidationError):
        c.EventDraft(**{**DRAFT, "payload": [1]})
    with pytest.raises(ValidationError):
        c.EventDraft(**{**DRAFT, "payload": {"n": float("nan")}})


# ---------------------------------------------------------------------------------------------
# M-7: a record that holds a read-only JSON object does not copy deeply, pickle or hash.
# ---------------------------------------------------------------------------------------------


def _event() -> c.Event:
    return c.Event(**{**EVENT, "payload": {"lines": [1, {"a": 2}]}})


def test_a_record_holding_a_json_object_refuses_deepcopy_pickle_and_hash():
    """Review M-7. The read-only JSON object is a `MappingProxyType` (the only way to freeze a dict all
    the way down), and Python cannot deep-copy, pickle or hash one, so a record that holds one cannot
    be, either: all four raise `TypeError`. This is documented on `_JsonObject` and is a limit to know,
    not a bug to fix: a value crosses a process boundary as `model_dump(mode="json")` and comes back
    through `model_validate`, which rebuilds the read-only form."""
    event = _event()
    with pytest.raises(TypeError):
        copy.deepcopy(event)
    with pytest.raises(TypeError):
        event.model_copy(deep=True)
    with pytest.raises(TypeError):
        pickle.dumps(event)
    with pytest.raises(TypeError):
        hash(event)


def test_a_record_holding_a_json_object_still_copies_shallowly_and_crosses_as_json():
    """The way across a process boundary the docs name: `model_dump(mode="json")` is plain JSON text,
    and `model_validate` rebuilds an equal record. A shallow copy is allowed, because the payload is
    read-only and shared safely."""
    event = _event()
    wire = json.dumps(event.model_dump(mode="json"))
    assert c.Event.model_validate(json.loads(wire)) == event
    assert c.Event.model_validate_json(event.model_dump_json()) == event
    assert copy.copy(event) == event and event.model_copy() == event
    assert event.model_copy(update={"seq": 2}).seq == 2


def test_a_record_with_no_json_object_copies_pickles_and_hashes():
    """The limit is scoped to records that hold a `_JsonObject`: money, a fence and a scope key are
    plain values."""
    for record in (c.Cost(amount=1, currency="USD"), c.RunFence(run_id="run-1", generation=1),
                   c.BudgetScopeKey(kind="root_run", key="run-1", period="run")):
        assert copy.deepcopy(record) == record
        assert pickle.loads(pickle.dumps(record)) == record
        assert isinstance(hash(record), int)


def test_the_json_object_note_says_what_it_cannot_do():
    """The note above `_JsonObject` names the four operations and the way across (review M-7)."""
    note = SOURCE[SOURCE.index("# A JSON object that cannot change after validation"):SOURCE.index("def _thaw(")]
    for word in ("deepcopy", "model_copy(deep=True)", "pickle", "hash(", "TypeError", 'model_dump(mode="json")'):
        assert word in note, word


# ---------------------------------------------------------------------------------------------
# M-2: a message row reloads through model_dump and the SDK's adapter.
# ---------------------------------------------------------------------------------------------


def _message_row(payload: object) -> c.MessageRow:
    return c.MessageRow(
        client_id="acme", tenant_id="acme-north", created_at=NOW, run_id="run-1", idx=1, session_id="session-1",
        segment_id="segment-1", payload=payload, sdk_version="1.107.1", tool_call_ids=(),
    )


def _golden_messages():
    for path in sorted(GOLDEN_MESSAGES.glob("*/*.json")):
        for index, message in enumerate(json.loads(path.read_text(encoding="utf-8"))["messages"]):
            yield pytest.param(message, id=f"{path.parent.name}/{path.stem}/{index}")


def _is_plain_json(value: object) -> bool:
    """Only what `json.loads` returns: dict, list, str, int, float, bool, None."""
    if isinstance(value, dict):
        return all(type(key) is str and _is_plain_json(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_is_plain_json(item) for item in value)
    return value is None or type(value) in (str, int, float, bool)


def test_the_golden_messages_are_there_to_reload():
    assert len(list(_golden_messages())) >= 10


@pytest.mark.parametrize("message", list(_golden_messages()))
def test_a_message_row_reloads_through_model_dump_and_the_sdk_adapter(message):
    """Review M-2; spec 02 state-events.md L51-52 and design section 8.1 L782: a `messages` row holds
    one SDK message as JSON. `row.payload` is a read-only mapping (`json.dumps` cannot read it), so a
    reader reloads with `row.model_dump()["payload"]`, which is plain JSON, and then
    `ModelMessagesTypeAdapter` on a one-message list, as `test_message_goldens.py` does for each
    message alone. The SDK has no message format version, which is why the row stores
    `sdk_version`."""
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    row = _message_row(message)
    payload = row.model_dump()["payload"]
    assert _is_plain_json(payload)
    assert json.loads(json.dumps(payload)) == payload
    (loaded,) = ModelMessagesTypeAdapter.validate_json(json.dumps([payload]).encode("utf-8"))
    assert loaded.kind == message["kind"]
    assert len(loaded.parts) == len(message["parts"])
    # The wire form round-trips too: a row dumped to JSON text and read back is the same row.
    assert c.MessageRow.model_validate_json(row.model_dump_json()) == row


def test_a_message_row_payload_is_read_only_so_json_dumps_needs_model_dump():
    """The trap the docstring names: `json.dumps(row.payload)` raises `TypeError`; `model_dump()` gives
    the plain form."""
    row = _message_row({"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "hi"}]})
    with pytest.raises(TypeError):
        json.dumps(row.payload)
    assert json.loads(json.dumps(row.model_dump()["payload"])) == {
        "kind": "request", "parts": [{"part_kind": "user-prompt", "content": "hi"}]}


def test_the_message_row_docstring_says_how_to_reload_it():
    doc = c.MessageRow.__doc__
    for word in ('model_dump()["payload"]', "ModelMessagesTypeAdapter", "json.dumps"):
        assert word in doc, word


# ---------------------------------------------------------------------------------------------
# M-6, M-9: the citations and claims in the module's own text.
# ---------------------------------------------------------------------------------------------


def test_the_stale_citations_are_corrected():
    """Review M-9 (line numbers at the design's commit 015925f). Design section 8.1: L796 is "Every row
    carries `client_id` and `tenant_id`", L797 "Repositories require a scope derived from the
    `Principal`" (L795 is the heading above them). State-events.md L141 is open question 2, "Columns
    that part 2 requested". The design's section 5 contract block is L465-486. reference's `AgentRun` has
    no non-negative CHECK on its counters, so the module no longer says it does."""
    assert re.search(r"\bL795\b", SOURCE) is None
    assert SOURCE.count("design §8.1 L796") == 2 and "design §8.1 L797" in SOURCE
    assert re.search(r"state-events\.md\s+L141\b", SOURCE)
    assert re.search(r"\bL136\b", SOURCE) is None
    assert "L458–487" not in SOURCE and "design §5 L465–486" in SOURCE
    assert "non-negative counters" not in SOURCE


def test_the_row_shapes_header_does_not_claim_every_column():
    """Review M-6: the section header said a row shape "carries every column" the specs list, which the
    shapes do not (a column that only exists in a later spec's DDL, a lock or an index, is not a
    field). It now says what it holds: the columns the specs name for the writer's record."""
    assert "carries every column" not in SOURCE
