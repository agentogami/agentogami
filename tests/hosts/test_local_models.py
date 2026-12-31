"""The no-key start: the whole stack on local models with Ollama (`.env.ollama.example`, `deploy/compose.ollama.yml`, the deploy
preset `presets/ollama`), and the embedding model on another provider than the one agent.yaml names.

Pinned here: the preset names no provider outside the stack, so nothing leaves the machine and no key is needed; the setup step makes
every model name the preset uses; every model gets the window it declares; each key reference reaches both the app and the
Go live deployer; nothing is published on the host; and a served agent joins only the network the model server is on.

Attack-asserting: the deployment's models file cannot put ANOTHER embedding model on the Brain (its knowledge index is pinned to one),
only the same model on another provider."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
import yaml

from agentogami.contracts import SecretRef
from agentogami.adapters.secrets import variable_for
from agentogami.hosts.client import DeployModelsRefused, load_client
from agentogami.hosts.golive_deployer import DeployerConfig
from agentogami.hosts.golive_service import config_doc, provider_refs
from agentogami.hosts.knowledge_wiring import RERANKER_MODEL, RERANKER_URL_VAR, new_index_size
from agentogami.kernel.compose.validation import MINIMUM_CONTEXT_LENGTH, validate

REPO = Path(__file__).resolve().parents[2]
BRAIN = REPO / "clients" / "brain"
PRESETS = BRAIN / "deploy" / "presets"
PRESET = PRESETS / "ollama"
OVERRIDE = REPO / "deploy" / "compose.ollama.yml"
GPU = REPO / "deploy" / "compose.ollama-gpu.yml"
HOST = REPO / "deploy" / "compose.ollama-host.yml"
MIXED = PRESETS / "ollama-mixed"
ENV_FILE = REPO / ".env.ollama.example"


def read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def staged(tmp_path: Path, preset: Path = PRESET) -> Path:
    """The brain client with a preset as its deploy folder, as compose mounts it (`AGENTOGAMI_DEPLOY_DIR`)."""
    root = tmp_path / "brain"
    root.mkdir()
    shutil.copy2(BRAIN / "agent.yaml", root / "agent.yaml")
    shutil.copytree(BRAIN / "skills", root / "skills")
    shutil.copytree(preset, root / "deploy")
    return root


def settings_of(path: Path) -> dict[str, str]:
    """The settings an example `.env` file makes (its comments left out)."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    return dict(line.split("=", 1) for line in lines)


# ---- the embedding model on another provider ----------------------------------------------------------------------------------

def _with_embedding(tmp_path: Path, model: str, *, fallback: str = "") -> Path:
    root = staged(tmp_path, PRESETS / "openrouter")
    models = root / "deploy" / "prod.models.yaml"
    models.write_text(models.read_text(encoding="utf-8") + f"  embedding:\n    model: {model}\n{fallback}", encoding="utf-8")
    return root


def test_the_models_file_moves_the_same_embedding_model_to_another_provider(tmp_path, monkeypatch):
    monkeypatch.chdir(BRAIN)
    spec = load_client(_with_embedding(tmp_path, "local:baai/bge-m3"), "prod").spec
    assert spec.models["embedding"].model == "local:baai/bge-m3" and spec.models["embedding"].max_output_tokens == 1


@pytest.mark.parametrize("model", ["local:nomic-embed-text", "openrouter:openai/text-embedding-3-small", "baai/bge-m3",
                                   "local:evil/baai/bge-m3"])
def test_the_models_file_cannot_change_the_embedding_model_itself(tmp_path, monkeypatch, model):
    monkeypatch.chdir(BRAIN)
    with pytest.raises(DeployModelsRefused) as refused:
        load_client(_with_embedding(tmp_path, model), "prod")
    assert "roles.embedding" in str(refused.value) and "baai/bge-m3" in str(refused.value)


def test_the_embedding_model_takes_no_fallback(tmp_path, monkeypatch):
    monkeypatch.chdir(BRAIN)
    with pytest.raises(DeployModelsRefused, match="roles.embedding"):
        load_client(_with_embedding(tmp_path, "local:baai/bge-m3", fallback="    fallback: [openrouter:baai/bge-m3]\n"), "prod")


# ---- the preset ---------------------------------------------------------------------------------------------------------------

