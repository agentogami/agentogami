"""The appliance's model screen (`hosts/model_portal.py`; Docker feature step 4, F8 and F9): the owner sets a provider
key (sealed, bound to its address, never shown), checks it, and moves a role to another provider and model; the facts
are the pinned price data's or the owner's own, the candidate passes the host's own start checks before anything is
written, and the host then stops for a supervised restart.

The attack cases come from the step's review: a stored key sent to another address (I1), a check that is not the
host's (I2), a provider of the agent's own replaced (I3), facts that are wrong or cannot be filled (I4), and a console
action that would lock the owner out (I6)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from wiring_harness import copy_client, edit_yaml, restored_imports

from agentogami.contracts import PolicySpec, SecretRef
from agentogami.hosts import appliance, model_portal, owner_access
from agentogami.hosts.api import _invalid
from agentogami.hosts.model_portal import PROVIDERS, model_facts, model_router
from agentogami.hosts.owner_access import OwnerAccess, owner_router
from agentogami.hosts.provider_keys import ChainedSecrets, ProviderKeys

HOST = "agent.example:8080"
SAME = {"Origin": f"http://{HOST}"}
PASSPHRASE = "a long owner passphrase"
PLANTED = "sk-ant-planted-key-0123456789abcdef"
LLM = "https://llm.example/v1"
OWN = {"window": 131072, "prices": {"input": "0.5", "output": "1.5"}}


@pytest.fixture(autouse=True)
def cheap(monkeypatch):
    monkeypatch.setattr(owner_access, "SCRYPT_N", 2 ** 12)
    model_portal._RESTART.clear()
    with restored_imports():  # the candidate check imports the client's `tools`: this client's, not an earlier test's
        yield
    model_portal._RESTART.clear()


def open_portal(tmp_path, monkeypatch, caplog, root: Path, environ: dict | None = None):
    from agentogami.adapters.secrets import EnvSecretResolver

    monkeypatch.syspath_prepend(str(root))  # the host puts the client on the path at start (put_client_on_path)
    (tmp_path / "config").mkdir()
    with caplog.at_level(logging.WARNING):
        access = OwnerAccess.open(tmp_path / "owner.json", client_id="c1", policy=PolicySpec())
    code = caplog.text.split("owner setup code: ")[1].split()[0]
    keys = ProviderKeys.open(tmp_path / "provider-keys.json")
    secrets = ChainedSecrets(keys, EnvSecretResolver({}))
    stop = asyncio.Event()
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _invalid)
    app.include_router(owner_router(access))
    app.include_router(model_router(access, keys, secrets, settings=None, client_root=root, env="dev",
                                    overlay_path=tmp_path / "config" / "model-overlay.json", stop=stop,
                                    environ=environ if environ is not None else {}))
    client = TestClient(app, base_url=f"http://{HOST}")
    assert client.post("/api/owner/setup", json={"code": code, "passphrase": PASSPHRASE}, headers=SAME).status_code == 201
    return client, keys, tmp_path, stop


@pytest.fixture
def portal(tmp_path, monkeypatch, caplog):
    return open_portal(tmp_path, monkeypatch, caplog, copy_client(tmp_path))


def overlay_of(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "config" / "model-overlay.json").read_text())


def restarted() -> None:
    """The supervisor started the host again on the new settings (a new process: the flag is clear)."""
    model_portal._RESTART.clear()


def fake_probe(seen: list, sent_as: list | None = None):
    """`sent_as` gets what the live step is sent as (the role's server, thinking level and output limit)."""
    async def probe(wire, base_url, key, *, model=None, live=False, http_client=None, **role):
        from agentogami.kernel.gateway.probe import ProbeStep
        seen.append({"wire": wire, "base_url": base_url, "key": key, "model": model, "live": live})
        if sent_as is not None:
            sent_as.append(role)
        return [ProbeStep("reach", True, "ok"), ProbeStep("key", True, "ok", 200)]
    return probe


def test_the_screen_is_the_owners_alone(portal) -> None:
    client, _, tmp_path, _ = portal
    stranger = TestClient(client.app, base_url=f"http://{HOST}")
    assert stranger.get("/api/owner/models").status_code == 401
    assert stranger.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME).status_code == 401
    assert client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED},
                      headers={"Origin": "https://evil.example"}).status_code == 403
    state = client.get("/api/owner/models").json()
    assert state["roles"] == {"main": "anthropic:claude-sonnet-4-6"} and state["changeable_roles"] == ["main"]
    assert {c["id"] for c in state["catalog"]} == set(PROVIDERS)


