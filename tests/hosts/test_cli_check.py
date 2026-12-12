"""T02.46, `agentogami check [--env] [--json]` (work item 02.46; runtime-hosts.md section 2 row 02.46 and the
clause of row 02.49 "`check` reports an unresolvable reference without printing any value"; section 6
T02.45-T02.48; design section 4.5 L353, section 12.2 L1212-1223, the CLI table L1265 and section 12.7 L1324).

The command runs from a client's folder. It loads `agent.yaml` and `deploy/<env>.yaml` through compose's own
loaders, then reports: the files that did not load or disagree with `--env`, compose's validate report, the
composition report (profile, tools, approvals, limits, spend, what is unverified), the client import rules
(`scan_client`) and whether each secret reference of the deploy file resolves, by name and status only. No
database, no network, no model call: these tests need none, and the console script is not installed in the venv,
so they call `main(argv)` in-process, from a temporary copy of `examples/assist_minimal`, or from a project
`agentogami new` generated.

Exit 2 is only for "the command could not run": a usage error, or `agent.yaml` / `deploy/<env>.yaml` missing. A
file that exists and does not load is a finding (exit 1), so `check --json` is the headless gate (design L1324).

The golden is written by `check_golden_writer.py` (`--write`, `--check`).
"""

from __future__ import annotations

import json
import logging
import sys
import types
from pathlib import Path

import check_golden_writer as writer
import pytest
import yaml

import agentogami.contracts as product_contracts
import brain.kernel as brain_kernel_module
from agentogami.contracts import SecretRef, SecretResolver
from agentogami.hosts.check import check_client
from agentogami.hosts.cli import main

DEPLOY_REFERENCES = ("assist-minimal/dev/postgres-dsn", "assist-minimal/dev/anthropic")

