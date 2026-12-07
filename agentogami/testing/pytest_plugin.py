"""agentogami's pytest plugin: the ``postgres`` and ``slow`` markers and the ``pg_schema`` fixture
(spec 00 §4; work items 00.7 and 00.9).

The fast run is ``python -m pytest tests -q -m "not slow and not postgres"`` (spec 00 §4
"Markers"). ``AGENTOGAMI_REQUIRE_POSTGRES=1`` (CI's Postgres job) turns every skip of a Postgres
test into a failure, a missing test database first among them; only a ``skip`` mark whose reason
starts with ``deferred:`` (B6) still skips. So the red board (``tests/conformance/``,
`agentogami.testing.red_board`) cannot pass there by skipping.

It ships in the package, so a client's CI can reuse it (design §4.4, §12.1). Load it from the
top-level ``conftest.py``::

    pytest_plugins = ("agentogami.testing.pytest_plugin",)

or with ``-p agentogami.testing.pytest_plugin``. The plugin itself imports nothing from the
kernel extra: only a test that asks for ``pg_schema`` needs SQLAlchemy and psycopg.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Iterator
from typing import TYPE_CHECKING, NoReturn

import pytest

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

ENV_VAR = "AGENTOGAMI_TEST_DATABASE_URL"  # the same name as agentogami.testing.db.ENV_VAR
# Work item 00.9 owns this switch (spec 00 §4 "Markers"); CI's Postgres job sets it.
REQUIRE_VAR = "AGENTOGAMI_REQUIRE_POSTGRES"
PG_FIXTURE = "pg_schema"
DEFERRED = "deferred:"  # a skip reason that starts so is the only skip REQUIRE_VAR lets through
# Work item 00.9's threshold, from --durations on the full suite (the kit rules' "Fast run" row).
# Hermes has no `slow` marker: its long tests are `integration`, left out by its addopts
# (hermes-agent@0a374d167 pyproject.toml:[tool.pytest.ini_options]); ours is opt-out per run instead.
SLOW_RULE = "its setup or call takes 3 s or more in a full run's --durations"
NOT_SET = f"{ENV_VAR} is not set"
NO_DATABASE = (
    f"{NOT_SET}. Set it to a database whose name ends in '_test', for example "
    "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test. "
    "DATABASE_URL is never used (spec 00 sec. 4)."
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"postgres: needs the Postgres test database ({ENV_VAR}); skips loudly without it",
    )
    config.addinivalue_line(
        "markers",
        f"slow: {SLOW_RULE}; the fast run leaves it out (-m \"not slow and not postgres\")",
    )
    config.addinivalue_line(
        "markers",
        "docker: requires a Linux Docker daemon and the provisioned pinned execution image; never auto-skipped",
    )


# Ported from hermes-agent@0a374d167 tests/conftest.py:pytest_collection_modifyitems (with changes).
# Hermes adds a skip marker to the items whose own marks say they cannot run here, so the marker, not
# a `-m` expression, decides on every lane. Here the mark is derived the same way, from what the test
# asks for: a test that takes `pg_schema` is a `postgres` test whether or not its author said so.
# Unmarked, it would be skipped in the main matrix and filtered out of CI's `-m postgres` job: green
# without its Postgres check ever running. `tryfirst`: the mark must be on the item before pytest's
# own hook applies `-m`, or `-m "not postgres"` would keep a test that takes `pg_schema`.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if PG_FIXTURE in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.postgres)


# Pattern from hermes-agent@0a374d167 scripts/ci/required_results.py:evaluate_gate: in strict mode a
# skipped job fails the gate unless it is on a short list of deferred jobs ("the only skips a strict
# run tolerates"). Hermes judges whole CI jobs; this judges each Postgres test, and the list is a
# `skip` mark whose reason starts with "deferred:" (B6). An xfail is reported as a skip with
# `wasxfail`; it is not a skip, and strict `raises=NotBuilt` has already judged it.
@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if (report.skipped and os.environ.get("AGENTOGAMI_REQUIRE_DOCKER") == "1"
            and item.get_closest_marker("docker") is not None):
        report.outcome = "failed"
        report.longrepr = "AGENTOGAMI_REQUIRE_DOCKER=1, so a Docker guarantee cannot skip or xfail"
    if (
        report.skipped
        and not hasattr(report, "wasxfail")
        and os.environ.get(REQUIRE_VAR) == "1"
        and item.get_closest_marker("postgres") is not None
        and not _deferred(item)
        and not getattr(report, "agentogami_not_applicable", False)  # The conformance plugin vouched for it
    ):
        why = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
        report.outcome = "failed"
        report.longrepr = f"{REQUIRE_VAR}=1, so a Postgres test may skip only when marked deferred: {why}"
    return report


def _deferred(item: pytest.Item) -> bool:
    return any(
        str(mark.kwargs.get("reason", mark.args[0] if mark.args else "")).startswith(DEFERRED)
        for mark in item.iter_markers("skip")
    )


def _no_database() -> NoReturn:
    """No test database: skip, unless the run requires Postgres (00.9: CI sets the switch)."""
    if os.environ.get(REQUIRE_VAR) == "1":
        pytest.fail(f"{REQUIRE_VAR}=1 but {NO_DATABASE}", pytrace=False)
    pytest.skip(NO_DATABASE)


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[PgSchema]:
    """This test session's own schema in the test database, dropped when the session ends."""
    from agentogami.testing.db import isolated_schema, read_test_database_url

    url = read_test_database_url()  # a malformed or non-test URL raises: an error, never a skip
    if url is None:
        _no_database()
    with isolated_schema(url) as schema:
        yield schema


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say it out loud, even under ``-q``: Postgres tests did not run."""
    skipped = [r for r in terminalreporter.stats.get("skipped", []) if NOT_SET in str(r.longrepr)]
    if skipped:
        terminalreporter.write_line(
            f"{len(skipped)} Postgres test(s) SKIPPED: {NO_DATABASE}", yellow=True, bold=True
        )
