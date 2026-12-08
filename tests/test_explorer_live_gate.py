"""The Ring-4 explorer makes live, paid model calls (its own driver model, and the brain with --live): without
AGENTOGAMI_E2E_LIVE=1 it must exit before any network call, .env read or process start."""
import importlib.util
import socket
import subprocess
from pathlib import Path

import pytest

EXPLORER = Path(__file__).resolve().parents[1] / "tests_e2e" / "agentic" / "explorer.py"


@pytest.fixture
def ex(monkeypatch):
    monkeypatch.delenv("AGENTOGAMI_E2E_LIVE", raising=False)
    monkeypatch.setenv("LEGACY_ANTHROPIC_API_KEY", "acme-test-key-never-real")   # a key is present: only the gate stops it
    spec = importlib.util.spec_from_file_location("ring4_explorer_gate_test", EXPLORER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    touched = []
    monkeypatch.setattr(mod, "load_env", lambda: touched.append("env"))

    def forbid(name):
        def refuse(*args, **kwargs):
            touched.append(name)
            raise AssertionError(f"{name} reached without AGENTOGAMI_E2E_LIVE=1")
        return refuse

    monkeypatch.setattr(socket.socket, "connect", forbid("socket.connect"))
    monkeypatch.setattr(subprocess, "Popen", forbid("Popen"))
    monkeypatch.setattr(mod, "Model", forbid("Model"))
    mod.touched = touched
    return mod


@pytest.mark.parametrize("live", [False, True])
def test_no_live_call_or_process_without_the_flag(ex, live, capsys):
    assert ex.run(1.0, 2, live, False) == 2
    assert "AGENTOGAMI_E2E_LIVE=1" in capsys.readouterr().out
    assert ex.touched == []


def test_the_driver_model_cannot_be_built_without_the_flag(monkeypatch):
    spec = importlib.util.spec_from_file_location("ring4_explorer_gate_test2", EXPLORER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("AGENTOGAMI_E2E_LIVE", raising=False)
    with pytest.raises(RuntimeError, match="AGENTOGAMI_E2E_LIVE=1"):
        mod.Model()


def test_a_value_other_than_one_is_not_the_flag(ex, monkeypatch):
    monkeypatch.setenv("AGENTOGAMI_E2E_LIVE", "true")
    assert ex.run(1.0, 2, False, False) == 2
    assert ex.touched == []
