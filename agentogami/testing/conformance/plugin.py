"""The conformance suite's pytest plugin (work item 02.48; see the package docstring).

Load it with ``-p agentogami.testing.conformance.plugin`` (`agentogami test` does): it loads agentogami's own plugin
(`agentogami.testing.pytest_plugin`: the ``postgres`` marker, ``pg_schema`` and ``AGENTOGAMI_REQUIRE_POSTGRES``), and
adds two options and three session fixtures:

- ``--agentogami-client=PATH``, the client's root (default: the folder pytest was started from), and
  ``--agentogami-env=ENV``, its deploy file ``deploy/<env>.yaml`` (default: dev);
- ``agentogami_client``: the client's files, loaded (`composition.load_client`); a missing or refused file fails
  every case that takes it, with compose's refusals as the message;
- ``conformance_schema``: this session's test schema (``pg_schema``), migrated to head;
- ``client_composition``: the client's agent, registered and assembled on that schema (`composition.assembled`);
  a refused spec fails every case that takes it, with the refusals as the message.

The suite is all or nothing: a green run proves it only if every case of it ran, and the client's pytest
configuration, ``PYTEST_ADDOPTS`` and pytest's options are the client's to set, so they can leave cases out. Three
hooks refuse that (the cases are found by their module, which lies in this package, so a case or a module added
later is covered with no list to update):

- ``pytest_deselected``: a case that pytest deselects (``-k``, ``-m``, ``--deselect``, ``--lf`` and ``--sw`` on a
  collected module, ``addopts``) raises ``pytest.UsageError`` naming the cases: pytest exits 4, which `agentogami test`
  reports as exit 2;
- ``pytest_collection_finish``: a test module of this package with no case collected at all (``--lf`` skips the
  files with no failure, silently, and so do ``--ignore`` and ``python_files``) raises ``pytest.UsageError`` the same
  way;
- ``pytest_runtest_makereport``: a case that is skipped (a ``skip`` mark that a client's conftest adds, say) or
  xfailed is reported as failed, since it did not prove anything. That run is exit 1.

The concrete assistant parameters and composition cases are required individually;
collection alone is not executable evidence.

One outcome is not a skip and not a pass: NOT APPLICABLE. The scenarios that drive the client's own READ tool
(`test_runs.NEEDS_CLIENT_READ`) cannot run for an agent with no client code at all (an FAQ bot, a knowledge assistant: its
`tools.modules` is empty, so it has no READ body of its own to drive). Such a case says so (`NOT_APPLICABLE` in its skip reason),
the plugin checks that the composition really has no client module before it believes it, and the case is REPORTED in the run's
summary as not applicable, never counted as passed. An agent WITH client code still needs its reviewed offline READ fixture, and a
skip for any other reason, or in any other case, still fails.

Pattern from hermes-agent@0a374d167 scripts/ci/required_results.py:evaluate_gate (L32-58: the strict gate fails when
no result is given, and for any result that is not a success, a skip included, unless the job is on a short list of
deferred ones), with changes: Hermes judges whole CI jobs after the fact; this judges the suite's cases as pytest
collects and reports them, and no case is on a list of tolerated skips.
"""

from __future__ import annotations

import pkgutil
from collections.abc import Generator, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from agentogami.testing.conformance.composition import ClientComposition, ClientFiles
    from agentogami.testing.db import PgSchema

pytest_plugins = ("agentogami.testing.pytest_plugin",)

CLIENT_OPTION = "--agentogami-client"
ENV_OPTION = "--agentogami-env"
SUITE = __name__.rpartition(".")[0]  # "agentogami.testing.conformance": every case whose module is in it is required
NOT_APPLICABLE = "NOT APPLICABLE: "


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("agentogami", "agentogami conformance")
    group.addoption(
        CLIENT_OPTION, dest="agentogami_client", metavar="PATH", default=None,
        help="the client's root, with agent.yaml and deploy/ (default: the folder pytest was started from)",
    )
    group.addoption(
        ENV_OPTION, dest="agentogami_env", metavar="ENV", default="dev",
        help="the deploy file to compose with: deploy/<env>.yaml (default: dev)",
    )
    group.addoption("--agentogami-check-cards", action="store_true", default=False,
                    help="compare generated cards without writing any file")


