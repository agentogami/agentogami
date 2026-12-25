"""T02.03: `check_spec(draft)`, the brain's dry-run check (work item 02.03; spec 02, T02.03).

`check_spec` is a READ tool of the brain's kernel module (`clients/brain/src/brain/kernel.py`, as a native READ declaration).
Its draft is the BuildSpec as JSON text, parsed as `propose_spec` parses it (`json.loads`, then p9's
`_compiled_part`), compiled with the brain's meta under the name and version `draft` (02.94) and validated (02.91)
against the deploy file of the host serving the brain, read on every call (`AGENTOGAMI_CLIENT_ROOT`, `AGENTOGAMI_ENV`).
Its report is the part of `check --json` about a spec (`ok`, `validation`, `composition`, built by the same code),
with `refusals`, the draft's own findings: it did not parse, compile or fit this build. It writes nothing.

- `test_report_matches_check_json`: for a valid draft and one that compiles but `validate` refuses, the compiled
  AgentSpec is written as a client folder (its `agent.yaml`, the brain's deploy file) and `agentogami check --json` is
  run on it: `check_spec`'s `ok`, `validation` and `composition` equal check's.
- `test_invalid_draft_reports_rejections`: text that is not JSON, a wrong shape, a card declared but not built, a
  grant and a literal secret, a field only the platform sets, and a `validate` refusal: each a finding with
  its rule and message, `ok` false, no raise, and no secret in the report.
- `test_check_spec_writes_nothing` (Postgres): `open_kernel` on an owned ACT client with the brain's module,
  a run whose fake model calls
  `check_spec`: the census shows one READ call and nothing else; no file changes under the client root, the
  workspaces root, the artifacts folder or the temp folder; and no table changes but the run's own.
- `test_check_spec_is_a_read_tool_of_the_brain`: `check --json` on that valid ACT client is clean and its
  composition lists `check_spec` as READ, never asked. The packaged operator's standalone readiness check
  separately refuses its missing trusted execution binding.
- `test_check_spec_reads_the_deploy_per_call`: the client root and `AGENTOGAMI_ENV` change between calls, and each
  call validates against the deploy file they name at that call (a missing one is a `deploy` finding).

No live model and no network: the model is the census transport. The Postgres test takes a schema of its own.
"""

from __future__ import annotations

import dataclasses
import functools
import gc
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"
_HOSTS_TESTS = str(REPO / "tests" / "hosts")  # wiring_harness
if _HOSTS_TESTS not in sys.path:
    sys.path.insert(0, _HOSTS_TESTS)

import httpx  # noqa: E402
import pytest  # noqa: E402
import yaml  # noqa: E402
from pydantic_ai.messages import ToolReturnPart  # noqa: E402
from sqlalchemy import text  # noqa: E402
from wiring_harness import FAKE_KEY, eventually, new_id, principal, settings_for  # noqa: E402

from agentogami.adapters.secrets import EnvSecretResolver  # noqa: E402
from agentogami.api import render_json  # noqa: E402
from agentogami.buildspec_compile import CompileMeta, to_agentspec  # noqa: E402
from agentogami.contracts import RunStatus, ToolBinding  # noqa: E402
from brain import kernel as brain_kernel  # noqa: E402
from brain import draft_check  # noqa: E402
from brain.draft_check import check_draft  # noqa: E402
from agentogami.hosts import wiring  # noqa: E402
from agentogami.hosts.bootstrap import Host, bootstrap  # noqa: E402
from agentogami.hosts.cli import main  # noqa: E402
from agentogami.hosts.client import load_client  # noqa: E402
from agentogami.kernel.dispatch import authorized_action  # noqa: E402
from agentogami.kernel.state.migrate import upgrade  # noqa: E402
from agentogami.testing import brain_history_tools  # noqa: E402
from agentogami.testing.census import ToolCensus, tool_census  # noqa: E402
from agentogami.testing.census.models import CensusTransport, Text, ToolCall  # noqa: E402
from agentogami.testing.db import PgSchema, isolated_schema, run_async  # noqa: E402

postgres = pytest.mark.postgres