def test_a_key_is_sealed_write_only_and_never_shown(portal, caplog) -> None:
    client, keys, tmp_path, _ = portal
    with caplog.at_level(logging.DEBUG):
        assert client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME).status_code == 204
        state = client.get("/api/owner/models")
    assert PLANTED not in state.text and PLANTED not in caplog.text
    assert PLANTED not in (tmp_path / "provider-keys.json").read_text()
    entry = next(c for c in state.json()["catalog"] if c["id"] == "anthropic")
    assert entry["key_set"] is True and entry["key_address"] == "https://api.anthropic.com"
    assert client.put("/api/owner/models/keys/nowhere", json={"key": PLANTED}, headers=SAME).status_code == 404
    assert client.delete("/api/owner/models/keys/anthropic", headers=SAME).status_code == 204
    assert keys.has("anthropic_key") is False


def test_the_check_uses_the_stored_key_at_its_own_address_and_returns_only_steps(portal, monkeypatch) -> None:
    client, _, _, _ = portal
    seen: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe(seen))
    assert client.post("/api/owner/models/test", json={"provider": "anthropic"}, headers=SAME).status_code == 422
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    answer = client.post("/api/owner/models/test", json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
                         headers=SAME)
    assert answer.json() == {"ok": True, "steps": [{"step": "reach", "ok": True, "outcome": "ok", "status": None},
                                                   {"step": "key", "ok": True, "outcome": "ok", "status": 200}]}
    assert seen == [{"wire": "anthropic", "base_url": "https://api.anthropic.com", "key": PLANTED,
                     "model": "claude-sonnet-4-5", "live": False}]
    assert PLANTED not in answer.text


def test_the_check_is_sent_as_the_named_role_with_its_thinking_level_and_output_limit(portal, monkeypatch) -> None:
    """The live check is sent as a run of the role would be: the deployment's thinking level for that role
    (`deploy/<env>.thinking.yaml`) and the role's output limit; with no role, the provider's default and the exports' limit."""
    client, _, tmp_path, _ = portal
    seen: list = []
    sent_as: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe(seen, sent_as))
    root = tmp_path / "client"
    (root / "deploy" / "dev.thinking.yaml").write_text("roles:\n  main: low\n", encoding="utf-8")
    edit_yaml(root / "agent.yaml", lambda spec: spec["models"]["main"].update(max_output_tokens=2048))
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    body = {"provider": "anthropic", "model": "claude-sonnet-5-5", "live": True}
    assert client.post("/api/owner/models/test", json={**body, "role": "main"}, headers=SAME).status_code == 200
    assert client.post("/api/owner/models/test", json=body, headers=SAME).status_code == 200
    assert sent_as == [{"server": "gateway", "thinking": "low", "max_output_tokens": 2048},
                       {"server": "gateway", "thinking": None, "max_output_tokens": model_portal.DEFAULT_MAX_OUTPUT}]
    assert client.post("/api/owner/models/test", json={**body, "role": "nobody"}, headers=SAME).status_code == 404


def test_a_local_ollama_model_is_checked_against_the_screens_window_floor(portal, monkeypatch) -> None:
    """Ollama is sent no window (its OpenAI-compatible endpoint ignores one), so the check reads what Ollama gives the model
    and compares it with the floor every model of this screen has; a model on a gateway is asked for no window."""
    client, _, _, _ = portal
    sent_as: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe([], sent_as))
    assert client.post("/api/owner/models/test", json={"provider": "local", "model": "qwen3-14b"}, headers=SAME).status_code == 200
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    assert client.post("/api/owner/models/test", json={"provider": "anthropic", "model": "claude-sonnet-4-5"}, headers=SAME).status_code == 200
    assert [(row["server"], row.get("window")) for row in sent_as] == [("ollama", model_portal.MINIMUM_CONTEXT_LENGTH), ("gateway", None)]


def test_a_stored_key_is_never_sent_to_another_address(portal, monkeypatch) -> None:
    """Review I1: an owner session (stolen or borrowed) names its own address to read a stored key back, by the check
    or by serving a role there. A provider's own address cannot be changed, and a compatible server's key goes only to
    the address it was set for."""
    client, _, tmp_path, _ = portal
    seen: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe(seen))
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    evil = "https://attacker.example"
    for body in ({"provider": "anthropic", "base_url": evil}, {"provider": "anthropic", "base_url": evil + "/v1"}):
        assert client.post("/api/owner/models/test", json=body, headers=SAME).status_code == 422
    assert client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED, "base_url": evil},
                      headers=SAME).status_code == 422
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5",
                                                            "base_url": evil}, headers=SAME).status_code == 422
    assert client.put("/api/owner/models/keys/compatible", json={"key": "sk-compatible-0123"}, headers=SAME).status_code == 422
    assert client.put("/api/owner/models/keys/compatible", json={"key": "sk-compatible-0123", "base_url": LLM},
                      headers=SAME).status_code == 204
    assert client.post("/api/owner/models/test", json={"provider": "compatible", "base_url": evil},
                       headers=SAME).status_code == 422
    assert client.put("/api/owner/models/roles/main", json={"provider": "compatible", "model": "m", "base_url": evil,
                                                            **OWN}, headers=SAME).status_code == 422
    assert seen == [] and not (tmp_path / "config" / "model-overlay.json").exists()
    # a key the owner pastes may go anywhere: they typed it
    assert client.post("/api/owner/models/test", json={"provider": "compatible", "base_url": evil,
                                                       "key": "sk-pasted-0123456"}, headers=SAME).status_code == 200
    assert client.post("/api/owner/models/test", json={"provider": "compatible", "base_url": LLM},
                       headers=SAME).status_code == 200
    assert [call["key"] for call in seen] == ["sk-pasted-0123456", "sk-compatible-0123"]