# The variables of the two references in the template's deploy files, written out by hand (the env adapter's rule:
# `AGENTOGAMI_SECRET_` and the name upper-cased), as tests/hosts/test_cli_new.py has them.
TEMPLATE_KEY_VARIABLE = "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY"
TEMPLATE_DSN_VARIABLE = "AGENTOGAMI_SECRET_POSTGRES_DSN"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary copy of the assist example, as the current directory."""
    folder = writer.copy_example(tmp_path / "client")
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def generated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    """A project `agentogami new` made, as the current directory, with the two variables its references name set."""
    folder = tmp_path / "acme-agent"
    assert main(["new", "acme-agent", "--dir", str(folder)]) == 0
    capsys.readouterr()  # what `new` printed is not what the test reads
    monkeypatch.chdir(folder)
    monkeypatch.setenv(TEMPLATE_KEY_VARIABLE, writer.PLANTED_KEY)
    monkeypatch.setenv(TEMPLATE_DSN_VARIABLE, writer.PLANTED_DSN)
    return folder


def _plant_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(writer.DSN_VARIABLE, writer.PLANTED_DSN)
    monkeypatch.setenv(writer.KEY_VARIABLE, writer.PLANTED_KEY)


def test_check_report_golden(client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _plant_both(monkeypatch)

    code = main(["check", "--json"])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert captured.out == writer.GOLDEN.read_text(encoding="utf-8"), f"run `{writer.REGENERATE}`"
    report = json.loads(captured.out)
    assert report["ok"] is True
    assert [s["name"] for s in report["secrets"]] == list(DEPLOY_REFERENCES)
    assert {s["status"] for s in report["secrets"]} == {"resolved"}
    assert not any(planted in captured.out for planted in writer.PLANTED)
    assert writer.check() == [], f"run `{writer.REGENERATE}`"


def test_check_flags_monkeypatch_and_direct_pydantic_ai_import(
    client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_both(monkeypatch)
    (client / "extras.py").write_text(
        "from pydantic_ai import Agent\n"
        "\n"
        "import agentogami.api\n"
        "\n"
        "agentogami.api.tool = None\n"
        "assistant = Agent('test')\n",
        encoding="utf-8",
    )

    code = main(["check", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["ok"] is False
    # Only the scan is unhappy: the spec validates and every reference resolves.
    assert report["validation"]["refusals"] == []
    assert {s["status"] for s in report["secrets"]} == {"resolved"}
    problems = [(p["module"], p["line"], p["why"].split(":")[0]) for p in report["client"]["problems"]]
    assert problems == [
        ("extras", 1, "imports pydantic_ai.Agent"),
        ("extras", 5, "patches agentogami.api.tool"),
    ]

    # The text form lists the same two findings, one line each, then a summary line that says it failed.
    assert main(["check"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert sum("extras:1" in line and "imports pydantic_ai.Agent" in line for line in lines) == 1
    assert sum("extras:5" in line and "patches agentogami.api.tool" in line for line in lines) == 1
    assert lines[-1].startswith("check failed")
    assert "2 client problem" in lines[-1]


def test_check_reports_unresolvable_reference_without_its_value(
    client: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(writer.DSN_VARIABLE, writer.PLANTED_DSN)  # set: resolves, and its value must not show
    monkeypatch.delenv(writer.KEY_VARIABLE, raising=False)  # unset: unresolvable
    caplog.set_level(logging.DEBUG)

    code = main(["check", "--json"])
    json_out = capsys.readouterr()
    text_code = main(["check"])
    text_out = capsys.readouterr()

    assert code == text_code == 1
    report = json.loads(json_out.out)
    assert report["ok"] is False
    by_name = {s["name"]: s for s in report["secrets"]}
    assert by_name["assist-minimal/dev/postgres-dsn"]["status"] == "resolved"
    unresolved = by_name["assist-minimal/dev/anthropic"]
    assert (unresolved["status"], unresolved["kind"]) == ("unresolvable", "not_configured")
    assert unresolved["where"] == "providers.anthropic.api_key"
    # The text names the reference and the variable to set, as findings.
    findings = [line for line in text_out.out.splitlines() if "assist-minimal/dev/anthropic" in line]
    assert len(findings) == 1 and writer.KEY_VARIABLE in findings[0]
    # A secret entry holds a name and a status, never a value, its length or a prefix of it.
    assert set(unresolved) == {"where", "name", "status", "kind", "variable"}
    # The planted value is nowhere: not in either output, not in a log record.
    everything = "\n".join(
        [json_out.out, json_out.err, text_out.out, text_out.err, caplog.text]
        + [f"{record.getMessage()} {record.args!r} {record.exc_text}" for record in caplog.records]
    )
    for fragment in (writer.PLANTED_DSN, "Zk9fQ2", "planted-user", "planted-dsn"):
        assert fragment not in everything


def test_check_contains_a_resolver_that_fails_unexpectedly(client: Path) -> None:
    class Failing:
        async def resolve(self, ref: SecretRef) -> object:
            raise RuntimeError(f"backend said {writer.PLANTED_KEY} for {ref.secret}")

    resolver: SecretResolver = Failing()  # type: ignore[assignment]

    report = check_client(client, "dev", resolver)

    assert report.ok is False
    assert [(s.name, s.status, s.kind) for s in report.secrets] == [
        (name, "unresolvable", "internal") for name in DEPLOY_REFERENCES
    ]
    assert writer.PLANTED_KEY not in report.model_dump_json()


def test_check_leaves_sys_path_and_modules_as_it_found_them(client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _plant_both(monkeypatch)
    stale = types.ModuleType("tools")  # another folder's `tools`, imported earlier in this process
    monkeypatch.setitem(sys.modules, "tools", stale)
    path_before = list(sys.path)

    report = check_client(client, "dev")

    # The client's own `tools` was imported (a stale one declares no tool, which validate would refuse), and
    # the stale one is back.
    assert report.ok
    assert sys.path == path_before
    assert sys.modules["tools"] is stale

    monkeypatch.delitem(sys.modules, "tools")
    assert check_client(client, "dev").ok
    assert "tools" not in sys.modules
    assert sys.path == path_before


def test_check_keeps_the_products_own_modules_when_a_client_lists_one(client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A client whose `tools.modules` names a module of the installed package (the brain's tool module,
    `brain.kernel`, 02.02 part c) is checked with `agentogami` as it is loaded. Precautions: the
    sweep that gives a client's own top-level name a clean import (`tools` above) took the name `agentogami` too,
    and every `agentogami.*` module was imported afresh: the module's tool class was a new class that
    compose's own isinstance test (loaded earlier) did not know, so the tool module "declared no tool" and the
    brain's check failed (the module's `ToolBinding` is now the contracts class compose tests with). Here the activated brain's READ and WRITE tools are found under ACT,
    and the product's modules are the very objects loaded before the check, which is what a re-imported
    `agentogami` would show. The real host's ACT requirements still apply."""
    _plant_both(monkeypatch)
    raw = yaml.safe_load((client / "agent.yaml").read_text(encoding="utf-8"))
    raw["profile"] = "act"
    raw["tools"] = {"modules": ["brain.kernel"]}
    # The one tool that asks has its reviewer rule.
    raw["policy"] = {"approvals": {"brain.build_agent": {"reviewers": {"role": "supervisor", "not_requester": True}}}}
    (client / "agent.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")

    report = check_client(client, "dev")

    assert [refusal.message for refusal in report.validation.refusals] == []
    assert report.ok
    from clients.brain.host_states import with_p13_tools, without_p12_tools
    assert without_p12_tools([(tool.name, tool.effect) for tool in report.composition.tools], key=lambda item: item[0]) == [
        ("research_read", "read"),
        ("check_spec", "read"),
        ("research_search", "read"),
        ("research_compare", "read"),
        ("research_what_is_built", "read"),
        ("record_needs", "write_idempotent"),
        ("update_lessons", "write_idempotent"),
        ("update_knowledge_map", "write_idempotent"),
        ("update_project", "write_idempotent"),   # RF-22
        ("record_connection_need", "write_idempotent"),
        ("test_connection", "read"),
        ("introspect_database", "read"),
        ("try_named_query", "read"),      # RF-18: the dry runs
        ("try_connector_read", "read"),
        ("propose_spec", "write_idempotent"),
        ("propose_agent_ops", "write_idempotent"),  # 05.37/05.38: the designer's typed operations, page picker, connector and domain-tool drafts
        ("get_page_selection", "read"),
        ("suggest_pages", "read"),
        ("propose_connector", "write_idempotent"),
        ("propose_domain_tool", "write_idempotent"),
        ("brain.build_agent", "write_reconcilable"),
        ("search_sessions", "read"),
        # 05.37: the improvement loop (04.99 F6), the sample world and the named-query proposal (04.88)
        ("improvement_step", "read"),
        ("ask_critic", "read"),
        ("record_weekly_check", "write_idempotent"),
        ("get_sample_world", "read"),
        ("propose_named_query", "write_idempotent"),
        # BF.2: the home reads (brain-first-studio §3.2)
        ("list_my_agents", "read"),
        ("read_inbox_summary", "read"),
        ("read_agent_quality", "read"),
        ("offer_actions", "read"),   # The Home hand-off card
    ] + with_p13_tools([("update_checklist", "read"), ("find_connection", "read")])   # The designer's checklist, from p13 on
    assert sys.modules["agentogami.contracts"] is product_contracts
    assert sys.modules["brain.kernel"] is brain_kernel_module