def _in_suite(item: pytest.Item) -> bool:
    """Whether `item` is a case of the conformance suite: its module is this package or one inside it."""
    module = _module(item)
    return module == SUITE or module.startswith(f"{SUITE}.")


def _module(item: pytest.Item) -> str:
    """The name of the module `item` is defined in ("" for an item that has none)."""
    return getattr(getattr(item, "module", None), "__name__", "")


def _refusal(what: str) -> pytest.UsageError:
    return pytest.UsageError(
        f"{what}; agentogami test runs the whole conformance suite, so no pytest option (-k, -m, --deselect, --lf, "
        "--ignore) and no configuration line (addopts, PYTEST_ADDOPTS, python_files) may leave a case out"
    )


# Pattern from hermes-agent@0a374d167 scripts/ci/required_results.py:evaluate_gate (L32-58): every required result
# must be present. Pytest calls this hook once per deselection (`-k`, `-m`, `--deselect`, `--lf` and `--sw` on the
# items of a collected module), after the collection is final and before any case has run.
def pytest_deselected(items: Sequence[pytest.Item]) -> None:
    left_out = sorted(item.name for item in items if _in_suite(item))
    if left_out:
        raise _refusal(f"{len(left_out)} conformance case(s) were deselected: {', '.join(left_out)}")


# Pattern from hermes-agent@0a374d167 scripts/ci/required_results.py:evaluate_gate (L32-58: no result at all for a
# required job is a failure, `<no-needs>` L44-45). A module that was never collected has no deselected item to
# report, so each test module of the suite must have at least one case in the collection.
def pytest_collection_finish(session: pytest.Session) -> None:
    collected = {_module(item) for item in session.items if _in_suite(item)}
    modules = (info.name for info in pkgutil.iter_modules([str(Path(__file__).parent)]))
    missing = sorted({f"{SUITE}.{name}" for name in modules if name.startswith("test_")} - collected)
    if missing:
        raise _refusal(f"agentogami's conformance suite was not collected: {', '.join(missing)}")
    from agentogami.testing.conformance.test_runs import SCENARIOS
    expected_runs = {f"test_client_assistant_acceptance[{scenario}]" for scenario in SCENARIOS}
    actual_runs = {item.name for item in session.items if _module(item) == f"{SUITE}.test_runs"}
    if actual_runs != expected_runs:
        raise _refusal("required assistant evidence was not collected: "
                       + ", ".join(sorted(expected_runs - actual_runs)))
    expected_composition = {
        "test_conformance_spec_passes_validation", "test_conformance_engine_passes_the_kernel_check",
        "test_conformance_tools_reach_the_model_only_through_dispatch", "test_conformance_client_code_passes_the_scan",
        "test_conformance_schema_migrates_to_head",
    }
    actual_composition = {item.name for item in session.items if _module(item) == f"{SUITE}.test_composition"}
    if actual_composition != expected_composition:
        raise _refusal("required conformance evidence was not collected: "
                       + ", ".join(sorted(expected_composition - actual_composition)))
    if session.config.option.collectonly:
        raise _refusal("collection alone does not execute the required conformance evidence")
    expected = set(_capability_ids(session.config))
    actual = {item.callspec.params["capability_id"] for item in session.items
              if _module(item) == f"{SUITE}.test_capabilities" and hasattr(item, "callspec")}
    if not any(item.name == "test_write_tools_have_tool_bound_lost_response_proofs"
               and _module(item) == f"{SUITE}.test_capabilities" for item in session.items):
        raise _refusal("required write fixture evidence was not collected")
    if actual != expected:
        missing_ids = ", ".join(sorted(str(value) for value in expected - actual)) or "none"
        unexpected = ", ".join(sorted(str(value) for value in actual - expected)) or "none"
        raise _refusal("required capability evidence was not collected for every enabled capability: "
                       f"missing {missing_ids}; unexpected {unexpected}")


def _capability_ids(config: pytest.Config) -> tuple[str | None, ...]:
    from agentogami.testing.conformance.composition import load_client
    from agentogami.contracts import SpecRejected
    given = config.getoption("agentogami_client")
    root = Path(given) if given else config.invocation_params.dir
    try:
        client = load_client(root.resolve(), config.getoption("agentogami_env"))
    except (FileNotFoundError, SpecRejected):
        return (None,)  # the existing client fixture reports the precise refusal
    return tuple(sorted(client.spec.capabilities)) or (None,)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if metafunc.module.__name__ == f"{SUITE}.test_capabilities" and "capability_id" in metafunc.fixturenames:
        ids = _capability_ids(metafunc.config)
        metafunc.parametrize("capability_id", ids, ids=[value or "empty" for value in ids])


