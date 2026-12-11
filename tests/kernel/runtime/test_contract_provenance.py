"""03.27: persisted contract origin is independent of package and SDK labels."""

import pytest
import httpx
from alembic import command
from execute_harness import Rig, Turn
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart
from runtime_harness import CORE_RELEASE, Ports, RuntimeDb, make_runtime, new_id, principal, run_values
from sqlalchemy import insert, select

import agentogami.contracts as contracts
from agentogami.contracts import Conflict, IncompatibleContract, RunFence, Scope
from agentogami.kernel.runtime import RunLease
from agentogami.kernel.runtime.compatibility import require_contract_origin
from agentogami.kernel.state import tables
from agentogami.kernel.state.migrate import alembic_config, upgrade
from agentogami.kernel.state.repositories import run_from_row
from agentogami.testing.db import isolated_schema

UNREADABLE = {"kind": "request", "parts": [{"part_kind": "unknown-sdk-part", "content": "private history"}]}
UNSAFE = [None, "2.bad", "3.0.0", "999.0.0"]


@pytest.mark.parametrize("version", [None, "", "2", "2.5", "2.5.0\n", "2.5.0-private",
                                   pytest.param("9" * 5000 + ".0.0", id="unbounded-major")])
def test_contract_refusal_is_sanitized_and_requires_a_complete_release(version):
    with pytest.raises(IncompatibleContract) as refused:
        require_contract_origin(version)
    assert refused.value.found in {"unknown contracts", "incompatible contracts"}
    assert refused.value.expected == f"contracts {contracts.CONTRACTS_VERSION}"


def seed(db, version, *, status="interrupted", session=None, client=None, requested=False):
    client = client or new_id("client")
    values = run_values(session or new_id("session"), status, client_id=client, resume_requested=requested)
    values.update(core_release=CORE_RELEASE, contracts_version=version)
    db.execute(insert(tables.runs).values(values))
    return values


def message(db, run, *, unreadable=False, sdk="another-readable-sdk-label"):
    payload = UNREADABLE if unreadable else ModelMessagesTypeAdapter.dump_python(
        [ModelRequest(parts=[UserPromptPart("stored input")])], mode="json")[0]
    db.execute(insert(tables.messages).values(client_id=run["client_id"], tenant_id=run["tenant_id"],
        run_id=run["run_id"], session_id=run["session_id"], segment_id="synthetic-segment", idx=0,
        sdk_version=sdk, payload=payload))


def test_admission_stamps_contract_origin_separately_from_package(runtime_db):
    who, session = principal(), new_id("session")
    run_id = runtime_db.start(who, session, "hello", new_id("request"))
    row = runtime_db.run_row(run_id)
    assert row.get("contracts_version") == contracts.CONTRACTS_VERSION
    assert row["core_release"] == CORE_RELEASE != contracts.CONTRACTS_VERSION
    assert run_from_row(row).contracts_version == contracts.CONTRACTS_VERSION


def test_claim_uses_contract_origin_not_installed_package_major(runtime_db):
    client = new_id("client")
    skipped = [seed(runtime_db, version, status="admitted", client=client) for version in UNSAFE]
    compatible = seed(runtime_db, contracts.CONTRACTS_VERSION, status="admitted", client=client)
    # Package labels are provenance only: a different package major cannot replace the contract check.
    runtime_db.execute(tables.runs.update().where(tables.runs.c.run_id == compatible["run_id"]).values(core_release="999.0.0"))
    before = {run["run_id"]: runtime_db.run_row(run["run_id"]) for run in skipped}
    leases = runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=client).claim("worker", 10))
    assert [lease.run_id for lease in leases] == [compatible["run_id"]]
    assert {run["run_id"]: runtime_db.run_row(run["run_id"]) for run in skipped} == before
    assert all(not runtime_db.events(run["run_id"]) and not runtime_db.segments(run["run_id"]) for run in skipped)