def test_a_role_change_is_checked_written_whole_and_restarts_the_host(portal) -> None:
    client, _, tmp_path, _ = portal
    overlay = tmp_path / "config" / "model-overlay.json"
    body = {"provider": "anthropic", "model": "claude-sonnet-4-5"}
    assert client.put("/api/owner/models/roles/main", json=body, headers=SAME).status_code == 422  # no key yet
    assert not overlay.exists() and not model_portal.restart_requested()
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    answer = client.put("/api/owner/models/roles/main", json=body, headers=SAME)
    assert answer.status_code == 202 and answer.json()["restarting"] is True and answer.json()["tested_with_agent"] is False
    written = overlay_of(tmp_path)
    assert written["roles"] == {"main": "owner-anthropic:claude-sonnet-4-5"}
    provider = written["providers"]["owner-anthropic"]
    assert provider["base_url"] == "https://api.anthropic.com" and provider["api_key"] == {"secret": "anthropic_key"}
    facts = provider["models"]["claude-sonnet-4-5"]
    assert facts["prices"]["input"] == 6_000_000  # the highest tier, never less
    assert facts["window"] == 200_000  # the price data's 1M is a beta the gateway never asks for (review I4)
    assert facts["max_output"] == 1000  # the role's own max_output_tokens (review I4)
    assert PLANTED not in overlay.read_text()
    assert model_portal.restart_requested()
    # one change per start: another waits for the restart
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 409
    restarted()
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    previous = json.loads((tmp_path / "config" / "model-overlay.previous.json").read_text())
    assert previous["roles"] == {"main": "owner-anthropic:claude-sonnet-4-5"}  # the supervisor's way back


def test_a_summarizer_on_the_mains_model_moves_with_it_and_one_the_owner_set_stays(tmp_path, monkeypatch, caplog) -> None:
    """W11a: a designed agent carries a `summarizer` role on its own model (compaction). When the owner moves
    `main` to a model they have a key for, the summaries follow (or the host would still want the first provider's key); a
    summarizer set apart from `main` is the owner's own and stays. The summarizer's 10,000-token request is capped by the
    row the screen fills in (the check the host runs on the candidate accepts it)."""
    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda raw: raw["models"].update(summarizer={**raw["models"]["main"], "max_output_tokens": 10_000}))
    client, _, tmp_path, _ = open_portal(tmp_path, monkeypatch, caplog, root)
    assert client.get("/api/owner/models").json()["changeable_roles"] == ["main", "summarizer"]
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    assert overlay_of(tmp_path)["roles"] == {"main": "owner-anthropic:claude-haiku-4-5",
                                             "summarizer": "owner-anthropic:claude-haiku-4-5"}
    restarted()
    assert client.put("/api/owner/models/roles/summarizer", json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
                      headers=SAME).status_code == 202
    restarted()
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
                      headers=SAME).status_code == 202
    assert overlay_of(tmp_path)["roles"]["summarizer"] == "owner-anthropic:claude-sonnet-4-5", "the owner's own stays"


def test_the_agents_own_providers_are_never_replaced(portal) -> None:
    """Review I3: the screen's provider ids are names the agent's deploy file may use too (`anthropic` here, with
    another address, key and models). The screen serves its own, `owner-anthropic`, and the agent's stays as shipped."""
    client, _, tmp_path, _ = portal
    bundle = yaml.safe_load((tmp_path / "client" / "deploy" / "dev.yaml").read_text())
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    spec, deploy = {"models": {"main": {"model": "x"}}}, yaml.safe_load((tmp_path / "client" / "deploy" / "dev.yaml").read_text())
    appliance.apply_model_overlay(spec, deploy, overlay_of(tmp_path))  # what the next start serves
    assert deploy["providers"]["anthropic"] == bundle["providers"]["anthropic"]
    assert set(deploy["providers"]) == {*bundle["providers"], "owner-anthropic"}


