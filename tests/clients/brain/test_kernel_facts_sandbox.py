"""The designer's facts call the code sandbox usable only when this installation has one behind it.

Found on live builds: `research_what_is_built` said `code_mode` was usable by `add_capability code_sandbox` whenever the
capability was in the catalog. On an installation with no code sandbox the build then refused it, and the designer waited for
a sandbox that never came. The fact now follows the same setting the host reads to bind a sandbox
(`agentogami.hosts.code_sandbox.configured_code_sandbox`), so what the designer reads is what the build will do.
"""
from __future__ import annotations

import pytest

from agentogami.hosts.code_sandbox import configured_code_sandbox
from agentogami.hosts.settings import SettingsError
from brain import kernel_facts

SOCKET, CONFIG = "AGENTOGAMI_CODE_SANDBOX_SOCKET", "AGENTOGAMI_CODE_SANDBOX_CONFIG"


@pytest.fixture
def no_sandbox(monkeypatch):
    monkeypatch.delenv(SOCKET, raising=False)
    monkeypatch.delenv(CONFIG, raising=False)


def test_with_no_sandbox_behind_it_the_code_sandbox_is_not_available_and_says_what_can_be_done(no_sandbox):
    item = kernel_facts.current_build()["kernel_availability"]["code_mode"]
    assert item["status"] == "unavailable" and item["capability"] == "code_sandbox", item
    assert "not available on this installation" in item["reason"]
    assert "without" in item["reason"], "the fact says the agent can be planned without it"
    assert "operator" not in item["reason"], "a client has no operator to ask"
    assert "gives an internal staff agent" not in item["reason"], "it no longer reads as an offer the build refuses"


@pytest.mark.parametrize("name", [SOCKET, CONFIG])
def test_with_a_sandbox_configured_the_code_sandbox_is_usable_by_operation(monkeypatch, no_sandbox, name):
    monkeypatch.setenv(name, "/run/sandbox/sandbox.sock" if name == SOCKET else "/etc/sandbox.json")
    item = kernel_facts.current_build()["kernel_availability"]["code_mode"]
    assert item["status"] == "usable" and "add_capability code_sandbox" in item["reason"], item


def test_the_facts_read_the_settings_the_host_binds_its_sandbox_from():
    assert kernel_facts._SANDBOX_SETTINGS == (SOCKET, CONFIG)
    assert configured_code_sandbox({}) is None
    assert configured_code_sandbox({SOCKET: "/run/sandbox/sandbox.sock"}) is not None
    with pytest.raises(SettingsError, match=CONFIG):   # the host reads this one too (and refuses to start on a bad file)
        configured_code_sandbox({CONFIG: "relative.json"})
