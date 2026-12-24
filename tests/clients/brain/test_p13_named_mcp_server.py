"""The Brain connects the MCP server a client names, their own or a public one, with or without a login. A live model refused one:
its texts allowed only a server the client already runs, and sent it to the ready connections first. These tests hold every text the
default prompt's model reads (the core, the tool descriptions, the playbooks, the results) to the wider rule, and p12, the rollback,
to its own words. Offline: no model, no database."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from brain import kernel, prompt, tool_text
from brain.connection_tools import find_connection

BRAIN = Path(__file__).resolve().parents[3] / "clients" / "brain"
LIMITS = ("only when they already run one", "the client already runs", "client's own MCP server", "servers you operate",
          "servers they operate")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _core(version: str) -> str:
    return _flat(prompt.render_static_prompt(prompt_version=version, tools=kernel.prompt_tool_names()))


def _playbook(name: str) -> str:
    return _flat((BRAIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8"))


def _texts() -> dict[str, str]:
    """Every fixed text about connecting a server that the model reads at the default prompt."""
    found = {"core": _core("p13")}
    for name in ("propose_agent_ops", "propose_connector"):
        found[f"tool:{name}"] = _flat({**tool_text.P12_DESCRIPTIONS, **tool_text.P13_DESCRIPTIONS}[name])
    found["tool:find_connection"] = _flat(find_connection.fn.__doc__ or "")
    for name in ("connections", "shaping-the-draft", "p13l/connections", "p13l/shaping-the-draft"):
        found[f"playbook:{name}"] = _playbook(name)
    return found


@pytest.mark.parametrize("where", sorted(_texts()))
def test_no_text_limits_the_client_to_a_server_they_run(where):
    text = _texts()[where]
    for limit in LIMITS:
        assert limit not in text, f"{where} still says {limit!r}"


@pytest.mark.parametrize("where", sorted(set(_texts()) - {"tool:find_connection"}))
def test_each_text_says_a_named_server_is_connected_public_or_not(where):
    text = _texts()[where]
    assert "MCP server the client names" in text or "MCP server they name" in text, where
    assert "public" in text and ("their own or a public one" in text or where == "core"), where


def test_the_core_says_with_or_without_a_login_and_names_the_three_kinds_of_read():
    p13, p12 = _core("p13"), _core("p12")
    for words in ("an MCP server they name (their own or public, with or without a login)",
                  "An agent for customers has three kinds of read: public information the client wants every visitor to get; one "
                  "person's records, tied to the signed-in visitor or a verified lookup; and everything else, for staff only.",
                  "A change asks the client first, unless they said it goes through at once."):
        assert words in p13 and words not in p12, words
    assert "client's own MCP server" in p12, "the rollback keeps its words"
    assert "only when they already run one" in tool_text.P12_DESCRIPTIONS["propose_agent_ops"]


def test_a_named_server_needs_no_look_up_and_a_missing_entry_is_no_limit():
    """The refusal named "the ready-to-use connection catalog": the look-up said nothing when it found nothing."""
    playbook = _playbook("connections")
    assert "An MCP server the client names needs no look-up" in playbook
    assert "this list is no limit" in _flat(find_connection.fn.__doc__ or "")

    def ask(found):
        bound = SimpleNamespace(destination=SimpleNamespace(catalog=SimpleNamespace(find=lambda query: found)))
        action = SimpleNamespace(prepared=SimpleNamespace(model_dump=lambda mode: {"args": {"query": "docs"}}))
        body = find_connection.fn
        while hasattr(body, "__wrapped__"):
            body = body.__wrapped__
        with pytest.MonkeyPatch.context() as patched:
            patched.setitem(body.__globals__, "_bound", lambda ctx: bound)
            return json.dumps(asyncio.run(body(action, None)).model_result)

    assert "no limit" in ask({"count": 3, "found": []}) and "public" in ask({"count": 3, "found": []})
    assert "no limit" not in ask({"count": 3, "found": [{"slug": "one"}]})


def test_nothing_the_default_prompt_reads_names_the_composition_check():
    """There is no such setting on any screen. The two refusals that named it say what the Brain and the client can really do."""
    from agentogami.hosts.brain_named_queries import open_customer_refusal
    for where, text in _texts().items():
        assert "Composition check" not in text, where
    refused = open_customer_refusal(["orders", "all_tables"], free=frozenset({"all_tables"}))["refusals"]
    assert [item["rule"] for item in refused] == ["free-sql-customer-agent", "open-query-customer-agent"]
    for item in refused:
        assert "Composition check" not in item["hint"]
        assert "set_audience internal" in item["hint"] and "in their own words" in item["hint"]
        assert '"Your team"' in item["hint"] and '"Who it serves"' in item["hint"]