def test_a_role_moved_on_leaves_no_unused_provider_and_its_key_can_go(portal) -> None:
    """Review I6: a key a served provider sends cannot be removed (the next start would refuse); once no role uses it,
    the provider leaves the overlay and the key can be removed."""
    client, _, tmp_path, _ = portal
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    client.put("/api/owner/models/keys/compatible", json={"key": "sk-compatible-0123", "base_url": LLM}, headers=SAME)
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    assert client.delete("/api/owner/models/keys/anthropic", headers=SAME).status_code == 409
    restarted()
    assert client.put("/api/owner/models/roles/main", json={"provider": "compatible", "model": "m", "base_url": LLM,
                                                            **OWN}, headers=SAME).status_code == 202
    assert set(overlay_of(tmp_path)["providers"]) == {"owner-compatible"}
    assert client.delete("/api/owner/models/keys/compatible", headers=SAME).status_code == 409
    assert client.delete("/api/owner/models/keys/anthropic", headers=SAME).status_code == 204


@pytest.mark.parametrize(("role", "body", "status"), [
    ("main", {"provider": "anthropic", "model": "claude-made-up-9"}, 422),          # no price data: never invented
    ("main", {"provider": "anthropic", "model": "claude-sonnet-4-5-typo"}, 422),    # a prefix is another model (I4)
    ("main", {"provider": "compatible", "model": "llama-3"}, 422),                    # no address, no numbers
    ("main", {"provider": "compatible", "model": "m", "base_url": LLM, "window": 32768,
              "prices": {"input": "0", "output": "0"}}, 422),                         # under the window floor (minor)
    ("embedding", {"provider": "openai", "model": "text-embedding-3-small"}, 404),     # this agent has none
    ("nothing", {"provider": "anthropic", "model": "claude-sonnet-4-5"}, 404),
    ("main", {"provider": "nowhere", "model": "x"}, 404),
])
def test_a_role_change_that_cannot_be_served_writes_nothing(portal, role, body, status) -> None:
    client, _, tmp_path, _ = portal
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    client.put("/api/owner/models/keys/compatible", json={"key": "sk-compatible-0123", "base_url": LLM}, headers=SAME)
    assert client.put(f"/api/owner/models/roles/{role}", json=body, headers=SAME).status_code == status
    assert not (tmp_path / "config" / "model-overlay.json").exists() and not model_portal.restart_requested()


def test_a_local_model_takes_the_owners_numbers_and_needs_no_key(portal) -> None:
    client, keys, tmp_path, _ = portal
    answer = client.put("/api/owner/models/roles/main", headers=SAME, json={"provider": "local", "model": "llama3.1",
                                                                            **OWN})
    assert answer.status_code == 202, answer.text
    provider = overlay_of(tmp_path)["providers"]["owner-local"]
    assert provider["server"] == "ollama" and provider["models"]["llama3.1"]["price_source"].startswith("entered by")
    # The host resolves every provider's key at start, and the OpenAI client needs one: a keyless server gets Hermes's
    # placeholder (hermes-agent tui_gateway/server.py:_probe_credentials, `no-key-required`), which Ollama ignores.
    assert asyncio.run(keys.resolve(SecretRef(secret="local_key"))).reveal() == "no-key-required"
    assert keys.address("local_key") == "http://host.docker.internal:11434/v1"


def test_a_key_the_owner_set_for_a_local_server_is_kept_and_checked_with(portal, monkeypatch) -> None:
    client, keys, _, _ = portal
    seen: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe(seen))
    client.put("/api/owner/models/keys/local", json={"key": "a-proxy-token-1234"}, headers=SAME)
    assert client.post("/api/owner/models/test", json={"provider": "local"}, headers=SAME).status_code == 200
    assert seen[-1]["key"] == "a-proxy-token-1234"  # review, minor: the check used no key before
    assert client.put("/api/owner/models/roles/main", headers=SAME, json={"provider": "local", "model": "llama3.1",
                                                                          **OWN}).status_code == 202
    assert asyncio.run(keys.resolve(SecretRef(secret="local_key"))).reveal() == "a-proxy-token-1234"
    # the token for that address is never sent to another one: a check elsewhere goes without it
    assert client.post("/api/owner/models/test", json={"provider": "local", "base_url": "http://10.0.0.9:11434/v1"},
                       headers=SAME).status_code == 200
    assert seen[-1]["key"] is None


def test_the_placeholder_is_not_sealed_when_the_check_refuses(portal, monkeypatch) -> None:
    from agentogami.contracts import SpecRejected

    client, keys, _, _ = portal

    def refuse(*args):
        raise SpecRejected({"refusals": [{"rule": "x", "message": "no"}]})

    monkeypatch.setattr(model_portal, "check_candidate", refuse)
    assert client.put("/api/owner/models/roles/main", headers=SAME, json={"provider": "local", "model": "llama3.1",
                                                                          **OWN}).status_code == 422
    assert keys.has("local_key") is False