def test_the_preset_composes_and_every_role_runs_inside_the_stack(tmp_path, monkeypatch):
    monkeypatch.chdir(BRAIN)
    client = load_client(staged(tmp_path), "prod")
    named = [entry for role in client.spec.models.values() for entry in (role.model, *role.fallback)]
    assert {"main", "summarizer", "client", "embedding"} <= set(client.spec.models)
    assert {entry.partition(":")[0] for entry in (*named, *client.deploy.roles.values())} == {"local"}
    assert list(client.deploy.providers) == ["local"], "another provider would ask for a key"
    services = read(OVERRIDE)["services"]
    host = re.fullmatch(r"http://([a-z-]+):11434/v1", client.deploy.providers["local"].base_url)
    assert host and host[1] in services
    from agentogami.capabilities.catalog import CATALOG
    refused = [item for item in validate(client.spec, client.deploy, catalog=CATALOG).refusals if "local" in str(item)]
    assert refused == [], "a model of the preset does not fit its role"


def test_every_chat_model_has_the_window_the_setup_step_gives_it_and_costs_nothing():
    rows = read(PRESET / "prod.yaml")["providers"]["local"]["models"]
    script = read(OVERRIDE)["services"]["ollama-models"]["command"][-1]
    given = int(re.search(r"PARAMETER num_ctx (\d+)", script)[1])
    chat = {name: row for name, row in rows.items() if name != "baai/bge-m3"}
    assert chat and all(row["window"] == given >= MINIMUM_CONTEXT_LENGTH for row in chat.values())
    # The Brain starts a conversation at about 32,000 tokens; at 65,536 its fifth turn after a build did not fit (a run with a local model)
    assert given >= 131_072
    for name, row in rows.items():
        assert {value for key, value in row["prices"].items() if key != "currency"} == {0}, name
        assert re.search(rf"(create|cp \S+) {re.escape(name)}\b", script), f"{name}: the setup step makes no model of this name"


def test_knowledge_is_embedded_with_the_model_every_index_of_the_brain_is_pinned_to():
    from agentogami.kernel.compose.deploy import DeployModelSpec
    row = read(PRESET / "prod.yaml")["providers"]["local"]["models"]["baai/bge-m3"]
    assert new_index_size("baai/bge-m3", DeployModelSpec.model_validate(row)) == ("baai/bge-m3", 1024)


def test_the_presets_owner_and_plan_are_the_openrouter_presets():
    ours, theirs = read(PRESET / "prod.yaml"), read(PRESETS / "openrouter" / "prod.yaml")
    assert ours["identity"] == theirs["identity"] and ours["budget"] == theirs["budget"]
    assert read(PRESET / "prod.plans.yaml") == read(PRESETS / "openrouter" / "prod.plans.yaml")


def test_the_mixed_preset_answers_visitors_and_searches_on_this_machine_only(tmp_path, monkeypatch):
    monkeypatch.chdir(BRAIN)
    client = load_client(staged(tmp_path, MIXED), "prod")
    built = [entry for role in ("client", "embedding") for entry in (client.spec.models[role].model, *client.spec.models[role].fallback)]
    assert {entry.partition(":")[0] for entry in built} == {"local"}, "a visitor's words would leave the machine"
    named = [entry for role in client.spec.models.values() for entry in (role.model, *role.fallback)]
    assert {entry.partition(":")[0] for entry in (*named, *client.deploy.roles.values())} == {"local", "openrouter"}
    ours, local, theirs = (read(PRESETS / name / "prod.yaml") for name in ("ollama-mixed", "ollama", "openrouter"))
    assert ours["providers"]["local"] == local["providers"]["local"] and ours["identity"] == theirs["identity"]
    rows, listed = ours["providers"]["openrouter"].pop("models"), theirs["providers"]["openrouter"].pop("models")
    assert ours["providers"]["openrouter"] == theirs["providers"]["openrouter"]
    assert rows == {name: listed[name] for name in rows}, "a price differs from the OpenRouter preset"
    assert read(MIXED / "prod.plans.yaml") == read(PRESETS / "openrouter" / "prod.plans.yaml")


# ---- the compose files and the .env file ----------------------------------------------------------------------------------------

def test_the_override_pins_its_image_publishes_nothing_and_waits_for_the_models():
    services = read(OVERRIDE)["services"]
    for name in ("ollama", "ollama-models"):
        assert re.fullmatch(r"ollama/ollama:\d+\.\d+\.\d+", services[name]["image"]), name
        assert not services[name].get("ports"), f"{name}: only the stack reaches the model server"
    assert services["ollama-models"]["restart"] == "no"
    assert services["app"]["depends_on"]["ollama-models"] == {"condition": "service_completed_successfully"}
    assert "docker.sock" not in OVERRIDE.read_text(encoding="utf-8")