@pytest.mark.parametrize("version", UNSAFE)
@pytest.mark.parametrize("already_requested", [False, True])
def test_resume_refuses_unsafe_contract_even_when_already_requested(runtime_db, version, already_requested):
    run = seed(runtime_db, version, requested=already_requested)
    before = runtime_db.snapshot()
    with pytest.raises(IncompatibleContract):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"]).resume(
            run["run_id"], principal(client_id=run["client_id"])))
    assert runtime_db.snapshot() == before


@pytest.mark.parametrize("version", UNSAFE)
def test_start_refuses_contributing_contract_before_supersede_and_key_commit(runtime_db, version):
    history = seed(runtime_db, version, status="completed")
    message(runtime_db, history)
    active = seed(runtime_db, contracts.CONTRACTS_VERSION, status="interrupted",
                  session=history["session_id"], client=history["client_id"])
    before, ports = runtime_db.snapshot(), Ports()
    with pytest.raises(IncompatibleContract):
        runtime_db.start(principal(client_id=history["client_id"]), history["session_id"], "next", "must-rollback",
                         supersede=True, ports=ports)
    assert runtime_db.snapshot() == before
    assert runtime_db.run_row(active["run_id"])["status"] == "interrupted"
    assert ports.root_scope.calls == []


@pytest.mark.parametrize("path", ["own", "history", "load", "recovered"])
def test_execution_and_recovery_loads_refuse_unknown_origin_without_effect(runtime_db, path):
    status = "completed" if path == "history" else "running" if path == "load" else "interrupted"
    run = seed(runtime_db, None, status=status)
    message(runtime_db, run)
    before = runtime_db.snapshot()
    async def check(engine):
        runtime = make_runtime(engine, Ports(), client_id=run["client_id"])
        if path == "load":
            lease = RunLease(run_id=run["run_id"], client_id=run["client_id"], tenant_id="t1", generation=run["generation"],
                             segment_id="synthetic-segment", worker_id=run["lease_owner"],
                             lease_expires_at=run["lease_expires_at"], cancel_requested=False)
            await runtime._load(lease)
        else:
            async with runtime._units(Scope(client_id=run["client_id"], tenant_id="t1")) as uow:
                if path == "own":
                    await runtime._own_messages(uow, run["run_id"])
                elif path == "history":
                    await runtime._history(uow, run["session_id"], "a-new-run")
                else:
                    await runtime._fence_recovered(uow, RunFence(run_id=run["run_id"], generation=run["generation"]))
    with pytest.raises(IncompatibleContract):
        runtime_db.run(check)
    assert runtime_db.snapshot() == before


def test_same_contract_major_uses_sdk_readability_not_sdk_label(runtime_db):
    major = contracts.CONTRACTS_VERSION.split(".")[0]
    run = seed(runtime_db, f"{major}.0.0")
    message(runtime_db, run)
    runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"]).resume(
        run["run_id"], principal(client_id=run["client_id"])))
    assert runtime_db.run_row(run["run_id"])["resume_requested"] is True


@pytest.mark.parametrize("version", UNSAFE)
def test_fresh_continuation_cannot_treat_bad_contract_origin_as_unreadable_sdk(runtime_db, version):
    run = seed(runtime_db, version, status="failed")
    message(runtime_db, run, unreadable=True)
    before = runtime_db.snapshot()
    with pytest.raises(IncompatibleContract):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"])._continue_fresh(
            run["run_id"], principal(client_id=run["client_id"]), "continue", "fresh-must-rollback"))
    assert runtime_db.snapshot() == before