@pytest.mark.parametrize("pasted", ["sk-ant-​planted-0123456789", "sk-ant-planted\n0123456789", "sk-ant planted 0123",
                                    "sk-ant-plаnted-0123456789"])
def test_a_key_with_a_character_no_header_can_carry_is_refused_and_never_echoed(portal, pasted) -> None:
    """Hermes `hermes_cli/config.py:_check_non_ascii_credential`: a key pasted from a PDF or a rich-text editor carries
    look-alike or invisible characters, and an HTTP header holds plain ASCII alone. Refused (Hermes strips them and
    warns; a silently changed key is a wrong key), and the answer never echoes it."""
    client, keys, _, _ = portal
    answer = client.put("/api/owner/models/keys/anthropic", json={"key": pasted}, headers=SAME)
    assert answer.status_code == 422 and pasted not in answer.text and "planted" not in answer.text
    answer = client.post("/api/owner/models/test", json={"provider": "anthropic", "key": pasted}, headers=SAME)
    assert answer.status_code == 422 and "planted" not in answer.text
    assert keys.has("anthropic_key") is False


def test_an_agent_with_pinned_skills_can_change_model(tmp_path, monkeypatch, caplog) -> None:
    """Review I2: the candidate is checked with the host's own start checks (`start_checks.check_start`), which verify
    pinned skills at the client root; plain validation refuses every pinned skill, so such an agent could never move a
    role."""
    from agentogami.kernel.compose.skill_pins import skill_tree_pin

    root = copy_client(tmp_path)
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Use when testing.\n---\nSteps.\n", encoding="utf-8")
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(skills=[{"path": "skills/demo", "hash": skill_tree_pin(skill),
                                                                     "listed": True}]))
    client, _, _, _ = open_portal(tmp_path, monkeypatch, caplog, root)
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    answer = client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                        headers=SAME)
    assert answer.status_code == 202, answer.text


def test_the_candidate_check_is_the_hosts_start_check(portal, monkeypatch) -> None:
    from agentogami.hosts import start_checks

    client, _, _, _ = portal
    seen = []
    monkeypatch.setattr(start_checks, "check_start", lambda settings, client_files, environ, secrets:
                        seen.append((settings, client_files.spec.models["main"].model, environ)))
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    assert seen == [(None, "owner-anthropic:claude-haiku-4-5", None)]


def test_a_change_set_aside_is_shown_and_cleared_by_the_next(portal) -> None:
    client, _, tmp_path, _ = portal
    config = tmp_path / "config"
    (config / "model-overlay.refused.json").write_text(json.dumps({"version": 1, "roles": {"main": "owner-x:y"}}))
    (config / "model-overlay.previous.json").write_text(json.dumps({"version": 1, "roles": {"main": "stale:z"}}))
    assert client.get("/api/owner/models").json()["set_aside"] == {"main": "owner-x:y"}
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)
    assert client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-haiku-4-5"},
                      headers=SAME).status_code == 202
    assert client.get("/api/owner/models").json()["set_aside"] is None
    # no overlay stood before this one, so no older one may come back on a step down (review, minor)
    assert not (config / "model-overlay.previous.json").exists()


def test_the_facts_come_from_the_pinned_price_data() -> None:
    facts = model_facts(PROVIDERS["openai"], "gpt-4o-mini", window=None, prices=None, max_output=4096,
                        today=date(2026, 10, 26))
    assert facts["window"] == 128000 and facts["max_output"] == 4096
    assert facts["prices"] == {"currency": "USD", "input": 150_000, "output": 600_000, "cache_read": 75_000,
                               "cache_write": 150_000}  # no cache-write price: the input price, never cheaper
    assert facts["price_source"].startswith("genai-prices 0.0.71") and facts["price_date"] == "2026-10-26"
    assert model_facts(PROVIDERS["openai"], "gpt-4o-mini", window=100_000, prices=None, max_output=1)["window"] == 100_000
    with pytest.raises(ValueError, match="no price data"):
        model_facts(PROVIDERS["openai"], "gpt-made-up", window=None, prices=None, max_output=1)
    with pytest.raises(ValueError, match="names it claude-sonnet-4-5"):
        model_facts(PROVIDERS["anthropic"], "claude-sonnet-4-5-typo", window=None, prices=None, max_output=1)
    # a priced model the data has no window for takes the owner's (review I4: gemini-2.5-flash and most of OpenRouter)
    with pytest.raises(ValueError, match="no context window"):
        model_facts(PROVIDERS["gemini"], "gemini-2.5-flash", window=None, prices=None, max_output=1)
    assert model_facts(PROVIDERS["gemini"], "gemini-2.5-flash", window=1_000_000, prices=None, max_output=1)["window"] \
        == 1_000_000
    custom = model_facts(PROVIDERS["compatible"], "m", window=65536, max_output=1,
                         prices=model_portal._Prices(input=Decimal("0.5"), output=Decimal("1.5")))
    assert custom["prices"]["input"] == 500_000 and custom["prices"]["output"] == 1_500_000