# The brain's model and output cap, written out (clients/brain/agent.yaml models.main): a draft compiles with them,
# under the name and version `draft`, and no tool module (the manager's ruling for 02.03).
DRAFT_META = CompileMeta(name="draft", version="draft", model="anthropic:claude-opus-4-6", max_output_tokens=8192)
# A draft `validate` passes on the brain's dev deploy file: no optional card (stage 2 builds none), a prompt, and the
# per-run spend limit requires.
VALID = {"v": 1, "toggles": {}, "system_prompt": "You answer the shop's customer emails.", "dials": {"max_cost_usd": 0.5}}
# The legacy "valid minimal agent" (tools.py:propose_spec): it compiles, and `validate` refuses it, since it has no
# spend limit and no currency.
NO_BUDGET = {"v": 1, "toggles": {}, "system_prompt": "You answer the shop's customer emails."}
# The tripwires below compare the brain's tree before and after a run. A module a run imports for the first time would
# leave its bytecode cache there: that is the interpreter's write, not the run's, so it is switched off for the tests
# that load these helpers, and every other write still trips.
sys.dont_write_bytecode = True
# The variables of the brain's two references (clients/brain/deploy/dev.yaml), written out by hand; fakes.
KEY_VARIABLE = "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"
DSN_VARIABLE = "AGENTOGAMI_SECRET_POSTGRES_DSN"
FAKE_DSN = "postgresql+psycopg://brain:fake-password@127.0.0.1:1/brain"  # never connected to
READ_SCOPE = "tools.read"  # the scope a native READ tool declares
# A literal key planted in a draft: it must be refused, and never shown in the report.
PLANTED_KEY = "sk-ant-api03-plantedQ7w3nZk9fQ2planted5e0a92abcdef"

# The tables a run writes, named from the code: runtime's `start` (`run_requests`, `runs`), `execute` (`run_segments`,
# `messages`, `message_tool_calls`), the events (`outbox_events`, `event_sequences`), and the budget's admission and
# settlement of the run's model requests (`reservations`, `budget_scopes`), with the settled call's daily usage row
# (`usage_daily_rollups`, written by the host's settlement observer, `hosts/usage_ledger.py`). A READ call writes by design only its
# audit, a `tool.audited` row of `outbox_events` (02.71), and a spill when its result is over a tool's limit (an
# `artifacts` row, 02.75). Reports are unbounded; 02.75's spill bounds the model-visible result. This small valid
# draft stays below that spill limit, so `artifacts` must not change in this test.
RUN_TABLES = frozenset(
    {
        "run_requests",
        "runs",
        "run_segments",
        "messages",
        "message_tool_calls",
        "outbox_events",
        "event_sequences",
        "reservations",
        "budget_scopes",
        "usage_daily_rollups",
    }
)


def _check_spec(draft: str) -> dict[str, Any]:
    """What the brain's `check_spec` tool answers for `draft`: the body the model's call runs, its JSON parsed."""
    return json.loads(render_json(check_draft(draft)))


def _serve(monkeypatch: pytest.MonkeyPatch, root: Path, env: str = "dev", client_id: str = "brain-test") -> None:
    """The environment a host serving the client at `root` runs in: what `HostSettings.from_env` reads."""
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", client_id)
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ROOT", str(root))
    monkeypatch.setenv("AGENTOGAMI_ENV", env)