def test_known_contract_unreadable_sdk_allows_fresh_current_target(runtime_db):
    run = seed(runtime_db, contracts.CONTRACTS_VERSION.split(".")[0] + ".0.0")
    message(runtime_db, run, unreadable=True)
    runtime = lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"])
    who = principal(client_id=run["client_id"])
    with pytest.raises(IncompatibleContract):
        runtime_db.run(lambda engine: runtime(engine).resume(run["run_id"], who))
    source_before = runtime_db.run_row(run["run_id"])
    target = runtime_db.run(lambda engine: runtime(engine)._continue_fresh(
        run["run_id"], who, "continue with a fresh SDK segment", "fresh-current"))
    assert runtime_db.run_row(target)["contracts_version"] == contracts.CONTRACTS_VERSION
    assert runtime_db.run_row(target)["core_release"] == CORE_RELEASE
    assert runtime_db.run_row(run["run_id"]) == source_before
    assert runtime_db.rows("messages", "run_id=:r", {"r": run["run_id"]})[0]["payload"] == UNREADABLE


def test_fresh_continuation_keeps_readable_history_on_ordinary_path(runtime_db):
    run = seed(runtime_db, contracts.CONTRACTS_VERSION)
    message(runtime_db, run)
    before = runtime_db.snapshot()
    with pytest.raises(Conflict):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"])._continue_fresh(
            run["run_id"], principal(client_id=run["client_id"]), "continue", "readable-must-rollback"))
    assert runtime_db.snapshot() == before


def test_fresh_continuation_cannot_hide_unknown_ancestor_behind_sdk_failure(runtime_db):
    ancestor = seed(runtime_db, None, status="completed")
    message(runtime_db, ancestor)
    source = seed(runtime_db, contracts.CONTRACTS_VERSION, session=ancestor["session_id"], client=ancestor["client_id"])
    message(runtime_db, source, unreadable=True)
    before = runtime_db.snapshot()
    with pytest.raises(IncompatibleContract):
        runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=source["client_id"])._continue_fresh(
            source["run_id"], principal(client_id=source["client_id"]), "continue", "ancestor-must-rollback"))
    assert runtime_db.snapshot() == before


def test_migration_preserves_unknown_rows_without_default_or_backfill(runtime_db):
    # A real 0005 database writes no contract stamp. Its package provenance is
    # retained verbatim, and neither upgrade nor a later unstamped insert attests it.
    with isolated_schema(runtime_db.schema.url) as schema:
        db = RuntimeDb(schema)

        async def previous(engine):
            config = alembic_config()
            def migrate(connection):
                config.attributes["connection"] = connection
                command.upgrade(config, "0005")
            async with engine.connect() as connection:
                await connection.run_sync(migrate)

        db.run(previous)
        legacy = run_values(new_id("legacy-session"), "interrupted")
        legacy.pop("contracts_version")
        db.execute(insert(tables.runs).values(legacy))
        [before] = db.rows("runs", "run_id=:r", {"r": legacy["run_id"]})
        assert "contracts_version" not in before
        db.run(lambda engine: upgrade(engine, contract=True))  # 0030 is a contract step; plain upgrade stops at 0029
        after = db.run_row(legacy["run_id"])
        private = {"workspace_id", "workspace_owner_subject_id"}
        public = {name: value for name, value in after.items() if name not in private}
        assert public == {**before, "contracts_version": None}
        assert after["workspace_id"] is None and after["workspace_owner_subject_id"] is None
        from alembic.script import ScriptDirectory
        assert db.execute("SELECT version_num FROM alembic_version") == [
            (ScriptDirectory.from_config(alembic_config()).get_current_head(),)]
        assert db.execute("SELECT is_nullable, column_default FROM information_schema.columns "
                          "WHERE table_schema=current_schema() AND table_name='runs' "
                          "AND column_name='contracts_version'") == [("YES", None)]
        unstamped = {**legacy, "run_id": new_id("unstamped"), "session_id": new_id("session")}
        db.execute(insert(tables.runs).values(unstamped))
        assert db.run_row(unstamped["run_id"])["contracts_version"] is None
        assert run_from_row(after).contracts_version is None
        snapshot = db.snapshot()
        assert db.run(lambda engine: make_runtime(engine, Ports()).claim("worker", 5)) == []
        with pytest.raises(IncompatibleContract):
            db.run(lambda engine: make_runtime(engine, Ports()).resume(legacy["run_id"], principal()))
        assert db.snapshot() == snapshot


