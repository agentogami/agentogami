"""The conformance seed: the cases that hold at the composition level, on the client's own composition (work item
02.48; design section 13.2 L1365-1366, A2 and A3; compose-context.md section 6 T02.93). See the package docstring.

Each case names its guarantee. A case that needs the composition takes ``client_composition`` (the plugin's), so
a spec compose refuses fails here, at the case that says why (`validate`), and errors at the cases built on it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from alembic.script import ScriptDirectory
from sqlalchemy import text

from agentogami.capabilities.catalog import CATALOG  # patched by agentogami.testing.fakes.capability_catalog for fixture catalogs
from agentogami.hosts.check import _environment_mismatch  # `check`'s own rule, not a copy of it
from agentogami.kernel.compose import scan_client
from agentogami.kernel.state.migrate import alembic_config
from agentogami.kernel.state.tables import metadata
from agentogami.testing.conformance.composition import dispatch_route_problems
from agentogami.testing.conformance.host_services import host_validation
from agentogami.testing.db import run_async

if TYPE_CHECKING:
    from agentogami.testing.conformance.composition import ClientComposition, ClientFiles
    from agentogami.testing.db import PgSchema

KERNEL = "agentogami.kernel"  # the kernel capability's name in a composition report (compose.construction.KERNEL)


def test_conformance_spec_passes_validation(agentogami_client: ClientFiles) -> None:
    """`validate(spec, deploy)` refuses nothing: the composition rules of design section 10.3 (the same report
    `agentogami check` prints), and the deploy file says the `environment:` that its name and `--env` give. `check`
    refuses a file whose `environment:` differs (`check._environment_mismatch`): `validate` reads the file's own
    `environment`, so a mismatch would run the suite under the rules of an environment it was not asked to prove."""
    client = agentogami_client
    # Match the actual host bindings used by assembled(); an ACT spec cannot
    # certify itself, and unavailable host services must still refuse (03.25).
    # A profile that requires an execution backend or verified skill pins gets
    # them as open_kernel builds them (05.49: host_services); the rule is not relaxed.
    report = host_validation(client, catalog=CATALOG)

    refusals = list(report.refusals)
    if client.deploy.environment != client.env:
        refusals.insert(0, _environment_mismatch(client.env, client.deploy.environment))
    refused = [f"{refusal.rule} at {refusal.where}: {refusal.message}" for refusal in refusals]
    assert refused == [], f"deploy/{client.env}.yaml refuses the spec:\n" + "\n".join(refused)


def test_conformance_engine_passes_the_kernel_check(client_composition: ClientComposition) -> None:
    """A3's composition part: the assembled engine passes the run-start check (`Composer.check`, `check_engine`),
    its composition report names the kernel capability first, and assembling it sent no model request."""
    composition = client_composition

    composition.composer.check(composition.engine)  # raises GovernanceBypass with every refusal
    report = run_async(composition.composer.composition_report(composition.spec_ref))

    assert report.capabilities[0] == KERNEL, report.capabilities
    assert composition.census.requests == []


def test_conformance_tools_reach_the_model_only_through_dispatch(client_composition: ClientComposition) -> None:
    """A2's composition part (`dispatch_route_problems`): every toolset of the engine is behind the kernel's own
    dispatch guard (its ledger, not the run-level guard), or is the SDK's own, empty; every tool behind it, of every
    toolset kind (native, the legacy adapter's, a capability's), has a `ToolSpec` in dispatch's registry, and every
    tool the spec declares is there by its own."""
    composition = client_composition
    problems = dispatch_route_problems(composition.engine, composition.bindings)
    assert problems == [], "tools that do not reach the model only through dispatch:\n" + "\n".join(problems)


def test_conformance_client_code_passes_the_scan(agentogami_client: ClientFiles) -> None:
    """The client's code keeps the import rules of design section 4.5 L353 (`scan_client`): it imports only
    `agentogami.api`, and `agentogami.testing` in its tests; it never builds a PydanticAI agent or model; it never
    changes agentogami."""
    check = scan_client(agentogami_client.root)

    problems = [f"{problem.module}:{problem.line}: {problem.why}" for problem in check.problems]
    assert problems == [], "the client scan found:\n" + "\n".join(problems)


def test_conformance_schema_migrates_to_head(conformance_schema: PgSchema) -> None:
    """A fresh schema of the test database migrates to the kernel's one head, with every table the kernel queries."""
    heads = ScriptDirectory.from_config(alembic_config()).get_heads()

    async def read() -> tuple[list[str], set[str]]:
        engine = conformance_schema.engine()
        try:
            async with engine.connect() as connection:
                versions = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
                tables = (
                    await connection.execute(
                        text("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
                    )
                ).scalars().all()
                return list(versions), set(tables)
        finally:
            await engine.dispose()

    versions, tables = run_async(read())
    assert sorted(versions) == sorted(heads)
    assert set(metadata.tables) - tables == set()