def test_each_key_reference_reaches_the_app_and_the_deployer_with_a_value_that_is_no_missing_key():
    from agentogami.hosts.admin_keys import COMPOSE_PLACEHOLDER
    services = read(OVERRIDE)["services"]
    for secret in provider_refs(read(PRESET / "prod.yaml")).values():
        name = variable_for(SecretRef(secret=secret))
        values = [services[service]["environment"][name] for service in ("app", "golive")]
        assert values[0] == values[1] and COMPOSE_PLACEHOLDER not in values[0]


def test_a_served_agent_joins_the_network_of_the_model_server_and_no_other_part_of_the_stack(tmp_path):
    doc = read(OVERRIDE)
    network = doc["networks"]["models"]["name"]
    assert doc["services"]["golive"]["environment"]["AGENTOGAMI_GOLIVE_NETWORK"] == network
    assert "models" in doc["services"]["ollama"]["networks"]
    base = read(REPO / "docker-compose.yml")["services"]
    assert [name for name, row in {**base, **doc["services"]}.items() if "models" in (row.get("networks") or [])] == ["ollama"]
    config = config_doc({"AGENTOGAMI_GOLIVE_IMAGE": "x", "AGENTOGAMI_GOLIVE_NETWORK": "my-stack_models"},
                        read(PRESET / "prod.yaml"), tmp_path)
    assert DeployerConfig.model_validate(config).network == "my-stack_models"


def test_the_env_file_names_files_that_exist_and_needs_no_key():
    settings = settings_of(ENV_FILE)
    files = settings["COMPOSE_FILE"].split(settings["COMPOSE_PATH_SEPARATOR"])
    assert files == ["docker-compose.yml", str(OVERRIDE.relative_to(REPO))]
    assert (REPO / settings["AGENTOGAMI_DEPLOY_DIR"]).resolve() == PRESET
    assert not [name for name in settings if name.endswith("_API_KEY")]
    gpu = read(GPU)["services"]
    assert list(gpu) == ["ollama"] and gpu["ollama"]["deploy"]["resources"]["reservations"]["devices"][0]["driver"] == "nvidia"


def test_an_ollama_outside_the_stack_takes_the_place_of_the_service_and_nothing_else_changes():
    services = read(HOST)["services"]
    assert list(services) == ["ollama"], "the preset, the setup step and live agents go on using the same name"
    pipe = services["ollama"]
    assert re.fullmatch(r"caddy:\d+\.\d+\.\d+-alpine", pipe["image"]) and not pipe.get("ports")
    assert "http://:11434" in pipe["command"] and "${OLLAMA_SERVER:-host.docker.internal:11434}" in pipe["command"]
    assert "--change-host-header" in pipe["command"], "an Ollama that listens on its own machine only answers 403 without it"
    assert pipe["extra_hosts"] == ["host.docker.internal:host-gateway"]   # Linux has no such name of its own


# ---- vLLM and SGLang ------------------------------------------------------------------------------------------------------------

SERVER = REPO / "deploy" / "compose.model-server.yml"
RETRIEVAL = REPO / "deploy" / "compose.local-retrieval.yml"
RUN_HERE = [REPO / "deploy" / "compose.vllm.yml", REPO / "deploy" / "compose.sglang.yml"]
VLLM = PRESETS / "vllm"


def _argument(command, name):
    words = command if isinstance(command, list) else command.split()
    return words[words.index(name) + 1]


def test_the_vllm_preset_composes_and_every_role_runs_on_the_two_servers_of_its_compose_files(tmp_path, monkeypatch):
    monkeypatch.chdir(BRAIN)
    client = load_client(staged(tmp_path, VLLM), "prod")
    assert {role: client.spec.models[role].model for role in ("main", "summarizer", "client", "embedding")} == {
        "main": "local:local-chat", "summarizer": "local:local-chat", "client": "local:local-chat", "embedding": "retrieval:baai/bge-m3"}
    assert not any(role.fallback for role in client.spec.models.values()) and set(client.deploy.providers) == {"local", "retrieval"}
    assert {name: row.base_url for name, row in client.deploy.providers.items()} == {
        "local": "http://model-server:8000/v1", "retrieval": "http://infinity:7997/v1"}
    assert "model-server" in read(SERVER)["services"] and "infinity" in read(RETRIEVAL)["services"]
    from agentogami.capabilities.catalog import CATALOG
    assert [item for item in validate(client.spec, client.deploy, catalog=CATALOG).refusals if "local" in str(item)] == []
    ours, ollama = read(VLLM / "prod.yaml"), read(PRESET / "prod.yaml")
    assert ours["identity"] == ollama["identity"] and read(VLLM / "prod.plans.yaml") == read(PRESET / "prod.plans.yaml")


