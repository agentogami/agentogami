"""04.32: cold retrieval conformance and real CLI publication of fresh cards."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentogami.hosts.cli import main

REPO = Path(__file__).resolve().parents[2]


def _retrieval_project(tmp_path, capsys, adapter) -> Path:
    project = tmp_path / "retrieval-client"
    assert main(["new", "retrieval-client", "--dir", str(project)]) == 0
    capsys.readouterr()
    spec_path = project / "agent.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    spec["capabilities"] = {"retrieval": {"index": "manuals"}}
    spec_path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8", newline="")
    if adapter == "fake":
        (project / "conftest.py").write_text(
            'pytest_plugins = ("agentogami.testing.fakes.capability_catalog",)\n', encoding="utf-8", newline="",
        )
    else:
        deploy_path = project / "deploy" / "dev.yaml"
        deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
        deploy["capabilities"] = {"retrieval": {"indexes": {"manuals": {
            "scheme": "https", "host": "declared.client.test", "credential": {"secret": "declared-client-key"},
        }}}}
        deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8", newline="")
    assert not (project / "capability-cards.json").exists(), "the child must produce fresh evidence"
    return project


def _retrieval_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith("AGENTOGAMI_SECRET_") or name == "PYTEST_ADDOPTS":
            environment.pop(name)
    environment.update(PYTHONPATH=str(REPO), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return environment


@pytest.mark.slow
@pytest.mark.postgres
def test_agentogami_cli_runs_retrieval_isolation_and_publishes_fresh_cards(pg_schema, tmp_path, capsys) -> None:
    """One complete CLI gate on the shipped adapter; no required case is replaced."""
    project = _retrieval_project(tmp_path, capsys, "http")
    # NET-NEW: this single full CLI acceptance runs 41 checks (120s in the
    # retained isolate). Allow loaded CI imports/work, bounded separately from
    # production response deadlines; adapter-specific checks below are focused.
    result = _run_retrieval_child(
        [sys.executable, "-B", "-c", "from agentogami.hosts.cli import main; raise SystemExit(main(['test']))"],
        project, timeout=300,
    )
    print(result.stdout)  # -rP retains the actual child PASSED lines in evidence.
    assert result.returncode == 0, result.stdout
    assert re.search(r"test_capability_conformance\[retrieval\] PASSED", result.stdout), result.stdout
    assert not re.search(r"\b(?:failed|skipped|xfailed|deselected)\b", result.stdout), result.stdout
    # Preserve the mandatory assistant promise of this actual CLI run explicitly.
    from agentogami.testing.conformance.test_runs import SCENARIOS
    for scenario in SCENARIOS:
        assert f"test_client_assistant_acceptance[{scenario}] PASSED" in result.stdout, result.stdout
    _assert_retrieval_cards(project / "capability-cards.json", "http")


@pytest.mark.slow
@pytest.mark.postgres
@pytest.mark.parametrize("adapter", ["fake", "http"])
def test_retrieval_adapters_produce_isolated_fresh_cards_in_independent_processes(
    pg_schema, tmp_path, capsys, adapter,
) -> None:
    """Actual generated client, composition, guarded bodies and cards per adapter.

    This is a focused capability check, not a partial `agentogami test` run. The
    real CLI above retains its entire mandatory assistant/composition gate.
    """
    project = _retrieval_project(tmp_path, capsys, adapter)
    script = '''
import hashlib
import json
import sys
from pathlib import Path
import agentogami
assert Path(agentogami.__file__).resolve().parents[1] == Path(sys.argv[2]).resolve()
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.testing.conformance import composition
from agentogami.testing.conformance.capabilities import check_capability_conformance
from agentogami.testing.conformance.cards import render_cards
from agentogami.testing.db import isolated_schema, read_test_database_url
helpers = ("agentogami.hosts.client", "agentogami.testing.conformance.composition",
           "agentogami.testing.conformance.capabilities", "agentogami.testing.conformance.cards")
origins = {name: Path(sys.modules[name].__file__).resolve() for name in helpers}
assert all(path.is_relative_to(Path(sys.argv[2]).resolve()) for path in origins.values())
print("FOCUSED_ORIGINS " + json.dumps({name: {"path": str(path),
      "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for name, path in origins.items()}), flush=True)
if sys.argv[1] == "fake":
    from agentogami.testing.fakes.capability_catalog import CATALOG
    composition.CATALOG = CATALOG
put_client_on_path(Path.cwd())
client = load_client(Path.cwd(), "dev")
card = Path("capability-cards.json")
assert not card.exists(), "focused child must mint its own evidence"
with isolated_schema(read_test_database_url()) as schema:
    composition.migrate(schema)
    with composition.assembled(client, schema) as made:
        proof = check_capability_conformance(made, schema, "retrieval")
        assert proof.run_id and proof.requests > 1
        card.write_text(render_cards(made, [proof]), encoding="utf-8", newline="\\n")
print("focused retrieval conformance PASSED: " + sys.argv[1])
'''
    # Reuse the original adapter-process ceiling; do not run unrelated assistant
    # cases for each adapter. The cold provenance children have their own bound.
    result = _run_retrieval_child([sys.executable, "-B", "-c", script, adapter, str(REPO)], project, timeout=180)
    print(result.stdout)
    assert result.returncode == 0, result.stdout
    assert f"focused retrieval conformance PASSED: {adapter}" in result.stdout
    _assert_retrieval_cards(project / "capability-cards.json", adapter)


def _run_retrieval_child(command, project, *, timeout):
    # Keep captured phase/test output on timeout; the original Windows traceback
    # only showed the pipe-reader join and hid the child's last completed case.
    try:
        return subprocess.run(command, cwd=project, env=_retrieval_environment(),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"retrieval child exceeded {timeout}s\n{error.stdout!r}")


def _assert_retrieval_cards(card, adapter) -> None:
    assert card.is_file(), "successful child did not publish cards"
    document = json.loads(card.read_text(encoding="utf-8"))
    [proof] = document["capability_conformance"]
    assert proof["capability"] == "retrieval" and proof["scope"] == "capability"
    assert set(proof["body_tools"]) == {"search_knowledge", "fetch_passage"}
    assert "tenant isolation" in proof["checks"] and "spill" not in proof["checks"]
    cards = [entry for entry in document["cards"] if entry.get("capability") == "retrieval" and entry["kind"] == "tool"]
    assert {entry["name"] for entry in cards} == {"search_knowledge", "fetch_passage"}
    assert all(entry["body_executed"] is True for entry in cards)
    if adapter == "http":
        [connector] = [entry for entry in document["cards"] if entry["kind"] == "connector"]
        assert connector["source"]["host"] == "declared.client.test"
        assert connector["source"]["secret_refs"] == ["declared-client-key"]
        assert all(entry["source"]["secret_refs"] == ["declared-client-key"] for entry in cards)
        assert all(entry["connectors"] == [connector["name"]] for entry in cards)
        assert proof["transport"] == "offline fake HTTP server"
        assert connector["conformance"] == [] and "live endpoint" in " ".join(connector["unverified"])
        assert "retrieval-fixture-key" not in card.read_text(encoding="utf-8")
    print("Fresh retrieval cards: both guarded tool bodies executed; tenant isolation proof recorded.")


@pytest.mark.parametrize("defect", ["path", "identity"])
def test_http_retrieval_worker_fixture_checks_shipped_path_and_original_object(monkeypatch, defect) -> None:
    from importlib import import_module
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    from agentogami.testing.fakes.capability_catalog import reviewed_fixture_entries
    from agentogami.testing.fakes.capability_conformance import HTTP_RETRIEVAL_FIXTURE

    catalog = dict(CATALOG)
    assert HTTP_RETRIEVAL_FIXTURE[0] is import_module("agentogami.capabilities.retrieval.descriptor").descriptor
    if defect == "path":
        catalog["retrieval"] = "unreviewed.module:descriptor"
    else:
        module = import_module("agentogami.capabilities.retrieval.descriptor")
        monkeypatch.setattr(module, "descriptor", RetrievalDescriptor())
    with pytest.raises(AssertionError, match="descriptor path differs|belongs to another descriptor"):
        reviewed_fixture_entries(catalog, ["retrieval"])


@pytest.mark.parametrize("entry", ["worker", "conformance", "conformance-path"])
def test_http_retrieval_cold_import_rejects_replaced_export(entry) -> None:
    """Replacement before fixture import cannot become its own provenance proof."""
    script = '''
import faulthandler
import importlib
import sys
import time
from types import SimpleNamespace
started = time.monotonic()
# Diagnose a slow cold import before the test's process deadline, including on CI.
faulthandler.dump_traceback_later(30)
print("cold retrieval: importing descriptor", flush=True)
module = importlib.import_module("agentogami.capabilities.retrieval.descriptor")
assert "agentogami.testing.fakes.capability_conformance" not in sys.modules
from agentogami.testing.fakes.retrieval import KeywordRetriever
if sys.argv[1] != "conformance-path":
    module.descriptor = module.RetrievalDescriptor(retrievers={"manuals": KeywordRetriever()})
from agentogami.capabilities.catalog import CATALOG
if sys.argv[1] == "conformance-path":
    CATALOG = {"retrieval": "agentogami.capabilities.retrieval.descriptor:_SHIPPED_DESCRIPTOR"}
print("cold retrieval: checking " + sys.argv[1], flush=True)
try:
    if sys.argv[1] == "worker":
        from agentogami.testing.fakes.capability_catalog import reviewed_fixture_entries
        reviewed_fixture_entries(CATALOG, ["retrieval"])
    else:
        from agentogami.testing.conformance.capabilities import check_capability_conformance
        composition = SimpleNamespace(client=SimpleNamespace(spec=SimpleNamespace(capabilities={"retrieval": {"index": "manuals"}})),
                                      composer=SimpleNamespace(_catalog=CATALOG), bindings=(), capability_of={})
        check_capability_conformance(composition, None, "retrieval")
except AssertionError as error:
    assert "belongs to another descriptor" in str(error) or "descriptor path differs" in str(error), str(error)
    print("cold retrieval: rejected " + sys.argv[1] + " in %.2fs" % (time.monotonic() - started), flush=True)
else:
    raise AssertionError("cold replacement acquired shipped descriptor provenance")
faulthandler.cancel_dump_traceback_later()
'''
    try:
        result = subprocess.run([sys.executable, "-B", "-c", script, entry], cwd=REPO,
                                capture_output=True, text=True,
                                # NET-NEW: cold SDK/conformance imports on a loaded runner;
                                # no I/O or model response deadline is changed.
                                timeout=60)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"cold retrieval {entry} exceeded 60s\n{error.stdout!r}\n{error.stderr!r}")
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"cold retrieval: rejected {entry}" in result.stdout