# Pattern from hermes-agent@0a374d167 scripts/ci/required_results.py:evaluate_gate (L32-58): a result that is not
# a success fails the gate. The same wrapper as agentogami.testing.pytest_plugin's, which fails a skipped Postgres
# case; this one covers every case of the suite, Postgres or not, and an xfail (reported as a skip with
# `wasxfail`) too, since each would turn a failing case into a finding no one reads.
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.skipped and _in_suite(item):
        why = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        why = why.removeprefix("Skipped: ")
        how = "xfailed" if hasattr(report, "wasxfail") else "skipped"
        if how == "skipped" and _not_applicable(item, why):
            noted = getattr(item.config, "_agentogami_conformance_not_applicable", None)
            if noted is None:
                noted = item.config._agentogami_conformance_not_applicable = {}
            noted[item.nodeid] = why.removeprefix(NOT_APPLICABLE)
            report.agentogami_not_applicable = True  # `pytest_plugin`'s Postgres rule lets exactly this skip through
            return report
        report.outcome = "failed"
        report.longrepr = f"a case of agentogami's conformance suite may not be {how}, and this one was: {why}"
    if report.when == "call" and report.passed and _in_suite(item):
        passed = getattr(item.config, "_agentogami_conformance_passed", None)
        if passed is None:
            passed = item.config._agentogami_conformance_passed = set()
        passed.add(item.nodeid)
    return report


def _not_applicable(item: pytest.Item, why: str) -> bool:
    """Only a scenario that drives the client's own READ tool, only when the composition has no client module."""
    if not why.startswith(NOT_APPLICABLE) or _module(item) != f"{SUITE}.test_runs":
        return False
    from agentogami.testing.conformance.test_runs import NEEDS_CLIENT_READ
    scenario = getattr(getattr(item, "callspec", None), "params", {}).get("scenario")
    composition = getattr(item.config, "_agentogami_card_composition", None)
    return scenario in NEEDS_CLIENT_READ and composition is not None and not composition.client.spec.tools.modules


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    """The cases that were not applicable are said so, by name and reason: reported, never silently passed."""
    dropped = getattr(config, "_agentogami_cross_wire_links", None)
    if dropped:
        # Review of 2026-11-19, finding 4: a green run says what it did not cover.
        links = "; ".join(f"{role}: {', '.join(refs)}" for role, refs in sorted(dropped.items()))
        terminalreporter.write_line(f"agentogami test: ran the client's chat roles without their cross-wire fallback links ({links}); "
                                    f"the scenarios script the anthropic wire only, so this run does not cover that chain")
    noted = getattr(config, "_agentogami_conformance_not_applicable", None)
    if noted:
        terminalreporter.write_sep("-", f"agentogami test: {len(noted)} case(s) NOT APPLICABLE to this agent (not counted as passed)")
        for node, reason in sorted(noted.items()):
            terminalreporter.write_line(f"  not applicable  {node}: {reason}")


@pytest.hookimpl(specname="pytest_sessionfinish", tryfirst=True)
def pytest_sessionfinish_required_evidence(session: pytest.Session, exitstatus: int) -> None:
    """Require passed call reports before any success publisher (04.05's cards).

    As in Hermes's required_results gate, setup/collection is not success.
    A usage refusal stops later finish hooks, so no evidence is published.
    """
    if exitstatus != 0:
        return
    expected = {item.nodeid for item in session.items if _in_suite(item)}
    inapplicable = set(getattr(session.config, "_agentogami_conformance_not_applicable", {}))
    missing = sorted(expected - inapplicable - getattr(session.config, "_agentogami_conformance_passed", set()))
    if missing:
        raise _refusal("required conformance evidence did not pass: " + ", ".join(missing))