@pytest.mark.parametrize("version", UNSAFE)
def test_real_execute_refuses_unsafe_origin_before_model_or_tool(runtime_db, version):
    rig = Rig(runtime_db, [Turn(text="never requested")])

    async def check(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client)
            run_id = await runtime.start(rig.principal(), rig.session_id, "hello", "execute-guard")
            [lease] = await runtime.claim("worker", 1)
            # Deliberately corrupt this synthetic run after claim: _load must
            # independently refuse it; a claim-time check alone is insufficient.
            async with engine.begin() as conn:
                await conn.execute(tables.runs.update().where(tables.runs.c.run_id == run_id)
                                   .values(contracts_version=version))
            async def snapshot():
                async with engine.connect() as conn:
                    return {name: [dict(row) for row in (await conn.execute(select(table))).mappings()]
                            for name, table in sorted(tables.metadata.tables.items())}
            before = await snapshot()
            with pytest.raises(IncompatibleContract):
                await runtime.execute(lease)
            assert await snapshot() == before
            # Inspection stays available even when execution is forbidden.
            inspection = await runtime.inspect(run_id, rig.principal().model_copy(update={"scopes": frozenset({"operator"})}))
            assert inspection.run.contracts_version == version
            assert inspection.run.core_release == CORE_RELEASE

    runtime_db.run(check)
    assert rig.census.requests == []
    assert rig.probe.looked == []


def test_normal_runtime_updates_preserve_original_contract_stamp(runtime_db):
    rig = Rig(runtime_db, [Turn(text="done")])
    original = contracts.CONTRACTS_VERSION.split(".")[0] + ".0.0"
    if original == contracts.CONTRACTS_VERSION:
        original = contracts.CONTRACTS_VERSION.split(".")[0] + ".0.1"

    async def set_known_compatible_origin(lease):
        # Explicit different same-major synthetic origin; production never rewrites the stamp.
        async with rig.probe.engine.begin() as conn:
            await conn.execute(tables.runs.update().where(tables.runs.c.run_id == lease.run_id)
                               .values(contracts_version=original))

    outcome = rig.execute(before_execute=set_known_compatible_origin)
    assert outcome.error is None
    row = runtime_db.run_row(outcome.lease.run_id)
    assert row["status"] == "completed"
    assert row["contracts_version"] == original != contracts.CONTRACTS_VERSION
    assert row["core_release"] == CORE_RELEASE
    assert len(rig.census.requests) == 1


def test_original_release_n_fixture_remains_unknown_after_real_upgrade(runtime_db):
    from agentogami.testing.conformance.migrations import (
        _database_rows, _drain_relay, _message_bytes, restored_release,
    )

    # Preserve the genuine immutable original capture. Its manifest's contract
    # label cannot attest a stamp that its runtime did not persist in runs.
    with restored_release(runtime_db.schema) as (driver, data):
        async def refuse(host):
            await _drain_relay(host)
            async with host.runtime._units(contracts.Scope(
                client_id=data["client_id"], tenant_id=driver.principal.tenant_id,
            )) as uow:
                run = await uow.runs.get(data["run_id"])
            assert run.contracts_version is None
            [captured] = next(entry["rows"] for entry in data["tables"] if entry["table"] == "runs")
            assert run.core_release == captured["core_release"]
            before = await _database_rows(host.host.engine, data)
            with pytest.raises(IncompatibleContract):
                await host.runtime.resume(run.run_id, driver.principal)
            assert await host.runtime.claim("must-not-claim-unknown", 1) == []
            assert await _database_rows(host.host.engine, data) == before
            assert await _message_bytes(host.host.engine) == data["message_bytes"]
            assert (await host.runtime.inspect(run.run_id, driver.operator)).run.contracts_version is None

        driver._drive(refuse)
        assert driver._transports == {}
        assert driver.effects() == 0