def test_the_supervisor_applies_the_overlay_the_screen_writes() -> None:
    overlay = {"version": 1, "roles": {"main": "owner-anthropic:claude-sonnet-4-5"},
               "providers": {"owner-anthropic": {"wire": "anthropic", "base_url": "https://api.anthropic.com"}}}
    one, two = ({"models": {"main": {"model": "x:y", "max_output_tokens": 1000}}}, {"providers": {"x": {}}}), \
        ({"models": {"main": {"model": "x:y", "max_output_tokens": 1000}}}, {"providers": {"x": {}}})
    model_portal.apply_overlay(*one, overlay)
    appliance.apply_model_overlay(*two, overlay)
    assert one == two and one[0]["models"]["main"] == {"model": "owner-anthropic:claude-sonnet-4-5",
                                                       "max_output_tokens": 1000}
    assert one[1]["providers"]["x"] == {}
    assert appliance.EXIT_RESTART == model_portal.EXIT_RESTART


def test_a_candidate_the_hosts_checks_refuse_writes_nothing_and_says_why(portal, monkeypatch) -> None:
    from agentogami.contracts import SpecRejected

    client, _, tmp_path, _ = portal
    client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME)

    def refuse(*args):
        raise SpecRejected({"refusals": [{"rule": "window", "message": "the window is below the agent's context"}]})

    monkeypatch.setattr(model_portal, "check_candidate", refuse)
    answer = client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
                        headers=SAME)
    assert answer.status_code == 422 and "the window is below the agent's context" in answer.text
    assert not (tmp_path / "config" / "model-overlay.json").exists() and not model_portal.restart_requested()


def test_the_screen_names_the_agents_own_providers_that_have_no_key_here(tmp_path, monkeypatch, caplog) -> None:
    """The supervisor closes a provider of the agent's own that this appliance holds no key for and names it in
    the host's environment; the screen passes the names on, so the owner reads which provider answers nothing yet."""
    client, *_ = open_portal(tmp_path, monkeypatch, caplog, copy_client(tmp_path),
                             environ={model_portal.KEYLESS_VAR: "openrouter,anthropic"})
    state = client.get("/api/owner/models").json()
    assert state["keyless"] == ["anthropic", "openrouter"]


def test_the_screen_says_nothing_is_closed_when_every_provider_has_its_key(portal) -> None:
    client, *_ = portal
    assert client.get("/api/owner/models").json()["keyless"] == []


def test_a_role_moves_to_the_owners_key_while_the_agents_own_provider_is_closed(tmp_path, monkeypatch, caplog) -> None:
    """Review minor 4: the owner's first action on a keyless appliance. The supervisor closed the agent's own
    provider in this start's copy; the role change is checked with the host's own start checks on that copy and
    written, the screen serves its own `owner-anthropic`, and the agent's provider stays closed and as it was."""
    root = copy_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml",
              lambda deploy: deploy["providers"]["anthropic"].update(base_url=appliance.CLOSED_PROVIDER_URL))
    client, _, tmp_path, _ = open_portal(tmp_path, monkeypatch, caplog, root,
                                         environ={model_portal.KEYLESS_VAR: "anthropic"})
    assert client.put("/api/owner/models/keys/anthropic", json={"key": PLANTED}, headers=SAME).status_code == 204
    answer = client.put("/api/owner/models/roles/main", json={"provider": "anthropic", "model": "claude-sonnet-4-5"},
                        headers=SAME)
    assert answer.status_code == 202
    spec, deploy = {"models": {"main": {"model": "x"}}}, yaml.safe_load((root / "deploy" / "dev.yaml").read_text())
    appliance.apply_model_overlay(spec, deploy, overlay_of(tmp_path))  # what the next start serves
    assert spec["models"]["main"]["model"] == "owner-anthropic:claude-sonnet-4-5"
    assert deploy["providers"]["owner-anthropic"]["base_url"] == "https://api.anthropic.com"
    assert deploy["providers"]["anthropic"]["base_url"] == appliance.CLOSED_PROVIDER_URL


# --- the knowledge search's model ---------------------------------------------------------------------------

EMBEDDING = "openai/text-embedding-3-small"
EMBEDDING_FACTS = {"cache": "auto", "cache_checked": None, "embedding_dimensions_supported": True, "max_output": 1,
                   "price_date": "2026-10-17", "price_source": "OpenRouter list price",
                   "prices": {"cache_read": 0, "cache_write": 0, "currency": "USD", "input": 20000, "output": 0},
                   "reasoning_echo": False, "window": 8191}


