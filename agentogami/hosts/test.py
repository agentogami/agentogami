"""`agentogami test [--env ENV]`: the client's evals plus agentogami's conformance suite against the client's own
composition, on the test database (work item 02.48; runtime-hosts.md section 2 row 02.48; design section 12.1
L1162, section 12.3 L1266, section 13.4 L1325). The module is `test.py`, which pytest's default `python_files`
(`test_*.py`, `*_test.py`) does not match, so no run collects it.

`run_client_tests(root, env)` checks, before anything runs, that the client at `root` has `agent.yaml` and
`deploy/<env>.yaml`, that `AGENTOGAMI_TEST_DATABASE_URL` names a test database (`agentogami.testing.db`'s rule: a
`postgresql+psycopg` URL whose database name ends `_test`), and that pytest is installed; any of these missing is
`ClientTestError`, one line that names the variable and never its value. Then it runs pytest in a child process,
`sys.executable -m pytest`, from the client's root, its output streamed and not captured:

- the client's `evals/` (when the folder exists) and `--pyargs agentogami.testing.conformance`, the conformance
  suite shipped in the package, with its plugin (`-p agentogami.testing.conformance.plugin`);
- the client's root and the environment reach the plugin as its options `--agentogami-client` and `--agentogami-env`;
- the environment is this process's, copied, with `AGENTOGAMI_REQUIRE_POSTGRES=1`, so a Postgres case cannot pass by
  skipping, and with the client's root (and its `src/`, when there is one) first on `PYTHONPATH`, so the client's
  package imports whether or not it is installed (the folders `agentogami check` puts on `sys.path`).

`run_client_tests` returns pytest's exit code; `stopped(code)` says why a code other than 0 (passed) and 1 (a
case failed) means the suite did not run, which the CLI reports as exit 2. A client's pytest configuration cannot
make a run pass by leaving the conformance suite out: the plugin refuses a deselected or uncollected case (pytest
exit 4) and fails a skipped one (`conformance/plugin.py`).

Pattern from deepagents@4394bcd libs/evals/deepagents_evals/cli.py:_cmd_run (L319-342: pytest in a subprocess, a
copied environment, `cwd` the suite's folder, `check=False`, 0 is OK and a failure is exit 1) and the exit codes of
its module docstring (L43-58: 0 OK, 1 failures, 2 configuration), with changes: Deep Agents maps every non-zero
pytest code to 1; here only 1 is a failure, and 2-5 (interrupted, internal error, usage error, nothing collected,
listed in hermes-agent@0a374d167 scripts/run_tests_parallel.py:_run_one_file L452-458) are exit 2, since a suite
that did not run proved nothing. Hermes treats 5 as a pass (L460-463, for files whose tests a marker filters out);
`agentogami test` always collects the conformance seed, so nothing collected is a broken run.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from agentogami.testing.db import ENV_VAR, DatabaseRefused, read_test_database_url
from agentogami.hosts.refusals import ServiceMissing

__all__ = ["CONFORMANCE", "PLUGIN", "ClientTestError", "child_command", "child_environ", "run_client_tests", "stopped"]

CONFORMANCE = "agentogami.testing.conformance"
PLUGIN = "agentogami.testing.conformance.plugin"
EVALS = "evals"
REQUIRE_VAR = "AGENTOGAMI_REQUIRE_POSTGRES"  # the same name as agentogami.testing.pytest_plugin.REQUIRE_VAR

# pytest's exit codes other than 0 (passed) and 1 (a case failed), as hermes-agent@0a374d167
# scripts/run_tests_parallel.py:_run_one_file lists them (L452-458).
_STOPPED = {
    2: "the run was interrupted",
    3: "pytest hit an internal error",
    4: "pytest refused its command line or configuration (see its ERROR line)",
    5: "no test was collected",
}


class ClientTestError(Exception):
    """`agentogami test` cannot run: a file it needs is missing, or the test database or pytest is. `message` is one
    line, which never holds the database URL."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def run_client_tests(root: Path, env: str, *, check_cards: bool = False) -> int:
    """Run the client at `root`'s evals and the conformance suite on `deploy/<env>.yaml` (see the module docstring)
    and return pytest's exit code. Raises `ClientTestError` before anything runs when the run cannot happen."""
    _check_ready(root, env)
    command = child_command(root, env)
    environ = child_environ(root, os.environ)
    if check_cards:
        command[1:1] = ["-B"]
        command.extend(["--agentogami-check-cards", "-p", "no:cacheprovider"])
        environ["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run(command, cwd=root, env=environ, check=False)
    return done.returncode


def child_command(root: Path, env: str) -> list[str]:
    """The pytest command: the conformance plugin with the client's root and environment, `-v --tb=short` (Deep
    Agents' `_build_single_trial_argv`, L247-282), the client's `evals/` when it exists, and the conformance suite."""
    evals = root / EVALS
    return [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        PLUGIN,
        f"--agentogami-client={root}",
        f"--agentogami-env={env}",
        "-v",
        "--tb=short",
        *([str(evals)] if evals.is_dir() else []),
        "--pyargs",
        CONFORMANCE,
    ]


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/_harness.py:spawn_child (L35-55: the
# environment copied, the folder to import from prepended to PYTHONPATH without clobbering the inherited value),
# with the client's root (and `src/`) as the folders and AGENTOGAMI_REQUIRE_POSTGRES set.
def child_environ(root: Path, environ: Mapping[str, str]) -> dict[str, str]:
    """`environ` copied, with `AGENTOGAMI_REQUIRE_POSTGRES=1` and the client's folders first on `PYTHONPATH`."""
    child = dict(environ)
    child[REQUIRE_VAR] = "1"
    folders = [str(root), str(root / "src")] if (root / "src").is_dir() else [str(root)]
    inherited = child.get("PYTHONPATH")
    child["PYTHONPATH"] = os.pathsep.join([*folders, inherited] if inherited else folders)
    return child


def stopped(code: int) -> str:
    """Why pytest's exit code `code` (neither 0 nor 1) means the suite did not run, in one line."""
    why = _STOPPED.get(code, "pytest stopped")
    return f"pytest exited with code {code}: {why}; the suite did not run, so nothing was proved"


def _check_ready(root: Path, env: str) -> None:
    if not (root / "agent.yaml").is_file():
        raise ClientTestError("agent.yaml: not found; run agentogami test from the client's root")
    if not (root / "deploy" / f"{env}.yaml").is_file():
        raise ClientTestError(
            f"deploy/{env}.yaml: not found; --env {env} names that file in the client's deploy folder"
        )
    try:
        url = read_test_database_url()
    except DatabaseRefused:
        # Its message shows the URL (the password hidden); this line names the variable only.
        raise ClientTestError(
            f"{ENV_VAR} is refused: it must be a postgresql+psycopg:// URL of a database whose name ends in _test"
        ) from None
    if url is None:
        raise ClientTestError(
            f"{ENV_VAR} is not set: agentogami test runs only on a test database, a postgresql+psycopg:// URL of a "
            "database whose name ends in _test"
        )
    # Pattern from hermes-agent@0a374d167 hermes_cli/main_install_repair.py L253 (`find_spec(...) is None`: a
    # package a configured feature needs is missing, reported with how to install it). Without pytest,
    # `python -m pytest` exits 1, which would read as a failed case.
    if importlib.util.find_spec("pytest") is None:
        raise ClientTestError("pytest is not installed; install the client's dev group: pip install -e . --group dev")
    for package in ("fastapi", "uvicorn"):
        if importlib.util.find_spec(package) is None:
            raise ServiceMissing(f"{package} is not installed: install agentogami[service] (the host's API)")