# RF-03 (review finding K2): the gate compares the stored format a contract major wrote, not the public major itself.
# Contract majors 6, 7, 8, 9 and 10 changed only deploy-file and host settings, a compile record (RF-02) and an environment
# check; what a run, its messages, operations, approvals and spec snapshot store is the same, so their rows are stored format 1.
SAME_FORMAT_STAMPS = ["6.0.0", "6.1.0", "7.0.0", "8.0.0", "9.0.0", "10.0.0"]
# The major after this build's own: a release this build cannot know (derived, so a major bump does not turn it into the current one).
NEXT_MAJOR = int(contracts.CONTRACTS_VERSION.split(".")[0]) + 1
NEXT_RELEASE = f"{NEXT_MAJOR}.0.0"


def _future_release(monkeypatch, *, stored_format):
    """This code as the next major would ship it: that major writes `stored_format`; the history before it is unchanged."""
    from agentogami.kernel.runtime import compatibility
    monkeypatch.setattr(contracts, "CONTRACTS_VERSION", NEXT_RELEASE)
    monkeypatch.setattr(compatibility, "STORED_FORMAT_VERSION", stored_format)
    monkeypatch.setattr(compatibility, "STORED_FORMAT_OF_CONTRACT_MAJOR",
                        {**compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR, NEXT_MAJOR: stored_format})


def test_legacy_stamps_of_majors_6_7_8_9_map_to_stored_format_1():
    from agentogami.kernel.runtime import compatibility
    table = compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR
    # The history is append-only: these entries never change, and no major before 6 has a known stored format
    # (unstamped, 2.5, 3, 4 and 5 stay refused exactly as before).
    assert {major: table[major] for major in (6, 7, 8, 9)} == {6: 1, 7: 1, 8: 1, 9: 1}
    assert not set(table) & set(range(6))
    for version in SAME_FORMAT_STAMPS:
        require_contract_origin(version)
    # The next major is refused too: this build cannot know which format a later release wrote, so an older image
    # (a rollback, or an exported appliance started on a newer volume) never reads a run a newer major CREATED. The
    # stamp names the release that created the run, not the last one that wrote to it: a run this major created and a
    # later major of the same stored format continued is still accepted here, the limit a minor rollback already has.
    for version in [None, "2.5.0", "3.0.0", "4.3.0", "5.3.0", NEXT_RELEASE, "999.0.0"]:
        with pytest.raises(IncompatibleContract):
            require_contract_origin(version)


def test_this_release_writes_the_current_stored_format():
    from agentogami.kernel.runtime import compatibility
    # A contract major bump must say which stored format it writes: add the new major here, with the same version
    # when nothing persisted became unreadable, or with STORED_FORMAT_VERSION + 1 when something did.
    major = int(contracts.CONTRACTS_VERSION.split(".")[0])
    assert compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR.get(major) == compatibility.STORED_FORMAT_VERSION
    assert max(compatibility.STORED_FORMAT_OF_CONTRACT_MAJOR.values()) == compatibility.STORED_FORMAT_VERSION


@pytest.mark.parametrize("version", [NEXT_RELEASE, "8.0"])
def test_a_contract_major_missing_from_the_table_fails_at_import(version):
    """RF-03 review finding 6: a major bump that forgets its table row would refuse every new run at claim (a stuck
    deployment). Importing the gate with such a CONTRACTS_VERSION fails instead, loudly, naming the missing row; an
    unparsable version fails the same way. A child interpreter, so this process's modules stay as they are."""
    import subprocess
    import sys
    code = ("import agentogami.contracts as c\n"
            f"c.CONTRACTS_VERSION = {version!r}\n"
            "import agentogami.kernel.runtime.compatibility\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode != 0, "the gate imported with no stored format for its own contract major"
    assert "RuntimeError" in done.stderr and "STORED_FORMAT_OF_CONTRACT_MAJOR" in done.stderr, done.stderr[-2000:]
    # The same interpreter imports it at the real version: the failure above is the missing row, not the harness.
    ok = subprocess.run([sys.executable, "-c", "import agentogami.kernel.runtime.compatibility"],
                        capture_output=True, text=True, timeout=120)
    assert ok.returncode == 0, ok.stderr[-2000:]


@pytest.mark.parametrize("version", SAME_FORMAT_STAMPS)
def test_older_major_with_the_same_stored_format_resumes(runtime_db, version):
    run = seed(runtime_db, version)
    message(runtime_db, run)
    runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"]).resume(
        run["run_id"], principal(client_id=run["client_id"])))
    row = runtime_db.run_row(run["run_id"])
    assert row["resume_requested"] is True
    assert row["contracts_version"] == version  # the stamp is history: never rewritten