def test_check_reports_schema_invalid_file_as_refusal(
    client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_both(monkeypatch)
    agent_yaml = client / "agent.yaml"
    good_agent = agent_yaml.read_text(encoding="utf-8")

    # A YAML syntax error in agent.yaml: a finding with the loader's line, exit 1, a report on stdout.
    agent_yaml.write_text("name: [unclosed\n", encoding="utf-8")
    code = main(["check", "--json"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["ok"] is False
    assert report["environment"] == "dev"
    [refusal] = report["file_refusals"]
    assert (refusal["rule"], refusal["where"]) == ("load", "agent.yaml")
    assert refusal["message"].startswith("formatting error at line 2")
    # Nothing was validated from a spec that did not load, but the rest is still reported at once.
    assert report["validation"] is None
    assert {secret["status"] for secret in report["secrets"]} == {"resolved"}
    assert report["client"]["problems"] == []

    # The text form: one refusal line, then the summary line that says it failed.
    assert main(["check"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert sum(line.startswith("refused [load] agent.yaml: formatting error at line 2") for line in lines) == 1
    assert lines[-1].startswith("check failed (dev): 1 refusal")

    # A schema-invalid deploy file (a key pasted where its reference belongs): the loader's line names the field
    # and never the value.
    agent_yaml.write_text(good_agent, encoding="utf-8")
    deploy_yaml = client / "deploy" / "dev.yaml"
    deploy_text = deploy_yaml.read_text(encoding="utf-8")
    assert "{ secret: assist-minimal/dev/anthropic }" in deploy_text
    deploy_yaml.write_text(
        deploy_text.replace("{ secret: assist-minimal/dev/anthropic }", writer.PLANTED_KEY), encoding="utf-8"
    )
    code = main(["check", "--json"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["ok"] is False
    [refusal] = report["file_refusals"]
    assert (refusal["rule"], refusal["where"]) == ("load", "deploy/dev.yaml")
    assert refusal["message"].startswith("providers.anthropic.api_key: ")
    assert report["validation"] is None and report["secrets"] == []
    assert main(["check"]) == 1
    text = capsys.readouterr().out
    for fragment in (writer.PLANTED_KEY, "Hq7w3n", "planted-key"):
        assert fragment not in captured.out and fragment not in text

    # Both files broken: both are reported, in one run.
    agent_yaml.write_text("name: [unclosed\n", encoding="utf-8")
    assert main(["check", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [refusal["where"] for refusal in report["file_refusals"]] == ["agent.yaml", "deploy/dev.yaml"]


def test_check_refuses_env_mismatch(generated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A `deploy/prod.yaml` that says `environment: dev` would be validated, and run, under dev's rules.
    prod_yaml = generated / "deploy" / "prod.yaml"
    prod_text = prod_yaml.read_text(encoding="utf-8")
    assert "\nenvironment: prod\n" in prod_text
    prod_yaml.write_text(prod_text.replace("\nenvironment: prod\n", "\nenvironment: dev\n"), encoding="utf-8")

    code = main(["check", "--env", "prod", "--json"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["ok"] is False
    assert report["environment"] == "prod"
    [mismatch] = report["file_refusals"]
    assert (mismatch["rule"], mismatch["where"]) == ("environment", "deploy/prod.yaml")
    assert "environment: dev" in mismatch["message"] and "--env prod" in mismatch["message"]
    # It is the only finding: under dev's rules the file passes, and that is what the mismatch would hide.
    assert report["validation"]["environment"] == "dev"
    assert report["validation"]["refusals"] == []
    # And it keeps the composition report out: what dev's rules would show is not what prod would run with.
    assert report["composition"] is None

    # The text form names both values on one line, and the summary says it failed for --env prod.
    assert main(["check", "--env", "prod"]) == 1
    lines = capsys.readouterr().out.splitlines()
    [finding] = [line for line in lines if line.startswith("refused [environment] deploy/prod.yaml:")]
    assert "environment: dev" in finding and "--env prod" in finding
    assert lines[-1].startswith("check failed (prod): 1 refusal")

    # Fixed, the same file passes: the file's name and its `environment:` agree.
    prod_yaml.write_text(prod_text, encoding="utf-8")
    assert main(["check", "--env", "prod"]) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("check ok (prod)")


def test_check_prints_composition_report(generated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The expected values are the template's own: its agent.yaml (limits, budget), its one READ tool, and the
    # assist profile's defaults for the limits agent.yaml leaves out.
    code = main(["check", "--json"])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    composition = json.loads(captured.out)["composition"]
    assert composition == {
        "profile": "assist",
        "capabilities": [],
        "tools": [
            {
                "name": "text.word_count",
                "version": "1",
                "effect": "read",
                "approval": "never",
                "declares_resource_key": False,
            }
        ],
        "approvals": [],
        "limits": {
            "model_requests": 10,
            "tool_calls": 10,
            "active_time_s": 120.0,
            "deadline_s": 3600,
            "max_policy_denials": 3,
            "max_depth": 0,
        },
        # An amount in the spec's one form (contracts `_one_form`: six decimal places).
        "spend": {"mode": "brake", "currency": "USD", "per_run": "0.500000", "per_deployment_day": "10.000000"},
        "unverified": [],
    }

    # The text form: the same facts, one line each, before the summary line.
    assert main(["check"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "composition: profile assist" in lines
    assert "  tool text.word_count v1: read, approval never, no resource key" in lines
    assert "  limits: model_requests 10, tool_calls 10, active_time_s 120.0, deadline_s 3600, max_policy_denials 3, max_depth 0" in lines
    assert "  spend: brake, per_run 0.50 USD, per_deployment_day 10.00 USD" in lines
    assert "  capabilities: none" in lines and "  approvals: none" in lines and "  unverified: none" in lines
    assert lines[-1].startswith("check ok (dev)")


def test_check_composition_report_lists_verified_act_profile(
    client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_both(monkeypatch)
    agent_yaml = client / "agent.yaml"
    agent_text = agent_yaml.read_text(encoding="utf-8")
    assert "\nprofile: assist\n" in agent_text
    agent_yaml.write_text(agent_text.replace("\nprofile: assist\n", "\nprofile: act\n"), encoding="utf-8")

    code = main(["check", "--json"])

    # The packaged act profile is verified; deployment requirements still run before this report.
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    composition = report["composition"]
    assert composition["profile"] == "act"
    assert composition["unverified"] == []
    assert [warning["rule"] for warning in report["validation"]["warnings"]] == ["mode-principal-budget"]
    assert main(["check"]) == 0
    assert "  unverified: none" in capsys.readouterr().out.splitlines()


def test_check_composition_report_absent_when_a_file_or_the_validation_refuses(
    client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_both(monkeypatch)
    agent_yaml = client / "agent.yaml"
    good_agent = agent_yaml.read_text(encoding="utf-8")

    # A refusal of compose's validate: max_output_tokens over the model's max_output (4096 in the deploy file).
    assert "max_output_tokens: 1000" in good_agent
    agent_yaml.write_text(good_agent.replace("max_output_tokens: 1000", "max_output_tokens: 5000"), encoding="utf-8")
    code = main(["check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert [refusal["rule"] for refusal in report["validation"]["refusals"]] == ["max-output"]
    assert report["composition"] is None
    assert main(["check"]) == 1
    assert "composition" not in capsys.readouterr().out

    # A file that does not load.
    agent_yaml.write_text("name: [unclosed\n", encoding="utf-8")
    code = main(["check", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["composition"] is None


def test_check_exit_two_on_missing_deploy_file(
    client: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_both(monkeypatch)

    code = main(["check", "--env", "prod"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert "deploy/prod.yaml" in lines[0]
    assert "Traceback" not in captured.err


def test_check_exit_two_on_missing_agent_yaml(client: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # (A file that exists and does not load is a finding, exit 1: see test_check_reports_schema_invalid_file_as_refusal.)
    (client / "agent.yaml").unlink()
    assert main(["check", "--json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1 and "agent.yaml" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("argv", [[], ["check", "--env", "../prod"], ["check", "--unknown"], ["frobnicate"]])
def test_check_usage_errors_exit_two(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(("name", "text", "rule", "where", "why"), [
    ("thinking", "roles:\n  main: minimal\n", "thinking", "deploy/dev.thinking.yaml:roles.main", "off, low, medium, high"),
    ("route", "models:\n  nowhere: {claude-sonnet-4-6: anthropic.claude-sonnet-5-5}\n", "route-models",
     "deploy/dev.route.yaml:models.nowhere", "names a provider the deploy file does not have"),
])
def test_check_reads_the_deployments_thinking_and_route_files_with_the_hosts_loaders(
        client: Path, monkeypatch: pytest.MonkeyPatch, name: str, text: str, rule: str, where: str, why: str) -> None:
    """A refused side file stops the host, whose line sends the operator here, so `check`
    reads `deploy/<env>.thinking.yaml` and `deploy/<env>.route.yaml` with the same loaders and reports the same sentence."""
    _plant_both(monkeypatch)
    assert check_client(client, "dev").ok
    (client / "deploy" / f"dev.{name}.yaml").write_text(text, encoding="utf-8")
    report = check_client(client, "dev")
    assert not report.ok
    [found] = [refusal for refusal in report.file_refusals if refusal.rule == rule]
    assert found.where.startswith(where) and why in found.message