@pytest.fixture(scope="session")
def agentogami_client(request: pytest.FixtureRequest) -> ClientFiles:
    """The client's `agent.yaml` and `deploy/<env>.yaml`, loaded with compose's loaders."""
    from agentogami.contracts import SpecRejected
    from agentogami.testing.conformance.composition import load_client

    given = request.config.getoption("agentogami_client")
    root = Path(given) if given else request.config.invocation_params.dir
    try:
        return load_client(root.resolve(), request.config.getoption("agentogami_env"))
    except FileNotFoundError as missing:
        message = str(missing)
    except SpecRejected as rejected:
        message = _refused("the client's files were refused", rejected)
    pytest.fail(message, pytrace=False)  # outside the handler, so the report is the message alone


@pytest.fixture(scope="session")
def conformance_schema(pg_schema: PgSchema) -> PgSchema:
    """This session's test schema, migrated to head."""
    from agentogami.testing.conformance.composition import migrate

    migrate(pg_schema)
    return pg_schema


@pytest.fixture(scope="session")
def client_composition(agentogami_client: ClientFiles, conformance_schema: PgSchema,
                       request: pytest.FixtureRequest) -> Iterator[ClientComposition]:
    """The client's agent, registered and assembled by `Composer` on the migrated schema."""
    from agentogami.contracts import SpecRejected
    from agentogami.testing.conformance.composition import assembled

    message = None
    try:
        # The public conformance suite explicitly certifies shipped native tools
        # with offline host dependencies; generic assembly preserves supplied hosts.
        with assembled(agentogami_client, conformance_schema, _native_catalog=True) as composition:
            request.config._agentogami_card_composition = composition
            yield composition
    except SpecRejected as rejected:
        message = _refused("compose refused the client's spec", rejected)
    if message is not None:
        pytest.fail(message, pytrace=False)  # outside the handler, so the report is the message alone


@pytest.fixture(scope="session")
def client_read_call(client_composition: ClientComposition, request: pytest.FixtureRequest) -> tuple[str, dict] | None:
    """Explicit reviewed offline inputs, checked against Composer's actual authority.

    Never derive service arguments from JSON Schema or replace an unknown client.
    """
    from agentogami.contracts import EffectClass
    composition = client_composition
    from agentogami.testing.reference.harness import cross_wire_links
    dropped = cross_wire_links(composition.client)  # said in the terminal summary, whatever this fixture returns
    request.config._agentogami_cross_wire_links = dropped
    modules = composition.client.spec.tools.modules
    if not modules:
        # No client code, so no READ body of the client's own to drive (an FAQ bot, a knowledge assistant). The
        # scenarios that need one are reported NOT APPLICABLE (`test_runs.NEEDS_CLIENT_READ`); nothing else changes.
        return None
    declarations = {tool.name: tool for tool in composition.bindings}
    if tuple(modules) == ("agentogami.testing.reference.client.orders",):
        name, args, scopes = "lookup_order", {"order_id": "o-1"}, frozenset({"orders.read"})
    elif tuple(modules) == ("brain.kernel",):
        # record_needs is a governed WRITE_IDEMPOTENT note tool since 05.17 (document_tools.py); the brain's reviewed
        # offline READ is its argument-free research tool, which needs no workspace or host binding.
        name, args, scopes = "research_what_is_built", {}, frozenset({"tools.read"})
    elif "text.word_count" in declarations and _reviewed_word_count(composition.client):
        name, args, scopes = "text.word_count", {"text": "four simple test words"}, frozenset({"text.read"})
    else:
        pytest.fail("selected client has no reviewed offline executable READ fixture", pytrace=False)
    declaration = declarations.get(name)
    assert declaration is not None and declaration.effect == EffectClass.READ
    assert declaration.scopes == scopes, "the reviewed READ fixture's scopes changed"
    declaration.input_model.model_validate(args)
    # The chat roles' wires: an embedding role never reaches the fake chat wire, and neither does a fallback link on another
    # wire: the scenarios run without those (`reference.harness._scripted_wire_chains`; the brain's GPT links), and the
    # terminal summary says so. Every model they do reach, a same-wire link included, must be on the scripted wire.
    chat = {ref.partition(":")[0] for role, cfg in composition.client.spec.models.items() if role != "embedding"
            for ref in (cfg.model, *cfg.fallback) if ref not in dropped.get(role, ())}
    wires = {composition.client.deploy.providers[provider].wire for provider in chat}
    assert wires == {"anthropic"}, "assistant conformance currently supports only the reviewed Anthropic fake wire"
    return name, args


