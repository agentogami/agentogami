"""T02.48, `agentogami test [--env ENV]` and the conformance seed (work item 02.48; runtime-hosts.md section 2 row
02.48 and section 6 T02.45-T02.48; design section 12.1 L1162, section 12.3 L1266, section 13.4 L1325).

`agentogami test` runs, from the client's root, the client's `evals/` plus agentogami's conformance suite
(`agentogami.testing.conformance`) against the client's own composition, in a pytest child process, on the test
database (`AGENTOGAMI_TEST_DATABASE_URL`, 00.7). These tests run `main(argv)` in-process, in a project `agentogami new`
made, and read what the command and its child print (`capfd`: the child writes to the same descriptors):

- it refuses to run without a test database, outside a client's root or without pytest, and starts no child;
- a broken composition is red, and the failing case is a conformance case named in the output;
- the new project is green: its eval cases and the conformance seed all ran and passed;
- a failing eval is red, and a pytest that could not run is exit 2, not a pass or a finding;
- a client's pytest configuration cannot leave a seed case out: a deselected or uncollected case (`-m`, `--lf`) is
  exit 2, a skipped or xfailed one is red, and a deploy file whose `environment:` differs from `--env` is red;
- the secret variables are never read: a planted key appears nowhere in the output, and the run is green without
  any (the green test).

The tests that start a child take `pg_schema`, so they are `postgres` tests: they skip without the test database
and fail under `AGENTOGAMI_REQUIRE_POSTGRES=1`. The child runs the agentogami under test: `PYTHONPATH` names the folder
this `agentogami` was imported from.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import agentogami
from agentogami.hosts.cli import main

if TYPE_CHECKING:
    from agentogami.testing.db import PgSchema

DATABASE_VARIABLE = "AGENTOGAMI_TEST_DATABASE_URL"
# The variable of the template's key reference, written out by hand (the env adapter's rule), as in test_cli_new.
KEY_VARIABLE = "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"
PLANTED_KEY = "sk-planted-Vb8r2k-test-key-3f61c9"
PLANTED_PASSWORD = "pw-planted-Lm4x7q-test-db-0d25e8"
NOT_A_TEST_DATABASE = f"postgresql+psycopg://agentogami:{PLANTED_PASSWORD}@127.0.0.1:55432/agentogami"
A_TEST_DATABASE = "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test"  # never connected to here
AGENTOGAMI_ROOT = str(Path(agentogami.__file__).resolve().parents[1])  # the child imports this agentogami

# The template's eval cases (evals/fixtures/word_count.json) and the conformance seed, written out by hand.
EVAL_CASES = (
    "evals/test_word_count.py::test_the_tool_is_declared_as_the_fixture_says",
    "evals/test_word_count.py::test_word_count_on_its_fixture[four words]",
    "evals/test_word_count.py::test_word_count_on_its_fixture[extra spaces and a newline]",
    "evals/test_word_count.py::test_word_count_on_its_fixture[empty text]",
)
CONFORMANCE_CASES = (
    "test_capability_conformance[empty]",
    "test_write_tools_have_tool_bound_lost_response_proofs",
    "test_conformance_spec_passes_validation",
    "test_conformance_engine_passes_the_kernel_check",
    "test_conformance_tools_reach_the_model_only_through_dispatch",
    "test_conformance_client_code_passes_the_scan",
    "test_conformance_schema_migrates_to_head",
)
# This installed proof uses its own schema, independently of client assembly.
MIGRATION_CASES = ("test_client_persisted_release_migration",)
RUN_CASES = (
    "A1-model-census", "A2-tool-census", "A3-construction",
    *(f"A4-limit-{reason}" for reason in (
        "budget", "model_requests", "tool_calls", "active_time", "deadline", "context", "denials", "no_progress")),
    "A4-cancel-model_stream", "A4-cancel-read", "A4-database-start", "A4-database-model", "A4-database-read",
    "A4-database-pre_frontier", "A4-database-interrupted_read",
    "A4-exporter", "A5-duplicate-start", "A5-changed-body", "A5-stale-holder",
    "A6-kill-resume", "A6-frontier", "A6-audit-before-result",
    "A7-tenant-isolation", "A7-scope", "A7-server-history", "I13-context-integrity",
)


def _assert_assistant_cases(output: str, *, refused: tuple[str, ...] = ()) -> None:
    """Every assistant case PASSED, except the `refused` ones, which the caller proves FAILED with their reason."""
    missing = [case for case in RUN_CASES if case not in refused
               and not _passed(output, f"test_client_assistant_acceptance[{case}]")]
    assert missing == [], f"missing required assistant acceptance: {missing}\n{output}"


def _copy_release_client(source: Path, destination: Path) -> Path:
    """Keep actual client inputs; publish new evidence away from repository sources."""
    return Path(shutil.copytree(
        source, destination,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", "*.pyo", "capability-cards.json"),
    ))


@pytest.mark.parametrize("existing_card", [False, True], ids=["no-card", "existing-card"])
def test_release_client_copy_isolates_fresh_publication_and_preserves_source_bytes(
    tmp_path: Path, existing_card: bool,
) -> None:
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    files = {
        "agent.yaml": b"name: selected\r\n",
        "deploy/dev.yaml": b"environment: dev\r\n",
        "tools.py": b"def selected_read():\r\n    return 'actual body'\r\n",
        "fixture.json": b'{"selected": true}\n',
    }
    if existing_card:
        files["capability-cards.json"] = b'{"source": "preserve exactly"}\r\n'
    for name, content in files.items():
        (source / name).write_bytes(content)
    (source / "__pycache__").mkdir()
    (source / "__pycache__/tools.pyc").write_bytes(b"irrelevant cached bytecode")
    (source / ".pytest_cache").mkdir()
    (source / ".pytest_cache/README.md").write_bytes(b"irrelevant pytest cache")
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}

    selected = _copy_release_client(source, tmp_path / "selected")

    assert selected != source, "publishing CLI must receive a temporary client, never its source root"
    assert not (selected / "capability-cards.json").exists(), "publication must start without a copied card"
    assert not (selected / "__pycache__").exists()
    assert not (selected / ".pytest_cache").exists()
    assert {path.relative_to(selected): path.read_bytes() for path in selected.rglob("*") if path.is_file()} == {
        Path(name): content for name, content in files.items() if name != "capability-cards.json"
    }
    (selected / "capability-cards.json").write_bytes(b'{"fresh": true}\n')
    assert {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()} == before


def test_copied_reference_client_scan_preserves_internal_write_fixture_registration(
    tmp_path: Path, pg_schema: PgSchema,
) -> None:
    from dataclasses import replace
    from agentogami.hosts.client import load_client
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.conformance.test_composition import test_conformance_client_code_passes_the_scan
    from agentogami.testing.lost_response import registered_fixtures
    from agentogami.testing.reference.harness import CLIENT_ROOT

    selected = _copy_release_client(CLIENT_ROOT, tmp_path / "reference-client")
    assert {path.relative_to(selected): path.read_bytes() for path in selected.rglob("*.py")} == {
        path.relative_to(CLIENT_ROOT): path.read_bytes() for path in CLIENT_ROOT.rglob("*.py")
    }, "the real release-client copy must preserve every Python source file"
    test_conformance_client_code_passes_the_scan(load_client(selected, "dev"))

    from agentogami.testing.reference import writes
    assert Path(writes.__file__).resolve().parent == CLIENT_ROOT.resolve().parent
    assert not (selected / "writes.py").exists()
    migrate(pg_schema)
    with assembled(replace(writes.fixture_client(), root=selected), pg_schema) as composition:
        fixtures = registered_fixtures(composition)
        assert {fixture.spec.name for fixture in fixtures} == {
            "records.write_idempotent", "records.write_reconcilable", "records.write_unsafe"}
        assert all(fixture.callback is writes.write and fixture.bind is writes.bind for fixture in fixtures)


class _NoChild:
    """Stands in for `subprocess.Popen` (which `subprocess.run` calls): records a start and refuses it."""

    def __init__(self) -> None:
        self.started: list[Any] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.started.append(args)
        raise AssertionError("agentogami test started a child process")


@pytest.mark.parametrize("missing", ["fastapi", "uvicorn"])
def test_cli_test_refuses_missing_service_before_starting_child(
    project: Path, no_child: _NoChild, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], missing: str,
) -> None:
    monkeypatch.setenv(DATABASE_VARIABLE, A_TEST_DATABASE)
    monkeypatch.setitem(sys.modules, missing, None)
    monkeypatch.chdir(project)
    assert main(["test"]) == 2
    assert "install agentogami[service]" in capfd.readouterr().err
    assert no_child.started == []


@pytest.fixture
def project(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> Path:
    """A client project made by `agentogami new`, its output dropped."""
    folder = tmp_path / "acme-agent"
    assert main(["new", "acme-agent", "--dir", str(folder)]) == 0
    capfd.readouterr()
    return folder


@pytest.fixture
def no_child(monkeypatch: pytest.MonkeyPatch) -> _NoChild:
    recorder = _NoChild()
    monkeypatch.setattr(subprocess, "Popen", recorder)
    return recorder


def _run_agentogami_test(
    project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *args: str
) -> tuple[int, str]:
    """`agentogami test *args` from `project`'s root, its child on this agentogami and with no `PYTEST_ADDOPTS`. Returns
    the exit code and everything the command and its child printed."""
    monkeypatch.chdir(project)
    # Prepended, never replacing: the inherited path carries the dependencies this agentogami is run with.
    inherited = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([AGENTOGAMI_ROOT, inherited] if inherited else [AGENTOGAMI_ROOT]))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    code = main(["test", *args])
    captured = capfd.readouterr()
    return code, captured.out + captured.err


def _without_secret_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `AGENTOGAMI_SECRET_*` variable for the rest of the test (its child inherits the environment)."""
    for name in [name for name in os.environ if name.startswith("AGENTOGAMI_SECRET_")]:
        monkeypatch.delenv(name)