def test_older_major_with_the_same_stored_format_is_claimed(runtime_db):
    client = new_id("client")
    compatible = [seed(runtime_db, version, status="admitted", client=client) for version in SAME_FORMAT_STAMPS]
    refused = [seed(runtime_db, version, status="admitted", client=client) for version in UNSAFE]
    before = {run["run_id"]: runtime_db.run_row(run["run_id"]) for run in refused}
    leases = runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=client).claim("worker", 20))
    assert sorted(lease.run_id for lease in leases) == sorted(run["run_id"] for run in compatible)
    assert {run["run_id"]: runtime_db.run_row(run["run_id"]) for run in refused} == before


@pytest.mark.parametrize("version", SAME_FORMAT_STAMPS)
def test_conversation_continues_over_history_from_an_older_major_with_the_same_format(runtime_db, version):
    history = seed(runtime_db, version, status="completed")
    message(runtime_db, history)
    who = principal(client_id=history["client_id"])
    run_id = runtime_db.start(who, history["session_id"], "next turn", new_id("request"))
    assert runtime_db.run_row(run_id)["contracts_version"] == contracts.CONTRACTS_VERSION
    assert runtime_db.run_row(history["run_id"])["contracts_version"] == version


def test_a_later_major_that_keeps_the_stored_format_continues_this_release_s_rows(runtime_db, monkeypatch):
    run = seed(runtime_db, contracts.CONTRACTS_VERSION)
    message(runtime_db, run)
    admitted = seed(runtime_db, contracts.CONTRACTS_VERSION, status="admitted", client=run["client_id"])
    _future_release(monkeypatch, stored_format=1)
    runtime = lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"])
    runtime_db.run(lambda engine: runtime(engine).resume(run["run_id"], principal(client_id=run["client_id"])))
    assert runtime_db.run_row(run["run_id"])["resume_requested"] is True
    leases = runtime_db.run(lambda engine: runtime(engine).claim("worker", 5))
    assert admitted["run_id"] in {lease.run_id for lease in leases}


@pytest.mark.parametrize("already_requested", [False, True])
def test_a_changed_stored_format_refuses_older_rows_with_the_same_refusal(runtime_db, monkeypatch, already_requested):
    run = seed(runtime_db, contracts.CONTRACTS_VERSION, requested=already_requested)
    message(runtime_db, run)
    admitted = seed(runtime_db, contracts.CONTRACTS_VERSION, status="admitted", client=run["client_id"])
    history = seed(runtime_db, contracts.CONTRACTS_VERSION, status="completed", client=run["client_id"])
    message(runtime_db, history)
    _future_release(monkeypatch, stored_format=2)
    runtime = lambda engine: make_runtime(engine, Ports(), client_id=run["client_id"])
    who = principal(client_id=run["client_id"])
    before = runtime_db.snapshot()
    with pytest.raises(IncompatibleContract) as refused:
        runtime_db.run(lambda engine: runtime(engine).resume(run["run_id"], who))
    assert (refused.value.found, refused.value.expected) == ("incompatible contracts", f"contracts {NEXT_RELEASE}")
    assert runtime_db.run(lambda engine: runtime(engine).claim("worker", 5)) == []
    with pytest.raises(IncompatibleContract):
        runtime_db.start(who, history["session_id"], "next", "must-rollback")
    assert runtime_db.snapshot() == before
    assert runtime_db.run_row(admitted["run_id"])["status"] == "admitted"