def _reviewed_word_count(client: ClientFiles) -> bool:
    """Only the shipped minimal example or unchanged generated tool has reviewed inputs.

    Matching a tool's name/schema alone cannot authorize an unknown service body.
    """
    import importlib
    import inspect
    from agentogami.contracts import ToolBinding
    package = Path(__file__).resolve().parents[2]
    if client.root.resolve() == package.parent / "examples" / "assist_minimal":
        return tuple(client.spec.tools.modules) == ("tools",)
    template = package / "templates" / "client" / "src" / "__PACKAGE__" / "tools" / "words.py.tmpl"
    for module in client.spec.tools.modules:
        binding = getattr(importlib.import_module(module), "word_count", None)
        if isinstance(binding, ToolBinding):
            source = inspect.getsourcefile(binding.fn)
            if source and Path(source).is_relative_to(client.root):
                if Path(source).read_text(encoding="utf-8") == template.read_text(encoding="utf-8"):
                    return True
    return False


@pytest.fixture
def assistant_kernel(request: pytest.FixtureRequest, agentogami_client: ClientFiles,
                     conformance_schema: PgSchema, client_composition: ClientComposition,
                     client_read_call: tuple[str, dict]):
    """Fresh run identity, census, clock and host state for every assistant scenario."""
    from agentogami.testing.reference.harness import ReferenceKernel
    scenario = request.node.callspec.params["scenario"]
    kernel = ReferenceKernel(conformance_schema, client=agentogami_client, catalog=client_composition.composer._catalog,
                             observed_read=None if client_read_call is None else client_read_call[0],
                             extra_tools=("no_toolspec", "unknown_effect") if scenario == "A2-tool-census" else (),
                             client_capability_first=scenario == "A3-construction")
    if client_read_call is not None:
        declared = next(tool for tool in client_composition.bindings if tool.name == client_read_call[0])
        kernel.principal = kernel.principal.model_copy(update={"scopes": declared.scopes})
    return kernel


def _refused(what: str, rejected: Exception) -> str:
    """`what`, then each refusal of compose's report on its own line: rule, where and message, as `check` prints
    them. The report names fields and lines, never a secret value."""
    report = getattr(rejected, "report", None)
    refusals = report.get("refusals") if isinstance(report, dict) else None
    lines = [_refusal_line(refusal) for refusal in refusals or ()]
    return "\n".join([f"{what}:", *(f"  {line}" for line in lines or ["(no refusal given)"])])


def _refusal_line(refusal: object) -> str:
    if isinstance(refusal, dict):
        return " ".join(str(refusal.get(key)) for key in ("rule", "where", "message") if refusal.get(key))
    return " ".join(str(refusal).split())


@pytest.fixture(scope="session")
def card_evidence(request):
    evidence = []
    request.config._agentogami_card_evidence = evidence
    return evidence


@pytest.fixture(scope="session")
def write_fixture_evidence(request):
    evidence = []
    request.config._agentogami_write_fixture_evidence = evidence
    return evidence


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Publish only after every required case and client eval passed.

    Hermes gen_gateway_contracts.py:main renders in memory, then compares/writes.
    Its completeness pattern is registry.py:assert_complete: no missing/orphans.
    Here exact full-document comparison closes both directions with one file.
    """
    if exitstatus != 0:
        return
    from agentogami.testing.conformance.cards import CARD_FILE, cards_current, check_write_fixtures, render_cards
    composition = getattr(session.config, "_agentogami_card_composition", None)
    evidence = getattr(session.config, "_agentogami_card_evidence", None)
    try:
        assert composition is not None and evidence is not None, "card composition/run evidence unavailable"
        write_evidence = getattr(session.config, "_agentogami_write_fixture_evidence", ())
        check_write_fixtures(composition, evidence=write_evidence)
        rendered = render_cards(composition, evidence, write_evidence=write_evidence)
        path = composition.client.root / CARD_FILE
        if session.config.getoption("agentogami_check_cards"):
            assert cards_current(path, rendered), f"{CARD_FILE}: missing, stale or orphan cards"
        else:
            assert not path.is_symlink(), "card output must not be a symlink"
            path.write_text(rendered, encoding="utf-8", newline="\n")
    except Exception as error:
        # Only our fixed assertions are safe to print; filesystem/schema errors may quote private data.
        message = str(error) if type(error) is AssertionError else f"card generation unavailable ({type(error).__name__})"
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"agentogami test: {message}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
