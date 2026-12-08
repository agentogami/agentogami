"""S5: the typed erased lookup wins before any stored run payload is decoded (runtime and state readers).

A receipt is planted straight into `erased_runs` (nothing writes it yet), and the `runs` payload decoders are
made to raise. Each lookup point must still answer `RunErased` from the receipt: the request-key replay in
`_reserve` (plain and stored-mode selection), `result`, operator inspection, the event stream's first read, a
fresh continuation's source, a fresh request key that names an erased target, and `fresh_note`'s source.
An erased key inserts no `run_requests` or `runs` row; another body keeps `request_key_reused`; another
subject, tenant or client never sees the receipt; a run with no receipt behaves as before.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from erased_harness import plant_erased
from runtime_harness import Ports, make_runtime, principal

from agentogami.contracts import Conflict, ConflictKind, NotFound, Scope
from agentogami.kernel.events.stream import EventStream
from agentogami.kernel.runtime import OPERATOR_SCOPE
from agentogami.kernel.runtime.fresh import fresh_fingerprint, fresh_note
from agentogami.kernel.runtime.inspection import read_inspection
from agentogami.kernel.state import SqlUnitOfWorkFactory, repositories
from agentogami.kernel.state.erased import RunErased
from agentogami.kernel.state.request_keys import request_key_digest

pytestmark = pytest.mark.postgres


@pytest.fixture
def arm(monkeypatch):
    """Call after the setup: every stored-run decoder then raises, so a lookup that reaches one proves the
    receipt did not win first."""
    def boom(*args, **kwargs):
        raise AssertionError("a stored run payload was decoded after the erased receipt")

    def armed():
        monkeypatch.setattr(repositories, "run_from_row", boom)
        monkeypatch.setattr(repositories.RunRepository, "get", boom)
        monkeypatch.setattr(repositories.RunRepository, "session_holder", boom)
    return armed


def _started(db, who, key, session=None):
    session = session or db.new_id("sess")
    return session, db.start(who, session, "hello", key)


def _counts(db):
    snapshot = db.snapshot()
    return {name: snapshot[name] for name in ("runs", "run_requests", "outbox_events", "budget_scopes")}


def test_erased_key_replay_is_typed_and_inserts_nothing(runtime_db, arm):
    who, key = principal(runtime_db.new_id("u")), runtime_db.new_id("key")
    session, run_id = _started(runtime_db, who, key)
    plant_erased(runtime_db, run_id)
    arm()
    before = _counts(runtime_db)
    with pytest.raises(RunErased) as erased:
        runtime_db.start(who, session, "hello", key)
    assert erased.value.receipt.run_id == run_id and isinstance(erased.value, NotFound)
    # Another body under the erased key keeps the existing outcome, and a new session does not escape it.
    with pytest.raises(Conflict) as reused:
        runtime_db.start(who, session, "hello changed", key)
    assert reused.value.kind is ConflictKind.REQUEST_KEY_REUSED
    with pytest.raises(Conflict):
        runtime_db.start(who, runtime_db.new_id("other"), "hello", key)
    assert _counts(runtime_db) == before, "an erased key admitted nothing and wrote no request row"


def test_selected_mode_replay_uses_the_receipts_retained_mode(runtime_db, arm):
    who, key, session = principal(runtime_db.new_id("u")), runtime_db.new_id("key"), runtime_db.new_id("sess")

    def start(selected, mode="chat"):
        return runtime_db.run(lambda engine: make_runtime(engine, Ports())._start_authenticated(
            who, session, "hello", key, mode=mode, _selected_mode=selected))
    run_id = start(True)
    plant_erased(runtime_db, run_id)
    before = _counts(runtime_db)
    arm()
    with pytest.raises(RunErased):
        start(True)
    with pytest.raises(RunErased):  # the stored selection, not this call's mode, is the admitted one
        start(True, mode="work")
    with pytest.raises(Conflict):  # an explicit different mode is another body
        start(False, mode="work")
    assert _counts(runtime_db) == before


def test_foreign_subject_tenant_and_client_never_see_the_receipt(runtime_db):
    who = principal(runtime_db.new_id("u"))
    key = runtime_db.new_id("key")
    _, run_id = _started(runtime_db, who, key)
    plant_erased(runtime_db, run_id)
    other_subject = principal(runtime_db.new_id("u"))
    other_tenant = principal(who.subject_id, tenant_id="t-other")
    # The same raw key is another request for another subject or tenant: a fresh admission, no receipt.
    assert runtime_db.start(other_subject, runtime_db.new_id("s"), "hello", key) != run_id
    assert runtime_db.start(other_tenant, runtime_db.new_id("s"), "hello", key) != run_id
    # A run id lookup in another tenant or client is the plain NotFound, never a hint of the receipt.
    for actor in (other_tenant, principal(who.subject_id, client_id="c-other")):
        with pytest.raises(NotFound) as missing:
            runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=actor.client_id).result(run_id, actor))
        assert type(missing.value) is NotFound


def test_a_run_without_a_receipt_replays_and_reads_as_before(runtime_db):
    who, key = principal(runtime_db.new_id("u")), runtime_db.new_id("key")
    session, run_id = _started(runtime_db, who, key)
    assert runtime_db.start(who, session, "hello", key) == run_id
    result = runtime_db.run(lambda engine: make_runtime(engine, Ports()).result(run_id, who))
    assert result.run_id == run_id


def test_result_inspection_and_stream_answer_from_the_receipt(runtime_db, arm):
    who = principal(runtime_db.new_id("u"))
    operator = principal(runtime_db.new_id("op"), scopes=frozenset({OPERATOR_SCOPE}))
    _, run_id = _started(runtime_db, who, runtime_db.new_id("key"))
    plant_erased(runtime_db, run_id)
    arm()
    for actor in (who, operator):
        with pytest.raises(RunErased):
            runtime_db.run(lambda engine: make_runtime(engine, Ports()).result(run_id, actor))
    with pytest.raises(RunErased):
        runtime_db.run(lambda engine: read_inspection(SqlUnitOfWorkFactory(engine), operator, run_id))

    async def stream(engine):
        return [event async for event in EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.05).stream(
            Scope(client_id=who.client_id, tenant_id=who.tenant_id), run_id, 0)]
    with pytest.raises(RunErased):
        runtime_db.run(stream)


def test_fresh_source_erased_wins_before_reservation_and_source_decode(runtime_db, arm):
    who = principal(runtime_db.new_id("u"))
    _, source = _started(runtime_db, who, runtime_db.new_id("key"))
    plant_erased(runtime_db, source)
    arm()
    before = _counts(runtime_db)
    with pytest.raises(RunErased):
        runtime_db.run(lambda engine: make_runtime(engine, Ports())._continue_fresh(source, who, "go on", "fresh-key"))
    assert _counts(runtime_db) == before


def test_fresh_request_key_of_an_erased_target_replays_typed_or_conflicts(runtime_db, arm):
    who = principal(runtime_db.new_id("u"))
    _, source = _started(runtime_db, who, runtime_db.new_id("key"))
    _, target = _started(runtime_db, who, "target-" + runtime_db.new_id("key"))
    key = runtime_db.new_id("fresh")
    runtime_db.execute("UPDATE run_requests SET request_key=:k, fingerprint=:f WHERE run_id=:r", {
        "k": request_key_digest(key), "f": fresh_fingerprint(source, "go on"), "r": target})
    plant_erased(runtime_db, target)
    before = _counts(runtime_db)
    arm()
    with pytest.raises(RunErased) as erased:
        runtime_db.run(lambda engine: make_runtime(engine, Ports())._continue_fresh(source, who, "go on", key))
    assert erased.value.receipt.run_id == target
    with pytest.raises(Conflict) as reused:
        runtime_db.run(lambda engine: make_runtime(engine, Ports())._continue_fresh(source, who, "another body", key))
    assert reused.value.kind is ConflictKind.REQUEST_KEY_REUSED
    assert _counts(runtime_db) == before


def test_fresh_note_refuses_an_erased_source_before_decoding_it(runtime_db, arm):
    who = principal(runtime_db.new_id("u"))
    _, source = _started(runtime_db, who, runtime_db.new_id("key"))
    _, child = _started(runtime_db, who, runtime_db.new_id("key"))
    runtime_db.execute("UPDATE outbox_events SET payload = payload || jsonb_build_object('fresh_from', CAST(:s AS text)) "
                       "WHERE run_id=:r AND type='run.admitted'", {"s": source, "r": child})
    plant_erased(runtime_db, source)
    arm()

    async def note(engine):
        async def fence(uow, _):
            return SimpleNamespace(run_id=child, principal=who)
        runtime = SimpleNamespace(_units=SqlUnitOfWorkFactory(engine), fence=fence, _continuation_note=None)
        lease = SimpleNamespace(scope=Scope(client_id=who.client_id, tenant_id=who.tenant_id), fence=None)
        return await fresh_note(runtime, lease)
    with pytest.raises(RunErased):
        runtime_db.run(note)