@pytest.mark.parametrize("path", RUN_HERE, ids=lambda path: path.stem)
def test_a_server_that_runs_here_takes_the_pipes_place_with_the_name_the_window_and_the_port_of_the_preset(path):
    services = read(path)["services"]
    assert list(services) == ["model-server"]
    server = services["model-server"]
    assert re.fullmatch(r"(vllm/vllm-openai|lmsysorg/sglang):v\d+\.\d+\.\d+", server["image"]) and not server.get("ports")
    row = read(VLLM / "prod.yaml")["providers"]["local"]["models"]["local-chat"]
    assert _argument(server["command"], "--served-model-name") == "local-chat" and _argument(server["command"], "--port") == "8000"
    assert row["window"] == int(_argument(server["command"], "--max-model-len" if "vllm" in path.stem else "--context-length"))
    assert server["deploy"]["resources"]["reservations"]["devices"][0]["driver"] == "nvidia"


def test_the_vllm_env_file_names_files_that_exist_and_needs_no_key():
    settings = settings_of(REPO / ".env.vllm.example")
    files = settings["COMPOSE_FILE"].split(settings["COMPOSE_PATH_SEPARATOR"])
    assert files == ["docker-compose.yml", *(str(path.relative_to(REPO)) for path in (RETRIEVAL, SERVER, RUN_HERE[0]))]
    assert (REPO / settings["AGENTOGAMI_DEPLOY_DIR"]).resolve() == VLLM
    assert not [name for name in settings if name.endswith(("_API_KEY", "_TOKEN")) and name != "STUDIO_ACCESS_TOKEN"]


def test_only_the_model_servers_are_on_the_network_live_agents_join():
    for path in (SERVER, RETRIEVAL):
        doc = read(path)
        on_it = [name for name, row in doc["services"].items() if "models" in (row.get("networks") or [])]
        assert on_it == [name for name in doc["services"] if name not in ("app", "golive")], path.name
    published = read(RETRIEVAL)["services"]["infinity"]["ports"]
    assert published == ["127.0.0.1:${INFINITY_PORT:-7997}:7997"] and not read(SERVER)["services"]["model-server"].get("ports")
    assert read(RETRIEVAL)["services"]["golive"]["environment"]["AGENTOGAMI_GOLIVE_NETWORK"] == read(RETRIEVAL)["networks"]["models"]["name"]
    for secret in provider_refs(read(VLLM / "prod.yaml")).values():
        name = variable_for(SecretRef(secret=secret))
        assert read(SERVER)["services"]["app"]["environment"][name] == read(SERVER)["services"]["golive"]["environment"][name]



def test_a_reranker_named_in_the_env_file_reaches_studio_and_the_live_agents():
    base, shipped = read(REPO / "docker-compose.yml")["services"], read(REPO / "deploy" / "compose.local-reranker.yml")["services"]
    for service in ("app", "golive"):
        assert base[service]["environment"][RERANKER_URL_VAR] == "${" + RERANKER_URL_VAR + ":-}"
        assert shipped[service]["environment"][RERANKER_URL_VAR] == "http://reranker:7997/v1"
    assert _argument(shipped["reranker"]["command"], "--served-model-name") == RERANKER_MODEL


@pytest.mark.parametrize(("path", "service", "card"), [
    (GPU, "ollama", "${MODEL_GPU:-all}"),
    (RUN_HERE[0], "model-server", "${MODEL_GPU:-0}"),
    (RUN_HERE[1], "model-server", "${MODEL_GPU:-0}"),
    (REPO / "deploy" / "compose.local-reranker.yml", "reranker", "${RERANKER_GPU:-0}"),
], ids=lambda value: value.name if isinstance(value, Path) else "")
def test_the_env_file_picks_the_card_a_model_server_takes(path: Path, service: str, card: str) -> None:
    """A second card may be busy with something else, and a chat model that fills one leaves no room for the reranker."""
    [device] = read(path)["services"][service]["deploy"]["resources"]["reservations"]["devices"]
    assert device == {"driver": "nvidia", "device_ids": [card], "capabilities": ["gpu"]}
    assert card[2:].split(":")[0] in (REPO / "docs" / "PROVIDERS.md").read_text()