def _passed(output: str, case: str) -> bool:
    return re.search(rf"^\S*{re.escape(case)} PASSED", output, re.MULTILINE) is not None


def _summary(output: str) -> str:
    """pytest's final result line."""
    lines = [line for line in output.splitlines() if re.match(r"^=+ .* in [0-9.]+s", line)]
    assert lines, output
    return lines[-1]


# --------------------------------------------------------------------------------------------
# The refusals: no child is started.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [None, NOT_A_TEST_DATABASE], ids=["unset", "not-a-test-database"])
def test_agentogami_test_refuses_without_test_database(
    url: str | None,
    project: Path,
    no_child: _NoChild,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """No `AGENTOGAMI_TEST_DATABASE_URL`, or one whose database name does not end `_test`: exit 2, one line on stderr
    naming the variable and never its value, and no pytest started."""
    if url is None:
        monkeypatch.delenv(DATABASE_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(DATABASE_VARIABLE, url)
    monkeypatch.chdir(project)

    code = main(["test"])

    captured = capfd.readouterr()
    assert code == 2
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1, captured.err
    assert DATABASE_VARIABLE in lines[0]
    assert "Traceback" not in captured.err
    assert PLANTED_PASSWORD not in captured.err
    assert "127.0.0.1:55432" not in captured.err
    assert no_child.started == []


@pytest.mark.parametrize(
    ("remove", "args", "named"),
    [("agent.yaml", (), "agent.yaml"), (None, ("--env", "staging"), "deploy/staging.yaml")],
    ids=["no-agent-yaml", "no-deploy-file"],
)
def test_agentogami_test_refuses_outside_a_client_root(
    remove: str | None,
    args: tuple[str, ...],
    named: str,
    project: Path,
    no_child: _NoChild,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """`agent.yaml` and `deploy/<env>.yaml` must exist in the folder it runs from: exit 2, one line naming the
    missing file, no child."""
    if remove is not None:
        (project / remove).unlink()
    monkeypatch.chdir(project)

    code = main(["test", *args])

    captured = capfd.readouterr()
    assert code == 2
    assert captured.err.strip().splitlines() == [captured.err.strip()]
    assert named in captured.err
    assert no_child.started == []


def test_agentogami_test_refuses_without_pytest(
    project: Path, no_child: _NoChild, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """With pytest missing, `python -m pytest` would exit 1, which reads as findings: exit 2 and one line instead.
    The test database is set, so pytest is what is missing."""
    monkeypatch.chdir(project)
    monkeypatch.setenv(DATABASE_VARIABLE, A_TEST_DATABASE)
    monkeypatch.setitem(sys.modules, "pytest", None)  # `import pytest` and `find_spec("pytest")` find nothing

    code = main(["test"])

    captured = capfd.readouterr()
    assert code == 2
    assert captured.err.strip().splitlines() == [captured.err.strip()]
    assert "pytest is not installed" in captured.err
    assert no_child.started == []


# --------------------------------------------------------------------------------------------
# The runs: each starts one pytest child on the test database.
# --------------------------------------------------------------------------------------------


@pytest.mark.slow
def test_agentogami_test_red_on_broken_composition(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A role naming a model the deploy file does not list: exit 1, and the failing case is the conformance
    suite's validation case, named in the output."""
    agent = project / "agent.yaml"
    text = agent.read_text(encoding="utf-8")
    assert "anthropic:claude-sonnet-4-6" in text
    agent.write_text(text.replace("anthropic:claude-sonnet-4-6", "anthropic:code/not-listed"), encoding="utf-8")
    _without_secret_variables(monkeypatch)

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 1, output
    failed = r"^FAILED \S*test_composition\.py::test_conformance_spec_passes_validation"
    assert re.search(failed, output, re.MULTILINE), output
    assert all(_passed(output, case) for case in EVAL_CASES), output


@pytest.mark.slow
def test_agentogami_test_green_on_new_project(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """`agentogami new` then `agentogami test`, with no secret variable set: exit 0, and pytest's report shows every
    eval case and every conformance seed case passed, and nothing else."""
    _without_secret_variables(monkeypatch)
    monkeypatch.chdir(project)
    # Match the generated CI's references for check, which resolves names but
    # opens no database/provider. Conformance must still pass without them.
    with monkeypatch.context() as check_env:
        check_env.setenv(KEY_VARIABLE, "ci-placeholder-not-a-key")
        check_env.setenv("AGENTOGAMI_SECRET_POSTGRES_DSN", A_TEST_DATABASE)
        assert main(["check", "--env", "prod"]) == 0
    capfd.readouterr()

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 0, output
    missing = [case for case in (*EVAL_CASES, *CONFORMANCE_CASES, *MIGRATION_CASES) if not _passed(output, case)]
    assert missing == [], output
    _assert_assistant_cases(output)
    summary = _summary(output)
    expected = len(EVAL_CASES) + len(CONFORMANCE_CASES) + len(MIGRATION_CASES) + len(RUN_CASES)
    assert re.search(rf"\b{expected} passed\b", summary), summary
    assert not re.search(r"failed|error|skipped|xfail|xpass|deselected", summary), summary


@pytest.mark.slow
@pytest.mark.parametrize("client", ["reference", "brain"])
def test_cli_runs_every_assistant_acceptance_on_the_selected_release_client(
    pg_schema: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], client: str,
) -> None:
    root = Path(AGENTOGAMI_ROOT)
    source = root / ("agentogami/testing/reference/client" if client == "reference" else "clients/brain")
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    selected = _copy_release_client(source, tmp_path / client)
    card = selected / "capability-cards.json"
    assert not card.exists(), "the actual CLI must publish fresh cards"
    _without_secret_variables(monkeypatch)
    try:
        code, output = _run_agentogami_test(selected, monkeypatch, capfd)
    finally:
        assert {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()} == before
    print(output)  # Retain positive child evidence under pytest -rP.
    # 05.49: the brain, which composes under the operator profile, is green too: the conformance kit supplies the
    # trusted execution binding and the verified skill pins that profile requires (agentogami.testing.conformance.host_services).
    assert code == 0, output
    _assert_assistant_cases(output)
    assert not re.search(r"failed|error|skipped|xfail|xpass|deselected", _summary(output)), output
    assert card.is_file(), output
    assert json.loads(card.read_text(encoding="utf-8")), "fresh publication must contain the selected client's cards"
    # Review of 2026-11-19, finding 4: the brain's GPT fallback links are on the OpenAI wire, which the scenarios do not script;
    # a green run says it did not cover them, and a client with no such link gets no such line.
    dropped = "agentogami test: ran the client's chat roles without their cross-wire fallback links ("
    if client == "brain":
        assert dropped + "main: openai:gpt-5.4; summarizer: " in output, output
    else:
        assert dropped not in output, output


@pytest.mark.parametrize("omitted", ["partial-runs", "empty-parameter", "partial-composition", "collect-only", "setup-only"])
def test_cli_refuses_incomplete_assistant_scenario_evidence(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], omitted: str,
) -> None:
    # Collection-only keeps this attack cheap while proving the absence of
    # executable evidence cannot be reported as success.
    if omitted in ("collect-only", "setup-only"):
        source = ""
    elif omitted == "partial-composition":
        source = ('def pytest_collection_modifyitems(items):\n'
                  '    items[:] = [item for item in items if item.name != "test_conformance_client_code_passes_the_scan"]\n')
    elif omitted == "partial-runs":
        source = ('def pytest_collection_modifyitems(items):\n'
                  '    items[:] = [item for item in items if item.name != "test_client_assistant_acceptance[A4-limit-budget]"]\n')
    else:
        source = ('import pytest\n'
                  'def pytest_configure(config):\n'
                  '    from agentogami.testing.conformance import test_runs\n'
                  '    test_runs.test_client_assistant_acceptance.pytestmark = [pytest.mark.parametrize("scenario", [])]\n')
    (project / "conftest.py").write_text(source, encoding="utf-8")
    option = "--setup-only" if omitted == "setup-only" else "--collect-only"
    (project / "pytest.ini").write_text(f"[pytest]\naddopts = {option}\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 2, output
    assert not (project / "capability-cards.json").exists(), "incomplete evidence must not publish cards"
    if omitted in ("collect-only", "setup-only"):
        assert "required conformance evidence" in output, output
    elif omitted == "partial-composition":
        assert "required conformance evidence" in output and "test_conformance_client_code_passes_the_scan" in output, output
    else:
        assert "required assistant evidence" in output and "A4-limit-budget" in output, output


def test_cli_rejects_unreviewed_client_read_body_even_with_the_template_toolspec(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    body = project / "src" / "acme_agent" / "tools" / "words.py"
    body.write_text(body.read_text(encoding="utf-8") + "\n# An unreviewed client modification.\n", encoding="utf-8")
    # Stop at the first missing fixture: do not repeatedly execute a client
    # whose offline arguments have not been reviewed.
    (project / "pytest.ini").write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 1, output
    assert "selected client has no reviewed offline executable READ fixture" in output, output


@pytest.mark.slow
def test_agentogami_test_red_on_a_failing_eval(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """An eval whose fixture expects the wrong answer: exit 1, that case FAILED, the conformance seed green."""
    fixture = project / "evals" / "fixtures" / "word_count.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    cases["cases"][0]["expected"] = "5 words"
    fixture.write_text(json.dumps(cases), encoding="utf-8")
    _without_secret_variables(monkeypatch)

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 1, output
    failed = r"^FAILED evals/test_word_count\.py::test_word_count_on_its_fixture\[four words\]"
    assert re.search(failed, output, re.MULTILINE), output
    assert all(_passed(output, case) for case in CONFORMANCE_CASES), output


@pytest.mark.slow
def test_agentogami_test_never_reads_the_secret_variables(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The key's variable set to a planted value: the run is green, and the value appears nowhere in what the
    command and its child print. (Green without any secret variable is `test_agentogami_test_green_on_new_project`.)"""
    _without_secret_variables(monkeypatch)
    monkeypatch.setenv(KEY_VARIABLE, PLANTED_KEY)

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 0, output
    assert PLANTED_KEY not in output
    assert all(_passed(output, case) for case in CONFORMANCE_CASES), output


def test_agentogami_test_reports_a_pytest_that_could_not_run(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """pytest stopping with a code other than 0 or 1 (here 4, a usage error from an unknown option) is exit 2 with
    one line from agentogami test, never a pass or a finding."""
    _without_secret_variables(monkeypatch)
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHONPATH", AGENTOGAMI_ROOT)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--agentogami-no-such-option")

    code = main(["test"])

    captured = capfd.readouterr()
    assert code == 2, captured.out + captured.err
    ours = [line for line in captured.err.splitlines() if line.startswith("agentogami test:")]
    assert len(ours) == 1, captured.err
    assert "4" in ours[0]
    assert "refused its command line or configuration" in ours[0]


@pytest.mark.slow
def test_agentogami_test_refuses_when_client_config_deselects_seed_cases(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A client's pytest configuration that leaves seed cases out (here `addopts = "-m 'not postgres'"`, which
    drops the three cases that take the test schema) must not turn the run green: pytest refuses its configuration
    (exit 4), `agentogami test` is exit 2, and the output names the cases that were left out."""
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + "\n[tool.pytest.ini_options]\naddopts = \"-m 'not postgres'\"\n",
        encoding="utf-8",
    )
    _without_secret_variables(monkeypatch)

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 2, output
    assert "deselected" in output, output
    left_out = (
        "test_conformance_engine_passes_the_kernel_check",
        "test_conformance_tools_reach_the_model_only_through_dispatch",
        "test_conformance_schema_migrates_to_head",
    )
    assert all(case in output for case in left_out), output
    assert not re.search(r"\b\d+ passed\b", output), output  # the refusal comes before any case runs


@pytest.mark.slow
def test_agentogami_test_refuses_environment_mismatch(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """`deploy/prod.yaml` that says `environment: dev`, then `agentogami test --env prod`: the file would be validated
    and run under dev's rules, so the conformance validation case refuses it with `agentogami check`'s message
    (exit 1); it is the only case that fails."""
    prod = project / "deploy" / "prod.yaml"
    text = prod.read_text(encoding="utf-8")
    assert "\nenvironment: prod\n" in text
    prod.write_text(text.replace("\nenvironment: prod\n", "\nenvironment: dev\n"), encoding="utf-8")
    _without_secret_variables(monkeypatch)

    code, output = _run_agentogami_test(project, monkeypatch, capfd, "--env", "prod")

    assert code == 1, output
    failed = r"^FAILED \S*test_composition\.py::test_conformance_spec_passes_validation"
    assert re.search(failed, output, re.MULTILINE), output
    assert "the file says environment: dev, but --env prod names it" in output, output
    assert len(re.findall(r"^FAILED ", output, re.MULTILINE)) == 1, output


@pytest.mark.slow
def test_agentogami_test_fails_a_seed_case_the_client_config_skips(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A client's `conftest.py` that skips the conformance cases (it marks them `skip`, or `xfail` so that one is not
    run) must not turn the run green: each is reported as an ERROR (a failed setup), so `agentogami test` is exit 1,
    and the client's own evals still pass."""
    (project / "conftest.py").write_text(
        "import pytest\n\n\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        if item.nodeid.startswith(\"evals/\"):\n"
        "            continue\n"
        "        if item.name.endswith(\"_passes_validation\"):\n"
        "            item.add_marker(pytest.mark.xfail(run=False, reason=\"client xfail\"))\n"
        "        else:\n"
        "            item.add_marker(pytest.mark.skip(reason=\"client skip\"))\n",
        encoding="utf-8",
    )
    _without_secret_variables(monkeypatch)

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 1, output
    for case in (*CONFORMANCE_CASES, *MIGRATION_CASES):
        assert re.search(rf"^\S*{re.escape(case)} ERROR", output, re.MULTILINE), (case, output)
    assert "may not be skipped" in output and "may not be xfailed" in output, output
    assert all(_passed(output, case) for case in EVAL_CASES), output
    summary = _summary(output)
    expected_errors = len(CONFORMANCE_CASES) + len(MIGRATION_CASES) + len(RUN_CASES)
    assert re.search(rf"\b{expected_errors} errors\b", summary) and re.search(r"\b4 passed\b", summary), summary
    assert not re.search(r"skipped|xfailed", summary), summary


@pytest.mark.slow
def test_agentogami_test_refuses_when_last_failed_rerun_skips_the_suite(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """`addopts = "--lf"` after a run that left one eval failed, and a fix: pytest skips the files with no failure
    without deselecting a case, so the conformance module is never collected and the rerun would pass on one eval.
    Pytest refuses it (exit 4): `agentogami test` is exit 2, and the output names the module that was left out."""
    fixture = project / "evals" / "fixtures" / "word_count.json"
    original = fixture.read_text(encoding="utf-8")
    broken = json.loads(original)
    broken["cases"][0]["expected"] = "5 words"
    fixture.write_text(json.dumps(broken), encoding="utf-8")
    _without_secret_variables(monkeypatch)
    # Only this real generated eval is needed to seed pytest's lastfailed cache.
    # The failing-eval CLI test separately proves it alongside full conformance.
    from agentogami.hosts.test import child_environ
    monkeypatch.chdir(project)
    # Prepended, never replacing: the inherited path carries the dependencies this agentogami is run with.
    inherited = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([AGENTOGAMI_ROOT, inherited] if inherited else [AGENTOGAMI_ROOT]))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    first = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", EVAL_CASES[1], "-v", "--tb=short"],
        cwd=project, env=child_environ(project, os.environ), check=False,
    )
    captured = capfd.readouterr()
    output = captured.out + captured.err
    with capfd.disabled():
        print(output)
    assert first.returncode == 1, output
    assert re.search(rf"^FAILED {re.escape(EVAL_CASES[1])}", output, re.MULTILINE), output
    assert re.search(r"\b1 failed\b", _summary(output)), output
    assert json.loads((project / ".pytest_cache/v/cache/lastfailed").read_text(encoding="utf-8")) == {
        EVAL_CASES[1]: True,
    }
    fixture.write_text(original, encoding="utf-8")
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + "\n[tool.pytest.ini_options]\naddopts = \"--lf\"\n", encoding="utf-8"
    )

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 2, output
    assert "agentogami.testing.conformance.test_composition" in output and "was not collected" in output, output
    assert not re.search(r"\b\d+ passed\b", output), output
    with capfd.disabled():
        print(output)


def _fake_capability_client(project: Path, *, missing: bool = False, read_only: bool = True) -> None:
    import yaml
    agent = project / "agent.yaml"
    spec = yaml.safe_load(agent.read_text(encoding="utf-8"))
    spec["profile"] = "act"
    keys = ("conformance-read-alpha", "conformance-read-beta") if read_only else ("conformance-alpha", "conformance-beta")
    spec["capabilities"] = {"fake-alpha": {}} if missing else {key: {} for key in keys}
    if not read_only:   # the writes ask, so each has a reviewer rule; what is missing is the fixture
        spec.setdefault("policy", {}).setdefault("approvals", {}).update({
            f"{name}.write": {"reviewers": {"role": "supervisor", "not_requester": True}} for name in ("alpha", "beta")})
    agent.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    (project / "conftest.py").write_text(
        'pytest_plugins = ("agentogami.testing.fakes.capability_catalog",)\n', encoding="utf-8",
    )


def test_selected_fixture_catalog_reaches_real_worker_and_restores_wiring(
    pg_schema: PgSchema, project: Path,
) -> None:
    from agentogami.hosts.client import load_client
    from agentogami.testing.fakes.capability_catalog import CATALOG
    from agentogami.testing.faults import spawn_child
    from agentogami.testing.reference.harness import ReferenceKernel

    _fake_capability_client(project)
    kernel = ReferenceKernel(pg_schema, client=load_client(project, "dev"), catalog=CATALOG)
    environ = kernel._worker_environ(project / "barrier")
    assert environ.get("AGENTOGAMI_REFERENCE_CAPABILITY_FIXTURES"), "selected fixture provenance is missing from worker transport"
    child = spawn_child('''
from agentogami.hosts.client import load_client
from agentogami.hosts import wiring
from agentogami.kernel.compose.capabilities import load_capability
from agentogami.testing.fakes.capability_conformance import read_alpha, read_beta
from agentogami.testing.reference.worker_host import fixture_catalog
from pathlib import Path
import os
client = load_client(Path(os.environ["AGENTOGAMI_CLIENT_ROOT"]), os.environ["AGENTOGAMI_ENV"])
original = wiring.CATALOG
try:
    with fixture_catalog(client):
        assert load_capability(wiring.CATALOG, "conformance-read-alpha") is read_alpha
        assert load_capability(wiring.CATALOG, "conformance-read-beta") is read_beta
        assert "disabled-explosive" not in wiring.CATALOG
        raise RuntimeError("exercise finally")
except RuntimeError as error:
    assert str(error) == "exercise finally"
assert wiring.CATALOG is original
print("selected reviewed fixture identities reached real worker; catalog restored")
''', env=environ)
    try:
        stdout, stderr = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()
    assert child.returncode == 0, stderr.decode("utf-8", errors="replace")
    print(stdout.decode("utf-8"))


@pytest.mark.parametrize("defect", ["path", "identity", "unreviewed"])
def test_worker_fixture_transport_rejects_unreviewed_descriptor_provenance(
    monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    from agentogami.testing.fakes import capability_conformance as fixtures
    from agentogami.testing.fakes.capability_catalog import CATALOG, reviewed_fixture_entries

    key = "conformance-read-alpha"
    catalog = dict(CATALOG)
    if defect == "path":
        catalog[key] = "unreviewed.module:descriptor"  # Refuse before importing arbitrary paths.
    elif defect == "identity":
        monkeypatch.setattr(fixtures, "read_alpha", fixtures.ProbeDescriptor(key, "read_alpha"))
    else:
        key = "unreviewed"
        catalog[key] = "unreviewed.module:descriptor"
    with pytest.raises(AssertionError, match={
        "path": "descriptor path differs", "identity": "belongs to another descriptor",
        "unreviewed": "missing reviewed worker fixture",
    }[defect]):
        reviewed_fixture_entries(catalog, [key])


@pytest.mark.parametrize("capability", ["tasks", "exec", "quality"])
def test_worker_fixture_transport_accepts_a_shipped_capability_only_at_its_shipped_path(capability: str) -> None:
    """A real client's shipped capability (the brain's) reaches a killed worker at its catalog path, and only there."""
    from agentogami.capabilities.catalog import CATALOG as SHIPPED
    from agentogami.testing.fakes.capability_catalog import reviewed_fixture_entries

    assert reviewed_fixture_entries(dict(SHIPPED), [capability]) == {capability: SHIPPED[capability]}
    with pytest.raises(AssertionError, match="descriptor path differs"):
        reviewed_fixture_entries({**SHIPPED, capability: "unreviewed.module:descriptor"}, [capability])


@pytest.mark.parametrize("raw", ["not-json", "[]", "{}"])
def test_worker_fixture_override_refuses_invalid_or_incomplete_transport(
    project: Path, monkeypatch: pytest.MonkeyPatch, raw: str,
) -> None:
    from agentogami.hosts import wiring
    from agentogami.hosts.client import load_client
    from agentogami.testing.reference.harness import FIXTURES_VAR
    from agentogami.testing.reference.worker_host import fixture_catalog

    _fake_capability_client(project)
    monkeypatch.setenv(FIXTURES_VAR, raw)
    original = wiring.CATALOG
    with pytest.raises(AssertionError, match="worker fixture"):
        with fixture_catalog(load_client(project, "dev")):
            pytest.fail("invalid fixture transport entered worker host")
    assert wiring.CATALOG is original


def test_worker_without_fixture_provenance_preserves_unknown_capability_refusal(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentogami.hosts import wiring
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose import validate
    from agentogami.testing.reference.harness import FIXTURES_VAR
    from agentogami.testing.reference.worker_host import fixture_catalog

    _fake_capability_client(project)
    monkeypatch.delenv(FIXTURES_VAR, raising=False)
    client = load_client(project, "dev")
    original = wiring.CATALOG
    with fixture_catalog(client):
        assert wiring.CATALOG is original
        report = validate(client.spec, client.deploy, catalog=wiring.CATALOG)
        assert any("unknown capability conformance-read-alpha" in refusal.message for refusal in report.refusals)
    assert wiring.CATALOG is original


@pytest.mark.slow
def test_write_tool_without_fixture_fails_test(pg_schema, project, monkeypatch, capfd):
    _fake_capability_client(project, read_only=False)
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    print(output)
    assert code == 1, "write declaration without explicit lost-response evidence passed: " + output
    for tool in ("alpha.write", "beta.write"):
        assert (f"act-requirement tools.{tool}.fixtures "
                "write tool requires one fixture bound to its exact declaration and callback") in output, output
    assert not (project / "capability-cards.json").exists(), "a failed run published cards"


@pytest.mark.slow
def test_cli_publishes_only_executed_registered_write_fixtures(pg_schema, project, monkeypatch, capfd):
    import yaml
    from agentogami.testing.reference.act import ACT_SECRETS
    from agentogami.testing.reference.writes import fixture_client
    for name, value in ACT_SECRETS.items():
        monkeypatch.setenv(name, value)
    source = fixture_client()
    path = project / "agent.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    spec["profile"] = "act"
    spec["tools"]["modules"].extend(source.spec.tools.modules)
    spec["policy"] = source.spec.policy.model_dump(mode="json")
    path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    path = project / "deploy" / "dev.yaml"
    deployment = yaml.safe_load(path.read_text(encoding="utf-8"))
    deployment["identity"] = source.deploy.identity.model_dump(mode="json")
    path.write_text(yaml.safe_dump(deployment, sort_keys=False), encoding="utf-8")

    code, output = _run_agentogami_test(project, monkeypatch, capfd)

    assert code == 0, output
    assert _passed(output, "test_write_tools_have_tool_bound_lost_response_proofs"), output
    document = json.loads((project / "capability-cards.json").read_text(encoding="utf-8"))
    writes = [card for card in document["cards"] if card["effect"].startswith("write_")]
    assert len(writes) == 3
    assert all(card["fixtures"] == ["F3", "F3-after-cancel"] for card in writes)
    assert all(card["body_executed"] is True for card in writes)
    assert all("lost-response fixture not exercised" not in " ".join(card["unverified"]) for card in writes)


@pytest.mark.slow
def test_check_fails_on_stale_committed_card(pg_schema, project, monkeypatch, capfd):
    """Publish real enabled-capability evidence, then check historical dates and refuse stale cards."""
    from agentogami.testing.conformance.cards import cards_current

    _fake_capability_client(project)
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    # Pytest may render node paths with Windows separators; keep case identities exact.
    output = output.replace("\\", "/")
    with capfd.disabled():
        print(output)
    assert code == 0, output
    assert all(_passed(output, f"test_capability_conformance[{key}]")
               for key in ("conformance-read-alpha", "conformance-read-beta")), output
    assert all(_passed(output, case) for case in (*EVAL_CASES, *MIGRATION_CASES)), output
    # Two enabled capability cases replace the empty-capability case.
    expected = len(EVAL_CASES) + len(CONFORMANCE_CASES) + len(MIGRATION_CASES) + len(RUN_CASES) + 1
    assert f"{expected} passed" in _summary(output), output
    card_file = project / "capability-cards.json"
    assert card_file.is_file(), "agentogami test did not generate cards"
    original = card_file.read_bytes()
    rendered = original.decode("utf-8")  # Authentic output of the real successful execution, unchanged below.
    document = json.loads(original)
    assert {proof["capability"] for proof in document["capability_conformance"]} == {
        "conformance-read-alpha", "conformance-read-beta"}
    assert all(proof["scope"] == "capability" for proof in document["capability_conformance"])
    for card in document["cards"]:
        assert card["conformance"] == []
        if card["capability"] is not None:
            assert card["body_executed"] is card["name"].endswith((".external", ".large"))
    assert document["cards"] and all(card["effect"] == "read" for card in document["cards"])
    # A past, valid proof date stays historical: the date alone never creates drift.
    document["tested_date"] = "2026-01-01"
    card_file.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    historical = card_file.read_bytes()
    code, output = _run_agentogami_test(project, monkeypatch, capfd, "--check")
    with capfd.disabled():
        print(output)
    assert code == 0, output
    assert card_file.read_bytes() == historical
    for defect in ("stale", "orphan", "missing", "malformed"):
        changed = json.loads(original)
        if defect == "stale":
            changed["cards"][0]["version"] = "stale-version"
        elif defect == "orphan":
            changed["cards"].append({"name": "orphan", "kind": "tool"})
        elif defect == "missing":
            changed["cards"].pop()
        card_file.write_bytes(b"not JSON\xff" if defect == "malformed" else
                              (json.dumps(changed, indent=2, sort_keys=True) + "\n").encode())
        before = {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
        if defect == "stale":
            # Keep a real CLI failure, including its complete conformance run.
            code, output = _run_agentogami_test(project, monkeypatch, capfd, "--check")
            with capfd.disabled():
                print(output)
            assert code == 1 and "missing, stale or orphan cards" in output, output
        else:
            # Only card bytes differ: reuse the genuine unchanged execution
            # through the same production comparison used by the CLI plugin.
            assert not cards_current(card_file, rendered), defect
        assert before == {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
    card_file.unlink()
    before = {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
    assert not cards_current(card_file, rendered), "absent card was accepted"
    assert before == {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
    assert not card_file.exists()


@pytest.mark.slow
@pytest.mark.parametrize("omitted", ["missing", "deselected", "uncollected", "partial", "skipped"])
def test_agentogami_test_refuses_omitted_capability_evidence(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], omitted: str,
) -> None:
    """Neither missing executable fixtures nor client selection/marks may certify a capability."""
    _fake_capability_client(project, missing=omitted == "missing")
    conftest = project / "conftest.py"
    if omitted == "deselected":
        (project / "pytest.ini").write_text('[pytest]\naddopts = -k "not test_capability_conformance"\n', encoding="utf-8")
    elif omitted == "uncollected":
        (project / "pytest.ini").write_text('[pytest]\npython_functions = test_conformance_* test_the_* test_word_*\n',
                                            encoding="utf-8")
    elif omitted == "skipped":
        conftest.write_text(conftest.read_text(encoding="utf-8") +
            'import pytest\ndef pytest_collection_modifyitems(items):\n'
            '    for item in items:\n'
            '        if item.name.startswith("test_capability_conformance["):\n'
            '            item.add_marker(pytest.mark.skip(reason="omitted capability evidence"))\n', encoding="utf-8")
    elif omitted == "partial":
        conftest.write_text(conftest.read_text(encoding="utf-8") +
            'def pytest_collection_modifyitems(items):\n'
            '    items[:] = [item for item in items\n'
            '                if item.name != "test_capability_conformance[conformance-read-alpha]"]\n', encoding="utf-8")
    if omitted in {"missing", "skipped"}:
        (project / "pytest.ini").write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == (1 if omitted in {"missing", "skipped"} else 2), output
    expected = {"missing": "missing required executable conformance fixture", "deselected": "deselected",
                "uncollected": "was not collected", "partial": "missing conformance-read-alpha",
                "skipped": "may not be skipped"}
    assert expected[omitted] in output, output


# ---- an agent with no client code has no READ tool of its own to drive ------------------------------------------

NEEDS_CLIENT_READ = ("A1-model-census", "A2-tool-census", "A4-exporter", "A6-kill-resume", "A6-frontier", "A6-audit-before-result")


def _faq_project(project: Path) -> Path:
    """A project with no client code at all (an FAQ bot): `tools.modules` is empty and there are no word-count evals."""
    import yaml
    spec = project / "agent.yaml"
    raw = yaml.safe_load(spec.read_text(encoding="utf-8"))
    raw["tools"] = {"modules": []}
    spec.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    shutil.rmtree(project / "evals")
    return project


@pytest.mark.slow
def test_agentogami_test_reports_the_read_cases_as_not_applicable_for_an_agent_with_no_client_code(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The six scenarios that drive the client's own READ tool are NOT APPLICABLE, said so by name and reason in the
    run's summary, never counted as passed; every other case runs and passes; the run is green (exit 0)."""
    _without_secret_variables(monkeypatch)
    code, output = _run_agentogami_test(_faq_project(project), monkeypatch, capfd)
    assert code == 0, output
    assert f"{len(NEEDS_CLIENT_READ)} case(s) NOT APPLICABLE to this agent (not counted as passed)" in output, output
    for scenario in NEEDS_CLIENT_READ:
        assert re.search(rf"not applicable\s+\S*test_client_assistant_acceptance\[{re.escape(scenario)}\]: this agent has no client code", output), scenario
        assert not _passed(output, f"test_client_assistant_acceptance[{scenario}]"), "a not applicable case is never a pass"
    others = [case for case in RUN_CASES if case not in NEEDS_CLIENT_READ]
    assert [case for case in others if not _passed(output, f"test_client_assistant_acceptance[{case}]")] == [], output
    summary = _summary(output)
    assert re.search(rf"\b{len(CONFORMANCE_CASES) + len(MIGRATION_CASES) + len(others)} passed\b", summary), summary
    assert re.search(rf"\b{len(NEEDS_CLIENT_READ)} skipped\b", summary) and not re.search(r"failed|error", summary), summary


@pytest.mark.slow
def test_a_skip_for_any_other_reason_or_in_any_other_case_still_fails(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The N/A outcome is one narrow thing: a client's conftest cannot use it to skip another case or the same case for another reason."""
    _without_secret_variables(monkeypatch)
    _faq_project(project)
    (project / "conftest.py").write_text(
        "import pytest\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        name = item.name\n"
        "        if name == 'test_client_assistant_acceptance[A3-construction]':\n"
        "            item.add_marker(pytest.mark.skip(reason='NOT APPLICABLE: a client says so'))\n"
        "        if name == 'test_client_assistant_acceptance[A1-model-census]':\n"
        "            item.add_marker(pytest.mark.skip(reason='skipped for another reason'))\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 1, output
    refused = re.findall(r"^(?:FAILED|ERROR) \S*test_client_assistant_acceptance\[(\S+?)\]", output, re.MULTILINE)
    assert sorted(set(refused)) == ["A1-model-census", "A3-construction"], output   # a skip is reported as an error at setup
    assert "may not be skipped" in output and "NOT APPLICABLE to this agent (not counted as passed)" in output
    assert "5 case(s) NOT APPLICABLE" in output, "the client's two skips are not among the six the suite found not applicable"


@pytest.mark.slow
def test_an_agent_with_client_code_but_no_reviewed_read_fixture_still_fails(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """Not applicable is for an agent with NO client code: an unreviewed client READ body keeps today's red (the test above this
    section's own: test_cli_rejects_unreviewed_client_read_body_even_with_the_template_toolspec)."""
    body = project / "src" / "acme_agent" / "tools" / "words.py"
    body.write_text(body.read_text(encoding="utf-8") + "\n# An unreviewed client modification.\n", encoding="utf-8")
    (project / "pytest.ini").write_text("[pytest]\naddopts = -x\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 1 and "selected client has no reviewed offline executable READ fixture" in output, output
    assert "NOT APPLICABLE" not in output


@pytest.mark.slow
def test_an_agent_with_client_code_cannot_claim_not_applicable(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The plugin checks the claim against the composition: with client code in it, a NOT APPLICABLE skip is a failure."""
    _without_secret_variables(monkeypatch)
    (project / "conftest.py").write_text(
        "import pytest\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        if item.name == 'test_client_assistant_acceptance[A2-tool-census]':\n"
        "            item.add_marker(pytest.mark.skip(reason='NOT APPLICABLE: this agent has no client code, it says'))\n", encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 1 and "may not be skipped" in output, output
    assert "NOT APPLICABLE to this agent" not in output, "nothing was found not applicable"


@pytest.mark.slow
def test_the_context_limit_scenario_fits_a_designed_agents_larger_output_reserve(
    pg_schema: PgSchema, project: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A designed agent reserves 8,192 output tokens (the template 4,096). The conformance `A4-limit-context` sizes its first
    request to the 64k window WITH that reserve, so the run ends at the context limit with partial text, as for every other agent."""
    import yaml
    _without_secret_variables(monkeypatch)
    _faq_project(project)
    spec = project / "agent.yaml"
    raw = yaml.safe_load(spec.read_text(encoding="utf-8"))
    raw["models"]["main"]["max_output_tokens"] = 8192
    spec.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    code, output = _run_agentogami_test(project, monkeypatch, capfd)
    assert code == 0 and _passed(output, "test_client_assistant_acceptance[A4-limit-context]"), output