def with_embedding(root: Path, route: str = "openrouter", model: str = EMBEDDING) -> Path:
    """The bakery agent's embedding route, on the example client: agentogami's own OpenRouter gateway (named for the
    service, as the platform's deploy file names it), whose key a client's server does not have."""
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["providers"].update({route: {
        "wire": "openai", "base_url": f"https://platform.example/api/{route}/v1",
        "api_key": {"secret": f"{route}_api_key"}, "models": {model: dict(EMBEDDING_FACTS)}}}))
    edit_yaml(root / "agent.yaml", lambda spec: spec["models"].update(embedding={
        "model": f"{route}:{model}", "max_output_tokens": 1}))
    return root


@pytest.mark.parametrize(("body", "why"), [
    ({"provider": "openai", "model": "text-embedding-3-small"}, "the model it uses now"),     # OpenAI's name: another
    ({"provider": "openrouter", "model": "openai/text-embedding-3-large"}, "the model it uses now"),
    ({"provider": "openai", "model": EMBEDDING}, "OpenAI does not call"),                   # review major 1
    ({"provider": "gemini", "model": EMBEDDING}, "Google Gemini does not call"),
    ({"provider": "local", "model": EMBEDDING}, "A local model (Ollama) does not call"),
    ({"provider": "anthropic", "model": EMBEDDING}, "Anthropic (Claude) does not call"),
])
def test_the_knowledge_search_moves_to_no_other_model(tmp_path, monkeypatch, caplog, body, why) -> None:
    """The knowledge store's index records the model by its name and refuses a vector of another, so a
    move to another model would leave the knowledge unreadable; and a provider that does not call the model by that
    name (OpenAI calls it `text-embedding-3-small`) would refuse the load and every search, while the screen said the
    move was done and tested."""
    client, _, tmp_path, _ = open_portal(tmp_path, monkeypatch, caplog, with_embedding(copy_client(tmp_path)))
    for provider in ("openai", "openrouter", "anthropic"):
        client.put(f"/api/owner/models/keys/{provider}", json={"key": f"sk-{provider}-0123456789"}, headers=SAME)
    answer = client.put("/api/owner/models/roles/embedding", json=body, headers=SAME)
    assert answer.status_code == 422 and why in answer.json()["detail"]
    assert not (tmp_path / "config" / "model-overlay.json").exists() and not model_portal.restart_requested()


def test_the_knowledge_search_moves_to_the_same_model_on_the_owners_key(tmp_path, monkeypatch, caplog) -> None:
    """The same model by the same name, on the owner's OpenRouter key, with the facts the agent already has for
    it (never new ones), served as the screen's own provider; the agent's provider stays as shipped."""
    root = with_embedding(copy_client(tmp_path))
    client, _, tmp_path, _ = open_portal(tmp_path, monkeypatch, caplog, root)
    assert "embedding" in client.get("/api/owner/models").json()["changeable_roles"]
    body = {"provider": "openrouter", "model": EMBEDDING}
    assert client.put("/api/owner/models/roles/embedding", json=body, headers=SAME).status_code == 422   # no key yet
    client.put("/api/owner/models/keys/openrouter", json={"key": "sk-or-v1-0123456789"}, headers=SAME)
    answer = client.put("/api/owner/models/roles/embedding", json=body, headers=SAME)
    assert answer.status_code == 202 and answer.json()["tested_with_agent"] is True   # the provider that names it so
    written = overlay_of(tmp_path)
    assert written["roles"] == {"embedding": f"owner-openrouter:{EMBEDDING}"}
    assert written["providers"]["owner-openrouter"] == {"wire": "openai", "base_url": "https://openrouter.ai/api/v1",
                                                        "api_key": {"secret": "openrouter_key"},
                                                        "models": {EMBEDDING: EMBEDDING_FACTS}}
    spec, deploy = yaml.safe_load((root / "agent.yaml").read_text()), yaml.safe_load((root / "deploy" / "dev.yaml").read_text())
    appliance.apply_model_overlay(spec, deploy, written)   # what the next start serves
    assert spec["models"]["embedding"]["model"] == f"owner-openrouter:{EMBEDDING}"
    assert deploy["providers"]["openrouter"]["base_url"] == "https://platform.example/api/openrouter/v1"


def test_a_knowledge_search_already_moved_keeps_its_facts() -> None:
    """After a first move the start's copy serves the screen's provider; a second move takes the same facts from it,
    and the same provider still names the model so."""
    spec = {"models": {"embedding": {"model": f"owner-openrouter:{EMBEDDING}"}}}
    deploy = {"providers": {"owner-openrouter": {"models": {EMBEDDING: dict(EMBEDDING_FACTS)}}}}
    assert model_portal.embedding_facts(spec, deploy, "openrouter", EMBEDDING) == (EMBEDDING_FACTS, True)
    with pytest.raises(ValueError, match="no facts"):
        model_portal.embedding_facts(spec, {"providers": {}}, "openrouter", EMBEDDING)