def _fake_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY_VARIABLE, FAKE_KEY)
    monkeypatch.setenv("AGENTOGAMI_SECRET_OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("AGENTOGAMI_SECRET_OPENROUTER_API_KEY", FAKE_KEY)  
    monkeypatch.setenv(DSN_VARIABLE, FAKE_DSN)


def _spec_part(report: dict[str, Any]) -> dict[str, Any]:
    return {key: report[key] for key in ("ok", "validation", "composition")}


@pytest.mark.parametrize(("draft", "expect_ok"), [(VALID, True), (NO_BUDGET, False)], ids=["valid", "refused-by-validate"])
def test_report_matches_check_json(
    draft: dict[str, Any],
    expect_ok: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The spec's gate: "its report matches `check --json` for the same spec". Precautions: the folder `check` reads
    is the compiled AgentSpec as a client's `agent.yaml` beside the brain's own deploy file, checked by the CLI from
    its root (02.46's path: the loaders, validate, the composition report), with the two references set to fakes so
    only the spec decides check's `ok`; the meta is written out here, not taken from the module; the two reports
    are compared whole, as JSON, for a draft that passes (a composition report to compare) and one `validate`
    refuses (no composition report in either)."""
    spec, _ = to_agentspec(draft, DRAFT_META)
    folder = tmp_path / "draft-client"
    (folder / "deploy").mkdir(parents=True)
    (folder / "agent.yaml").write_text(yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False), encoding="utf-8")
    shutil.copyfile(BRAIN / "deploy" / "dev.yaml", folder / "deploy" / "dev.yaml")
    monkeypatch.chdir(folder)
    _fake_secrets(monkeypatch)
    _serve(monkeypatch, BRAIN)

    code = main(["check", "--json"])
    checked = json.loads(capsys.readouterr().out)
    ours = _check_spec(json.dumps(draft))

    assert (code, checked["ok"]) == ((0, True) if expect_ok else (1, False))
    assert checked["file_refusals"] == [] and checked["client"]["problems"] == []
    assert _spec_part(ours) == _spec_part(checked)
    assert ours["refusals"] == []
    if expect_ok:
        assert ours["composition"]["profile"] == "assist" and ours["composition"]["tools"] == []
    else:
        assert [refusal["rule"] for refusal in ours["validation"]["refusals"]] == ["spend", "spend"]
        assert ours["composition"] is None


def _draft(**more: Any) -> str:
    return json.dumps({**VALID, **more})


@pytest.mark.parametrize(
    ("draft", "rule", "says"),
    [
        ('{"v": 1, "toggles": {', "parse", "not valid JSON"),
        ("9" * 4301, "parse", "ValueError"),
        ("[" * 100_000 + "]" * 100_000, "parse", "nested too deeply"),
        ("[1, 2]", "compile", "a BuildSpec is a JSON object"),
        (_draft(toggles=["rag_quality"]), "compile", "ValueError"),
        (_draft(v=2), "compile", "unsupported BuildSpec version"),
        (_draft(toggles={"perception_grounding": True}), "compile", "declared but not built"),
        (_draft(profile="act"), "compile", "cannot grant a profile"),
        (_draft(rag={"api_key": PLANTED_KEY}), "compile", "rag.api_key: names a secret"),
        (_draft(dials={PLANTED_KEY: {"trusted": True}}), "compile", "<redacted key>"),
        (_draft(registered_tools=[{"name": "research_read", "version": 1}]), "compile", "no approved module"),
        (_draft(store_path="brain.jsonl"), "design", "'store_path' is set by the platform"),
        (_draft(toggles={"skills": True}), "design", "skills is not usable in this build"),
        (json.dumps(NO_BUDGET), "spend", "needs a finite per-run spend limit ("),
    ],
    ids=[
        "not-json",
        "integer-over-parser-limit",
        "nested-too-deeply",
        "not-an-object",
        "toggles-not-an-object",
        "wrong-version",
        "card-not-built",
        "grant",
        "literal-secret",
        "literal-key-on-grant-path",
        "tool-not-in-the-meta",
        "platform-field",
        "card-not-usable",
        "refused-by-validate",
    ],
)
def test_invalid_draft_reports_rejections(draft: str, rule: str, says: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Errors are results (tools.py:propose_spec L578-588: the brain's only self-repair channel): each refusal is a
    finding the model reads, with its rule, a message naming what is wrong and a hint, `ok` false and no composition
    report, never a raise. Precautions: text nested deeper than the interpreter's stack makes `json.loads` raise a
    `RecursionError`, which is a parse finding; a shape the compiler does not read (`toggles` a list) raises a
    `ValueError` inside it, which is a finding named by its type only (Hermes doctor_plugin L393-394; check.py and
    compose name an error's type, never its text); 's grant and literal key are refused and the key is nowhere
    in the report; a field only the platform sets and a card this build cannot use, which `_compiled_part` leaves
    out of the compile, are refused (`_design_refusal`), never dropped silently; a draft that compiles is still
    validated, so every problem shows in one report; a draft that only `validate` refuses has no finding of its own,
    and `validate`'s refusals are the report's."""
    _serve(monkeypatch, BRAIN)

    raw = render_json(check_draft(draft))
    assert PLANTED_KEY not in raw and "plantedQ7w3n" not in raw
    report = json.loads(raw)

    validation = report["validation"]
    findings = report["refusals"] + ([] if validation is None else validation["refusals"])
    assert report["ok"] is False
    assert {finding["rule"] for finding in findings} == {rule}
    assert any(says in finding["message"] for finding in findings), findings
    assert all(finding["hint"] for finding in findings)
    assert report["composition"] is None
    assert (validation is not None) == (rule in ("design", "spend"))


def test_check_spec_refuses_draft_meta_with_tool_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """A metadata regression fails closed before design checks can reach legacy build() and temporary writes."""
    from brain import draft_check

    _serve(monkeypatch, BRAIN)
    meta = dataclasses.replace(DRAFT_META, tool_modules={("research_read", 1): "brain.kernel"})
    monkeypatch.setattr(draft_check, "draft_meta", lambda _client: meta)
    report = _check_spec(json.dumps(VALID))
    assert report["ok"] is False and report["validation"] is None
    assert [finding["rule"] for finding in report["refusals"]] == ["compile"]
    assert "AssertionError" in report["refusals"][0]["message"]


def test_check_spec_hint_lists_only_usable_toggle_cards() -> None:
    """The retry hint excludes cards p9 refuses and perception_grounding, which is unbuilt."""
    report = _check_spec("{")
    hint = report["refusals"][0]["hint"]
    assert hint.split("; legal toggle cards: ")[1] == (
        "external_memory, inwindow_memory, planning_tools, rag_quality, subagents"
    )


def test_draft_gate_uses_actual_client_main_model_and_matches_cli(tmp_path, monkeypatch, capsys):
    """M-5: the configured main role, including a different provider and cap, is the
    compiler's authority. Both gates use the same deployment; check_spec reads the
    client once, resolves no secret and never consults the brain's fixture meta."""
    from brain import draft_check
    configured = tmp_path / "configured-brain"
    shutil.copytree(BRAIN, configured)
    agent_path, deploy_path = configured / "agent.yaml", configured / "deploy" / "dev.yaml"
    agent, deploy = yaml.safe_load(agent_path.read_text()), yaml.safe_load(deploy_path.read_text())
    agent["models"]["main"] = {"model": "configured:chosen-model", "max_output_tokens": 2048}
    provider = deploy["providers"].pop("anthropic")
    row = provider["models"].pop("claude-opus-4-6")
    provider["models"] = {"chosen-model": row}
    deploy["providers"] = {"configured": provider}
    deploy.pop("roles", None)   # Its judge names the provider this draft deployment no longer has
    agent_path.write_text(yaml.safe_dump(agent, sort_keys=False), encoding="utf-8")
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    meta = CompileMeta(name="draft", version="draft", model="configured:chosen-model", max_output_tokens=2048)
    spec, _ = to_agentspec(VALID, meta)
    checked = tmp_path / "checked-draft"
    (checked / "deploy").mkdir(parents=True)
    (checked / "agent.yaml").write_text(yaml.safe_dump(spec.model_dump(mode="json")), encoding="utf-8")
    shutil.copyfile(deploy_path, checked / "deploy" / "dev.yaml")
    monkeypatch.chdir(checked)
    _fake_secrets(monkeypatch)
    assert main(["check", "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    _serve(monkeypatch, configured)
    loaded = []
    real_load = draft_check.load_client
    def load(*args):
        loaded.append(args)
        return real_load(*args)
    monkeypatch.setattr(draft_check, "load_client", load)
    async def no_secret(*args):
        pytest.fail("draft check resolved a secret")
    monkeypatch.setattr(EnvSecretResolver, "resolve", no_secret)
    ours = _check_spec(json.dumps(VALID))
    assert ours["ok"] is True, ours
    assert _spec_part(ours) == _spec_part(cli)
    assert len(loaded) == 1


@pytest.mark.parametrize("missing", ["main", "provider", "model"])
def test_missing_main_model_is_sanitized_platform_configuration(tmp_path, monkeypatch, missing):
    configured = tmp_path / "private-configured-brain"
    shutil.copytree(BRAIN, configured)
    path = configured / "agent.yaml"
    agent = yaml.safe_load(path.read_text())
    if missing == "main":
        agent["models"]["helper"] = agent["models"].pop("main")
    else:
        agent["models"]["main"]["model"] = (
            "private-provider:private-model" if missing == "provider" else "anthropic:private-model")
    path.write_text(yaml.safe_dump(agent), encoding="utf-8")
    _serve(monkeypatch, configured)
    raw = render_json(check_draft(json.dumps(VALID)))
    report = json.loads(raw)
    assert report["ok"] is False and report["validation"] is None
    assert [r["rule"] for r in report["refusals"]] == ["deploy"]
    assert "platform's setup" in report["refusals"][0]["hint"]
    assert "main" in report["refusals"][0]["message"]
    assert str(configured) not in raw and "private-model" not in raw and "private-provider" not in raw


@pytest.mark.parametrize("draft,rule", [("{", "parse"), ("[]", "compile")])
def test_bad_json_and_non_object_draft_do_not_require_host_configuration(monkeypatch, draft, rule):
    _serve(monkeypatch, Path("missing-private-platform-root"))
    report = _check_spec(draft)
    assert [r["rule"] for r in report["refusals"]] == [rule]
    assert report["validation"] is None


@pytest.mark.parametrize("host", ["absent", "broken"])
@pytest.mark.parametrize(
    "draft,says",
    [
        (_draft(v=2), "unsupported BuildSpec version"),
        (_draft(toggles=["rag_quality"]), "ValueError"),
        (_draft(profile="act"), "cannot grant a profile"),
        (_draft(v=PLANTED_KEY, profile="act"), "references only"),
    ],
    ids=["wrong-version", "malformed-toggles", "profile-grant", "literal-before-grant-and-version"],
)
def test_malformed_object_draft_refuses_before_host_loading(monkeypatch, host, draft, says):
    """M-5: compiler input/policy refusals precede absent/broken host config;
    literal-secret detection still precedes any refusal that might echo input."""
    from brain import draft_check

    _serve(monkeypatch, Path("missing-private-platform-root"))
    if host == "absent":
        monkeypatch.delenv("AGENTOGAMI_CLIENT_ID")
    loads = []
    real_load = draft_check.load_client

    def load(*args):
        loads.append(args)
        return real_load(*args)

    monkeypatch.setattr(draft_check, "load_client", load)
    report = _check_spec(draft)
    assert [r["rule"] for r in report["refusals"]] == ["compile"]
    assert says in report["refusals"][0]["message"]
    assert report["validation"] is None and report["composition"] is None
    assert loads == []
    assert PLANTED_KEY not in json.dumps(report)


def _act_brain_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A valid standalone ACT client for the brain READ tripwires."""
    import check_golden_writer as check_writer
    folder = check_writer.copy_example(tmp_path / "act-brain-client")
    path = folder / "agent.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw.update(profile="act", tools={"modules": ["brain.kernel"]})
    # The one tool that asks needs a reviewer rule that excludes the requester.
    raw["policy"] = {"approvals": {"brain.build_agent": {"reviewers": {"role": "supervisor", "not_requester": True}}}}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv(check_writer.KEY_VARIABLE, check_writer.PLANTED_KEY)
    monkeypatch.setenv(check_writer.DSN_VARIABLE, check_writer.PLANTED_DSN)
    return folder


def test_check_spec_is_a_read_tool_of_the_brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             capsys: pytest.CaptureFixture[str]) -> None:
    """A READ tool is never asked; the brain's
    composition retains the READ tools beside 's governed writes. Precautions: `check --json` reads an
    owned ACT client using the actual brain tool module through the normal loader and validator. Packaged
    operator readiness has its own fail-closed guard below; no execution binding is fabricated here.
    This is the only no-Postgres guard of the READ class."""
    import check_golden_writer as check_writer
    folder = _act_brain_client(tmp_path, monkeypatch)
    monkeypatch.chdir(folder)
    before = _tree(folder)

    code = main(["check", "--json"])
    printed = capsys.readouterr().out
    report = json.loads(printed)

    assert (code, report["ok"]) == (0, True), printed
    assert report["validation"]["refusals"] == [] and report["client"]["problems"] == []
    assert report["composition"]["profile"] == "act"
    tools = [(tool["name"], tool["effect"], tool["approval"]) for tool in report["composition"]["tools"]]
    from clients.brain.host_states import with_p13_tools, without_p12_tools
    assert without_p12_tools(tools, key=lambda tool: tool[0]) == [(name, "read", "never") for name in (
        "research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
    )] + [(name, "write_idempotent", "never") for name in (
        "record_needs", "update_lessons", "update_knowledge_map", "update_project", "record_connection_need",
    )] + [("test_connection", "read", "never"), ("introspect_database", "read", "never"),
        ("try_named_query", "read", "never"), ("try_connector_read", "read", "never"),   # RF-18: the dry runs
        ("propose_spec", "write_idempotent", "never"), ("propose_agent_ops", "write_idempotent", "never"),
            ("get_page_selection", "read", "never"), ("suggest_pages", "read", "never"), ("propose_connector", "write_idempotent", "never"),
            ("propose_domain_tool", "write_idempotent", "never"),
            ("brain.build_agent", "write_reconcilable", "always"),
        ("search_sessions", "read", "never"), ("improvement_step", "read", "never"), ("ask_critic", "read", "never"),
        ("record_weekly_check", "write_idempotent", "never"), ("get_sample_world", "read", "never"),
        ("propose_named_query", "write_idempotent", "never"),
        # BF.2 (brain-first-studio §3.2): the home reads
        ("list_my_agents", "read", "never"), ("read_inbox_summary", "read", "never"), ("read_agent_quality", "read", "never"),
        ("offer_actions", "read", "never")] + with_p13_tools([("update_checklist", "read", "never"), ("find_connection", "read", "never")])   
    assert _tree_changes(before, _tree(folder)) == []
    assert all(value not in printed for value in check_writer.PLANTED)


def test_packaged_operator_offline_check_reports_missing_trusted_execution_binding(monkeypatch, capsys):
    """A standalone check cannot claim the packaged operator's host is ready."""
    monkeypatch.chdir(BRAIN)
    _fake_secrets(monkeypatch)
    before = _tree(BRAIN)

    code = main(["check", "--json"])
    printed = capsys.readouterr().out
    report = json.loads(printed)

    assert (code, report["ok"]) == (1, False), printed
    assert report["validation"]["profile"] == "operator"
    assert report["validation"]["refusals"] == [{
        "rule": "act-requirement", "where": "profile.requires.execution-backend",
        "message": "profile requires a trusted host binding for execution-backend",
        "hint": "use the kernel host with its PostgreSQL, approval, recovery scanner and operator services",
    }]
    assert report["file_refusals"] == [] and report["client"]["problems"] == []
    assert report["composition"] is None
    assert _tree_changes(before, _tree(BRAIN)) == []
    assert FAKE_KEY not in printed and FAKE_DSN not in printed


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_check_spec_reports_unexpected_deploy_failure_type_only(
    error_type: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host path lookup failure is a deploy finding; its path and other error text stay on the server."""
    _serve(monkeypatch, BRAIN)
    monkeypatch.delenv("AGENTOGAMI_CLIENT_ROOT")  # force the host's Path.cwd fallback

    def failed_cwd(*args: Any, **kwargs: Any) -> Path:
        raise error_type("private/server/path/" + PLANTED_KEY)

    with monkeypatch.context() as paths:
        paths.setattr(Path, "cwd", failed_cwd)
        raw = render_json(check_draft(json.dumps(VALID)))
    report = json.loads(raw)
    assert report["ok"] is False and report["validation"] is None
    assert [finding["rule"] for finding in report["refusals"]] == ["deploy"]
    assert error_type.__name__ in report["refusals"][0]["message"]
    assert "private/server/path" not in raw and PLANTED_KEY not in raw


def test_check_spec_reads_the_deploy_per_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deploy file is the host's, read on every call, never at import (kernel.py:platform_dir; Hermes
    hermes_constants.py:get_hermes_home L111-120, and the import-time snapshot of tests/conformance/
    test_profile_write_tripwire.py L18-19, #89625). Precautions: the module is imported and the tool called once
    before either variable changes; the environment, then the client root, change between calls; each report shows
    the deploy named at its call (its `environment`, a `max-output` refusal from the second root's smaller model
    row, and a `deploy` finding, not a raise, for an environment with no file in that root)."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        shutil.copytree(BRAIN, root)
        # Production's models file names the real prod.yaml's api.openai.com rows; the prod deployments below are dev's
        # file (or none), so the copy goes with the file it belongs to
        (root / "deploy" / "prod.models.yaml").unlink()
    # This root deliberately has no production deployment; the packaged brain
    # now ships one under so copying it would erase the missing-file attack.
    (second / "deploy" / "prod.yaml").unlink()
    dev = (BRAIN / "deploy" / "dev.yaml").read_text(encoding="utf-8")
    assert "\nenvironment: dev\n" in dev and "max_output: 64000" in dev     # The opus row; the brain's own role is 32000 since round 17
    (first / "deploy" / "prod.yaml").write_text(dev.replace("\nenvironment: dev\n", "\nenvironment: prod\n"), encoding="utf-8")
    (second / "deploy" / "dev.yaml").write_text(dev.replace("max_output: 64000", "max_output: 4096"), encoding="utf-8")
    draft = json.dumps(VALID)

    _serve(monkeypatch, first, "dev")
    on_dev = _check_spec(draft)
    _serve(monkeypatch, first, "prod")
    on_prod = _check_spec(draft)
    _serve(monkeypatch, second, "dev")
    on_second = _check_spec(draft)
    _serve(monkeypatch, second, "prod")
    on_missing = _check_spec(draft)

    assert (on_dev["ok"], on_dev["validation"]["environment"]) == (True, "dev")
    assert on_prod["validation"]["environment"] == "prod"
    assert on_second["validation"]["environment"] == "dev"
    assert [refusal["rule"] for refusal in on_second["validation"]["refusals"]] == ["max-output"]
    assert (on_missing["ok"], on_missing["validation"]) == (False, None)
    assert [(finding["rule"], finding["where"]) for finding in on_missing["refusals"]] == [("deploy", "deploy/prod.yaml")]
    assert str(tmp_path) not in on_missing["refusals"][0]["message"]  # the server's folders stay on the server
    assert on_second["ok"] is False


# --------------------------------------------------------------------------------------------
# Through the kernel (Postgres)
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def check_spec_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this module's Postgres test, migrated to head."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


def _tree(root: Path) -> dict[str, tuple[str, int | None, int | None]]:
    """Every path under `root` (none when it does not exist), with its kind, modification time and size."""
    # Ported from hermes-agent@0a374d167 tests/conformance/test_profile_write_tripwire.py:ProfileTripwire._snapshot
    # (L68-87), with changes: any root, and no subtree left out (every write under it is a fault here).
    snapshot: dict[str, tuple[str, int | None, int | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        folder = Path(dirpath)
        for name in dirnames:
            snapshot[str((folder / name).relative_to(root))] = ("dir", None, None)
        for name in filenames:
            stat = (folder / name).stat()
            snapshot[str((folder / name).relative_to(root))] = ("file", stat.st_mtime_ns, stat.st_size)
    return snapshot


def _tree_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    # Ported from hermes-agent@0a374d167 tests/conformance/test_profile_write_tripwire.py:
    # ProfileTripwire.assert_default_untouched (L89-109): created, modified and deleted, each named.
    created = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(path for path in set(after) & set(before) if after[path] != before[path])
    return [f"{kind}: {paths}" for kind, paths in (("created", created), ("modified", modified), ("deleted", deleted)) if paths]


async def _tables(host: Host) -> dict[str, dict[str, dict[str, Any]]]:
    """Every row of every table of the schema, each keyed by its whole content (the tripwire's tree, for tables)."""
    async with host.engine.connect() as connection:
        names = (
            await connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' ORDER BY table_name"
                )
            )
        ).scalars().all()
        snapshot = {}
        for name in names:
            rows = [dict(row._mapping) for row in await connection.execute(text(f'SELECT * FROM "{name}"'))]
            snapshot[name] = {repr(sorted(row.items())): row for row in rows}
    return snapshot


def _changed_rows(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Each table whose rows differ, with the rows only one snapshot has (a changed row is in both lists)."""
    changed = {}
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, {}), after.get(name, {})
        rows = [old[key] for key in set(old) - set(new)] + [new[key] for key in set(new) - set(old)]
        if rows or (name in before) != (name in after):
            changed[name] = rows
    return changed


def _marking_its_runs(check_spec: ToolBinding, census: ToolCensus) -> ToolBinding:
    """`check_spec` whose body first tells `census` it ran, with the action dispatch authorized for the call: the
    connector boundary, which dispatch cannot see."""
    body = check_spec.fn

    @functools.wraps(body)
    async def marked(action: Any, ctx: Any) -> Any:
        census.ran(check_spec.spec.name, authorized_action())
        return await body(action, ctx)

    return check_spec.model_copy(update={"fn": marked})


async def _all_exported(host: Host) -> bool:
    async with host.engine.connect() as connection:
        left = await connection.execute(text("SELECT count(*) FROM outbox_events WHERE exported_at IS NULL"))
        return left.scalar_one() == 0


@postgres
def test_check_spec_writes_nothing(check_spec_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The spec's gate: "the census shows no write". Precautions: the real host on an owned valid ACT client (`bootstrap`,
    `open_kernel`, `start`, `claim`, `execute`) with the census transport as the model, which calls `check_spec` on a
    draft; dispatch's census (`ToolCensus`, given to the composer `open_kernel` builds, and told by the tool's body
    when it runs, the connector boundary) joined with what the run stored (`tool_census`, 02.76): one connector
    invocation, allowed, with its READ audit, and no mismatch; the model is sent the report. Then two tripwires
    (Hermes `ProfileTripwire`, adapted): the files under the client root, the workspaces root (`WORKSPACES_DIR`,
    where `propose_spec` writes its draft), the artifacts folder and the temp folder are unchanged; every table is
    snapshotted whole before and after the run, with the relay drained each time: a changed table is one of the
    run's own and each changed row with a `run_id` is this run's."""
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    client_root = _act_brain_client(tmp_path, monkeypatch)
    settings = settings_for(check_spec_db, tmp_path, client_root)
    _serve(monkeypatch, client_root, client_id=settings.client_id)
    monkeypatch.setenv("WORKSPACES_DIR", str(workspaces))
    census = ToolCensus()
    monkeypatch.setattr(wiring, "Composer", functools.partial(wiring.Composer, observer=census))
    # Explicit standalone conversation-fold composition (native READ) retains this original
    # file/table tripwire. Packaged native authority/reload is exercised by
    # hosts/test_packaged_brain_mounting.py through its authenticated workspace.
    monkeypatch.setattr(brain_kernel, "check_spec", _marking_its_runs(brain_history_tools.check_spec, census))
    model = CensusTransport("anthropic", [ToolCall("check_spec", {"draft": json.dumps(VALID)}), Text("The draft passes.")])
    who = principal(settings.client_id, READ_SCOPE)
    import check_golden_writer as check_writer
    secrets = EnvSecretResolver({check_writer.KEY_VARIABLE: FAKE_KEY, check_writer.DSN_VARIABLE: FAKE_DSN})
    roots = (client_root, workspaces, settings.artifacts_dir, Path(tempfile.gettempdir()))

    async def scenario() -> tuple[Any, ...]:
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with wiring.open_kernel(host, load_client(client_root, "dev"), http_client=http) as kernel:
                await eventually(lambda: _all_exported(host), "the events before the run to be relayed")
                gc.collect()   # an earlier test's garbage removes its temporary folder now, not between the two looks
                trees, tables = [_tree(root) for root in roots], await _tables(host)
                run_id = await kernel.runtime.start(who, new_id("session"), "check my draft", new_id("request"))
                [lease] = await kernel.runtime.claim(new_id("worker"), 1)
                assert lease.run_id == run_id
                await kernel.runtime.execute(lease)
                result = await kernel.runtime.result(run_id, who)
                await eventually(lambda: _all_exported(host), "the run's events to be relayed")
                trees_after, tables_after = [_tree(root) for root in roots], await _tables(host)
                view = await tool_census(host.units, lease.scope, run_id, census)
        return run_id, result, view, trees, trees_after, tables, tables_after

    run_id, result, view, trees, trees_after, tables, tables_after = run_async(scenario())

    assert result.status is RunStatus.COMPLETED
    # The census: one READ call, allowed, audited, run once on its own token; nothing else.
    assert [invocation.tool for invocation in view.connector_invocations] == ["check_spec"]
    assert view.decision("check_spec") == "allow"
    assert [record.audit.tool for record in view.records.values()] == ["check_spec"]
    assert view.mismatches() == []
    [returned] = [
        part.content for message in view.messages for part in message.parts if isinstance(part, ToolReturnPart)
    ]
    assert json.loads(returned)["ok"] is True
    # No file written under any of the four roots, including the tool's temp directory.
    for root, before, after in zip(roots, trees, trees_after):
        assert _tree_changes(before, after) == [], root
    # No table changed but the run's own, and no row but this run's.
    changed = _changed_rows(tables, tables_after)
    assert set(changed) <= RUN_TABLES, sorted(set(changed) - RUN_TABLES)
    assert {"runs", "messages", "outbox_events"} <= set(changed)
    assert {"spec_snapshots", "policy_revisions", "artifacts"} <= set(tables) - set(changed)
    strays = [(name, row) for name, rows in changed.items() for row in rows if "run_id" in row and row["run_id"] != run_id]
    assert strays == []
