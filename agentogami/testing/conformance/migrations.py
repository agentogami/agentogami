"""B7/03.27, design 12.6: persisted old-release work resumes without history conversion.

Pattern from hermes-agent@0a374d167 tests/e2e/core/upgrade/test_upgrade_path.py:
snapshot_state/assert_healthy_at_head: the old runtime produces state; the new
runtime preserves it and appends work. Installer/network machinery is excluded.
LangGraph@49cce0c pregel/main.py:_migrate_checkpoint changes history in place;
12.6 instead requires refusal when that history is unreadable.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from importlib import resources
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text

from agentogami.contracts import AgentSpec, CONTRACTS_VERSION, IncompatibleContract, Principal
from agentogami.kernel.compose import spec_hash
from agentogami.kernel.state.migrate import alembic_config, upgrade
from agentogami.testing.db import isolated_schema, run_async
from agentogami.testing.reference.act import ActReferenceKernel
from agentogami.testing.reference import refund_tools
from agentogami.testing.reference.client import refunds
from agentogami.testing.reference.client.orders import ORDER_DESK
from agentogami.testing.reference.harness import RUN_WAIT_S


class ReleaseKernel(ActReferenceKernel):
    """The real host/dispatch/route driver on a caller-owned, already restored schema.

ReferenceKernel's default _store_for migrates a sibling eagerly. This bounded
driver deliberately opens only our schema, after restore-before-upgrade proof.
"""

    def __init__(self, schema, *, captured_spec):
        super().__init__(schema)
        self._captured_spec = captured_spec

    def _reference_client(self):
        # Upgrade runtime/schema, preserving the captured client's authority.
        # Today's deployment, identities and trusted bindings still apply.
        return replace(super()._reference_client(), spec=self._captured_spec)

    def _drive(self, step):
        async def go():
            async with self._kernel(self._schema) as kernel:
                # Same connector observation as reference/worker_host.py:main.
                # The real body reads admission through a separate connection.
                ORDER_DESK.get().engine = kernel.host.engine
                return await step(kernel)
        return run_async(go())

    def _on_store(self, step):
        async def go():
            engine = self._schema.engine()
            try:
                return await step(engine)
            finally:
                await engine.dispose()
        return run_async(go())


def _fixture(*, stamped=False, contracts3=False, contracts4=False, contracts5=False, contracts6=False, contracts7=False, contracts8=False):
    """Historical baselines keep their original explicit selectors and bytes."""
    if sum((stamped, contracts3, contracts4, contracts5, contracts6, contracts7, contracts8)) > 1:
        raise ValueError("select one baseline")
    folder = resources.files("agentogami.testing.conformance").joinpath("fixtures/migrations")
    if contracts8:
        fixture, provenance = "release_8_stamped.json", "manifest_8_stamped.json"
        commit = "8c4c537ccf4be760017eca021222b9868e3b4c03"
        tree = "8b024464e94ad8653c4e0a854af663b26b67b520"
        tag = "agentogami-refactor-stamped-release-8-d467"
    elif contracts7:
        fixture, provenance = "release_7_stamped.json", "manifest_7_stamped.json"
        commit = "21d950906f25fed736a5ad57104afabca91b9e06"
        tree = "1ab4e5234e65fa540fc30f3a0714ca398a3c2c52"
        tag = "agentogami-refactor-stamped-release-7-d464"
    elif contracts6:
        fixture, provenance = "release_6_stamped.json", "manifest_6_stamped.json"
        commit = "da5b67ed540a69f34bba8662b37e450b531c30af"
        tree = "e8262602a7d9c2f60dc6dc1973761b02ddf21bd7"
        tag = "agentogami-refactor-stamped-release-6-d432"
    elif contracts5:
        fixture, provenance = "release_5_stamped.json", "manifest_5_stamped.json"
        commit = "910d577bfca169522163c338af090183b7681ce3"
        tree = "5837b6486896329e45f567a2f99320587b40c56d"
        tag = "agentogami-refactor-stamped-release-5-05.18"
    elif contracts4:
        fixture, provenance = "release_4_stamped.json", "manifest_4_stamped.json"
        commit = "5cf68659dbbb0bf2d9c3d68dcd5d9093870ab3b8"
        tree = "555acaaada5e9f21c4de793a74445a1f495be05f"
        tag = "agentogami-refactor-stamped-release-4-04.54"
    elif contracts3:
        fixture, provenance = "release_3_stamped.json", "manifest_3_stamped.json"
        commit = "269e5de5259954d68857575d6e92c5111024b832"
        tree = "cf732dd36ccea6357ca654a959fc8028abf7bf83"
        tag = "agentogami-refactor-stamped-release-3-04.40"
    else:
        fixture = "release_n_stamped.json" if stamped else "release_n.json"
        provenance = "manifest_stamped.json" if stamped else "manifest.json"
        commit = "391f418f96b86ec89da951ab0b436923fc000dd6" if stamped else "8a40979a938fecacebc8c0ab1f43ded852c0f1ae"
        tree = "5ddf6b2b87c567a62e32f68e18d5aa4be2d70c32" if stamped else "b44c5ebc7e38ba57e3b2f3b6194fa3adea151970"
        tag = "agentogami-refactor-stamped-release-n-03.27" if stamped else "agentogami-refactor-release-n-03.27"
    raw = folder.joinpath(fixture).read_bytes()
    manifest = json.loads(folder.joinpath(provenance).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == manifest["fixture_sha256"]
    assert (manifest["commit"], manifest["tree"], manifest["tag"]) == (commit, tree, tag)
    data = json.loads(raw)
    assert data["revision"] == manifest["alembic_revision"]
    if stamped or contracts3 or contracts4 or contracts5 or contracts6 or contracts7 or contracts8:
        [run] = next(entry["rows"] for entry in data["tables"] if entry["table"] == "runs")
        assert run["contracts_version"] == manifest["persisted_contracts_version"] == manifest["contracts"]
        assert run["contracts_version"] != run["core_release"] == manifest["core_release"]
        assert run["contracts_version"] == ("8.0.0" if contracts8 else "7.0.0" if contracts7 else "6.0.0" if contracts6 else "5.0.0" if contracts5 else "4.0.0" if contracts4
                                            else "3.0.0" if contracts3 else "2.5.0")
    return data


def _captured_spec(data):
    """Select the unique unchanged snapshot belonging to the captured run/client."""
    runs = [row for entry in data["tables"] if entry["table"] == "runs"
            for row in entry["rows"]
            if row["run_id"] == data["run_id"] and row["client_id"] == data["client_id"]]
    if len(runs) != 1:
        raise ValueError("captured spec authority has no unique run/client")
    [run] = runs
    snapshots = [row for entry in data["tables"] if entry["table"] == "spec_snapshots"
                 for row in entry["rows"]
                 if row["client_id"] == run["client_id"] and row["spec_hash"] == run["spec_hash"]]
    if len(snapshots) != 1:
        raise ValueError("captured spec authority has no unique snapshot")
    spec = AgentSpec.model_validate(snapshots[0]["spec"])
    if spec_hash(spec) != run["spec_hash"]:
        raise ValueError("captured spec authority does not match its hash")
    return spec


async def _revision(engine, target, config=None):
    config = config or alembic_config()
    def apply(connection):
        config.attributes["connection"] = connection
        command.upgrade(config, target)
    async with engine.connect() as connection:
        await connection.run_sync(apply)


async def _message_bytes(engine):
    async with engine.connect() as connection:
        rows = (await connection.execute(text("SELECT idx, payload::text, sdk_version FROM messages ORDER BY idx"))).all()
    return [{"idx": idx, "payload_utf8_hex": payload.encode().hex(), "sdk_version": sdk} for idx, payload, sdk in rows]


async def _database_rows(engine, data):
    """All fixture tables, including run_requests, segments, budgets, approvals and outbox."""
    async with engine.connect() as connection:
        return {entry["table"]: sorted((await connection.execute(text(
            f'SELECT row_to_json(r)::text FROM "{entry["table"]}" r'))).scalars()) for entry in data["tables"]}


async def _drain_relay(host):
    """Observe the actual relay's committed delivery frontier before a no-write proof.

    open_kernel owns a background relay. Its exported_at updates are independent
    of resume, so include them in the baseline only after all existing events
    are marked; never omit delivery metadata from the database comparison.
    """
    async def drain():
        while True:
            await host.relay.run_once()
            async with host.host.engine.connect() as connection:
                left = (await connection.execute(text(
                    "SELECT count(*) FROM outbox_events WHERE exported_at IS NULL"))).scalar_one()
            if left == 0:
                return
            await asyncio.sleep(0)  # yield to an already active relay's export/mark
    await asyncio.wait_for(drain(), RUN_WAIT_S)


@contextmanager
def _captured_refund_fixture():
    """Certify the captured module's unchanged binding with its reviewed fixture.

    Stored module paths and spec hashes remain immutable. Only this external
    test setup supplies metadata; callback/declaration replacement is refused.
    """
    # The modules as the kernel will import them now, not the copies this module imported: a pytester in-process run
    # (tests/test_red_board.py) drops the modules first imported inside it, so a later import is a fresh copy and a patch
    # of the old one would never reach the restored kernel.
    import importlib
    live_refunds = importlib.import_module(refunds.__name__)
    original, reviewed = live_refunds.refund_order, importlib.import_module(refund_tools.__name__).refund_order
    fixtures = reviewed.fixtures
    if (original.spec is not reviewed.spec or original.fn is not reviewed.fn
            or original.fixtures or len(fixtures) != 1):
        raise ValueError("captured refund binding differs from its reviewed fixture")
    fixture = fixtures[0]
    if (getattr(fixture, "spec", None) is not original.spec
            or getattr(fixture, "callback", None) is not original.fn):
        raise ValueError("captured refund binding differs from its reviewed fixture")
    with patch.object(live_refunds, "refund_order", original.model_copy(update={"fixtures": fixtures})):
        yield


@contextmanager
def _predating_the_reviewer_rule():
    """A restored release is opened as it was captured. Its refund rule lets the requester approve, which (2)
    (`write-without-reviewer`) now refuses for a customer audience; the rule is off while a captured release is open."""
    from agentogami.kernel.compose import validation
    kept = validation._RULES
    validation._RULES = tuple(rule for rule in kept if rule[0] != "write-without-reviewer")
    try:
        yield
    finally:
        validation._RULES = kept


@contextmanager
def restored_release(schema, variant="compatible", *, stamped=False, contracts3=False, contracts4=False,
                     contracts5=False, contracts6=False, contracts7=False, contracts8=False):
    """Restore revision N in a fresh schema before HEAD and a real temporary expand revision."""
    data = _fixture(stamped=stamped, contracts3=contracts3, contracts4=contracts4, contracts5=contracts5,
                    contracts6=contracts6, contracts7=contracts7, contracts8=contracts8)
    # Negative cases restore separate, explicitly incompatible copies. Messages
    # are insert-only: never disable their trigger or UPDATE persisted history.
    for entry in data["tables"]:
        if entry["table"] == "runs" and variant == "major":
            for row in entry["rows"]:
                row["contracts_version" if stamped or contracts3 or contracts4 or contracts5 or contracts6 or contracts7 or contracts8
                    else "core_release"] = "999.0.0"
        if entry["table"] == "messages" and variant in {"other-sdk", "unreadable"}:
            for row in entry["rows"]:
                row["sdk_version"] = "0.0.1"
                if variant == "unreadable":
                    row["payload"] = {}
    if variant in {"other-sdk", "unreadable"}:
        for row in data["message_bytes"]:
            row["sdk_version"] = "0.0.1"
            if variant == "unreadable":
                row["payload_utf8_hex"] = b"{}".hex()
    # The 3.0, 4.0, 5.0, 6.0, 7.0 and 8.0 runtimes captured the fixture-bearing refund_tools module.
    # Only historical specs need the separately reviewed legacy attachment.
    with (nullcontext() if contracts3 or contracts4 or contracts5 or contracts6 or contracts7 or contracts8 else _captured_refund_fixture()), \
            _predating_the_reviewer_rule(), isolated_schema(schema.url) as restored:
        driver = ReleaseKernel(restored, captured_spec=_captured_spec(data))
        driver.client_id = data["client_id"]
        driver.principal = Principal.model_validate(data["principal"])
        driver.operator = driver.operator.model_copy(update={"client_id": data["client_id"]})
        driver.clock.now = datetime.fromisoformat(data["clock"])
        driver._scripts[data["run_id"]] = tuple((name, args) for name, args in data["script"])

        async def restore(engine):
            async with engine.connect() as connection:
                assert not (await connection.execute(text(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"))).all()
            await _revision(engine, data["revision"])
            async with engine.begin() as connection:
                # 0002's FK (not declared on the query-only Core metadata):
                # approvals.op_id must already exist in operations.
                for entry in sorted(data["tables"], key=lambda row: row["table"] == "approvals"):
                    if entry["rows"]:
                        name = entry["table"]
                        await connection.execute(text(
                            f'INSERT INTO "{name}" SELECT * FROM json_populate_recordset(NULL::"{name}", CAST(:rows AS json))'),
                            {"rows": json.dumps(entry["rows"])})
            assert await _message_bytes(engine) == data["message_bytes"]
            # The routine expand path stops at the 0030 contract boundary (its guard would refuse this
            # restored older-release work). The raw Alembic head below, the administrator interface,
            # applies 0030's key conversion and the synthetic expand to the restored rows.
            await upgrade(engine)
        driver._on_store(restore)

        # An actual Alembic revision descending from the installed HEAD. No
        # production test revision, metadata.create_all, stamping or downgrade.
        with tempfile.TemporaryDirectory(prefix="agentogami-b7-expand-") as folder:
            target = Path(folder) / "migrations"
            source = Path(__file__).parents[2] / "kernel" / "state" / "migrations"
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            config = alembic_config()
            config.set_main_option("script_location", str(target))
            head = ScriptDirectory.from_config(config).get_current_head()
            (target / "versions" / "b7_expand.py").write_bytes((
                "from alembic import op\nimport sqlalchemy as sa\n"
                f"revision = 'b7_expand'\ndown_revision = {head!r}\n"
                "branch_labels = None\ndepends_on = None\n"
                "def upgrade():\n    op.add_column('runs', sa.Column('b7_expand_marker', sa.Text(), nullable=True))\n"
            ).encode())
            driver._on_store(lambda engine: _revision(engine, "head", config))
            async def expanded(engine):
                async with engine.connect() as connection:
                    assert (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one() == "b7_expand"
                    assert (await connection.execute(text(
                        "SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() "
                        "AND table_name='runs' AND column_name='b7_expand_marker'"))).scalar_one() == 1
            driver._on_store(expanded)
        try:
            yield driver, data
        finally:
            driver.close()


def check_release_n_work_resumes_on_n_plus_1(schema, *, baseline="contracts8",
                                             variants=("compatible", "other-sdk", "major", "unreadable")):
    """B7 positive proof plus refusal and non-exact-SDK-version precautions.

    `baseline` names a genuine capture whose contract major wrote this release's stored format (RF-03: 6.0, 7.0 and
    8.0 all wrote stored format 1, `kernel/runtime/compatibility.py`); the red board runs the newest, 8.0."""
    for variant in variants:
        with restored_release(schema, variant, **{baseline: True}) as (driver, data):
            run_id = data["run_id"]
            original = driver._on_store(_message_bytes)
            assert original == data["message_bytes"]
            rows = {entry["table"]: entry["rows"] for entry in data["tables"]}
            [approval] = rows["approvals"]
            [operation] = rows["operations"]
            [run] = rows["runs"]
            [captured] = next(entry["rows"] for entry in _fixture(**{baseline: True})["tables"] if entry["table"] == "runs")
            assert run["core_release"] == captured["core_release"]
            assert run["contracts_version"] == ("999.0.0" if variant == "major" else captured["contracts_version"])
            assert run["status"] == "waiting_approval" and not run["resume_requested"]
            assert approval["status"] == "pending" and operation["status"] == "awaiting_approval"
            assert driver.effects() == 0 and driver._transports == {}

            if variant in {"major", "unreadable"}:
                # No approval callback/route is invoked: refuse at resume's
                # compatibility boundary before it requests work or takes a lease.
                async def refuse(host):
                    await _drain_relay(host)
                    before = await _database_rows(host.host.engine, data)
                    try:
                        await host.runtime.resume(run_id, driver.principal)
                    except IncompatibleContract as error:
                        expected = (("incompatible contracts", f"contracts {CONTRACTS_VERSION}")
                                    if variant == "major" else
                                    ("pydantic-ai-slim 0.0.1 messages", f"pydantic-ai-slim {version('pydantic-ai-slim')} messages"))
                        assert (error.found, error.expected) == expected
                    else:
                        raise AssertionError(f"{variant} history resumed")
                    assert await host.runtime.claim("incompatible-release", 1) == []
                    after = await _database_rows(host.host.engine, data)
                    assert after == before, {name: (before[name], after[name]) for name in before if before[name] != after[name]}
                    assert await _message_bytes(host.host.engine) == original
                driver._drive(refuse)
                assert driver._transports == {} and driver.effects() == 0
                continue

            before_messages = driver._on_store(_message_bytes)
            # Authenticated real host approval route schedules the stored run.
            driver.decide(approval["approval_id"], "approved", reviewer="reviewer-1")
            async def execute(host):
                [lease] = await host.runtime.claim("release-n-plus-1", 1)
                assert lease.run_id == run_id and lease.generation == run["generation"] + 1
                await host.runtime.execute(lease)
                result = await host.runtime.result(run_id, driver.principal)
                assert result.status.value == "completed", result
                assert await host.runtime.claim("duplicate", 1) == []
            driver._drive(execute)
            assert driver.effects() == 1
            assert sum(len(transport.requests) for transport in driver._transports.values()) == 1
            [finished] = driver.operations(run_id)
            assert finished.status == "succeeded" and finished.approval_status == "consumed"
            assert finished.attempts == 1 and finished.dispatch_token_checked and finished.admission_observed_before_effect
            messages = driver._on_store(_message_bytes)
            assert messages[:len(before_messages)] == before_messages
            assert len(messages) > len(before_messages)
            assert [row["idx"] for row in messages] == list(range(len(messages)))
            async def identities(engine):
                async with engine.connect() as connection:
                    assert (await connection.execute(text("SELECT run_id FROM runs"))).scalar_one() == run_id
                    assert (await connection.execute(text("SELECT op_id FROM operations"))).scalar_one() == operation["op_id"]
                    assert (await connection.execute(text("SELECT approval_id FROM approvals"))).scalar_one() == approval["approval_id"]
                    assert (await connection.execute(text("SELECT spec_hash FROM runs"))).scalar_one() == run["spec_hash"]
                    assert (await connection.execute(text("SELECT contracts_version FROM runs"))).scalar_one() == run["contracts_version"]
                    assert (await connection.execute(text("SELECT core_release FROM runs"))).scalar_one() == run["core_release"]
            driver._on_store(identities)