@pytest.mark.parametrize(("route", "model", "provider", "outcome"), [
    ("openai", "text-embedding-3-small", "openai", True),          # the recheck's minor 1: a plain name, OpenAI's own
    ("openai", "text-embedding-3-small", "openrouter", "OpenRouter does not call"),
    ("openai", "text-embedding-3-small", "compatible", False),
    ("vllm", "BAAI/bge-m3", "openrouter", "OpenRouter does not call"),   # the recheck's minor 2: a slash is no proof
    ("vllm", "BAAI/bge-m3", "openai", "OpenAI does not call"),
    ("vllm", "BAAI/bge-m3", "compatible", False),
])
def test_the_knowledge_search_goes_to_the_service_its_own_route_is(route, model, provider, outcome) -> None:
    """as its recheck amends it: the provider that calls the model by its name is the service the agent's own
    route is (OpenRouter or OpenAI), not a guess from the name's shape; any other route's model goes only to the
    owner's own server, untested."""
    spec = {"models": {"embedding": {"model": f"{route}:{model}"}}}
    deploy = {"providers": {route: {"models": {model: dict(EMBEDDING_FACTS)}}}}
    if isinstance(outcome, str):
        with pytest.raises(ValueError, match=outcome):
            model_portal.embedding_facts(spec, deploy, provider, model)
    else:
        assert model_portal.embedding_facts(spec, deploy, provider, model)[1] is outcome


def test_the_owners_own_server_takes_the_agents_numbers_but_is_not_counted_as_tested(tmp_path, monkeypatch, caplog) -> None:
    """Review minor 2: an OpenAI-compatible server of the owner's own may answer the name with another model,
    so the move is allowed but not called tested, and the copied numbers say whose they are."""
    client, _, tmp_path, _ = open_portal(tmp_path, monkeypatch, caplog, with_embedding(copy_client(tmp_path)))
    client.put("/api/owner/models/keys/compatible", json={"key": "sk-compatible-0123", "base_url": LLM}, headers=SAME)
    answer = client.put("/api/owner/models/roles/embedding", json={"provider": "compatible", "base_url": LLM,
                                                                   "model": EMBEDDING}, headers=SAME)
    assert answer.status_code == 202 and answer.json()["tested_with_agent"] is False
    facts = overlay_of(tmp_path)["providers"]["owner-compatible"]["models"][EMBEDDING]
    assert facts == {**EMBEDDING_FACTS, "price_source": f"the agent's own facts for {EMBEDDING}, copied for the owner's server"}


def test_a_knowledge_search_on_the_owners_server_can_go_back_to_the_route_it_was_shipped_with() -> None:
    """The final look's minor: after a move to the owner's own server, the service still comes from the route
    the agent was shipped with, which stays in the copy, so OpenRouter is still offered, and counted as tested."""
    spec = {"models": {"embedding": {"model": f"owner-compatible:{EMBEDDING}"}}}
    deploy = {"providers": {"openrouter": {"models": {EMBEDDING: dict(EMBEDDING_FACTS)}},
                            "owner-compatible": {"models": {EMBEDDING: dict(EMBEDDING_FACTS)}}}}
    assert model_portal.embedding_facts(spec, deploy, "openrouter", EMBEDDING)[1] is True
    with pytest.raises(ValueError, match="OpenAI does not call"):
        model_portal.embedding_facts(spec, deploy, "openai", EMBEDDING)


def test_a_store_holding_a_previous_key_opens_and_the_screen_reads_its_key(tmp_path, monkeypatch, caplog) -> None:
    """The Operator area keeps a replaced key under `<name>#previous` in the same version-1 file (`ProviderKeys.replace`): the
    appliance's store still opens with one, its screen lists the key in use only, and a check sends that key."""
    root = copy_client(tmp_path)
    store = ProviderKeys.open(tmp_path / "provider-keys.json")
    asyncio.run(store.replace("anthropic_key", "sk-ant-older-planted-key-000011", "https://api.anthropic.com"))
    asyncio.run(store.replace("anthropic_key", PLANTED, "https://api.anthropic.com"))
    assert '"anthropic_key#previous"' in (tmp_path / "provider-keys.json").read_text()
    client, keys, _, _ = open_portal(tmp_path, monkeypatch, caplog, root)
    entry = next(c for c in client.get("/api/owner/models").json()["catalog"] if c["id"] == "anthropic")
    assert entry["key_set"] is True and entry["key_hint"] == PLANTED[-4:]
    seen: list = []
    monkeypatch.setattr("agentogami.kernel.gateway.probe.probe_provider", fake_probe(seen))
    assert client.post("/api/owner/models/test", json={"provider": "anthropic"}, headers=SAME).json()["ok"] is True
    assert [call["key"] for call in seen] == [PLANTED]
