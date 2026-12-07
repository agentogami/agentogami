"""T02.90, loading: `agent.yaml` into `AgentSpec`, `deploy/<env>.yaml` into `DeploySpec`, and the spec
hash (compose-context.md section 5 row 02.90; gateway-budget.md section 4, provider config Q1; design
section 12.2 L1166-1225).

- The assist example and its dev deploy file load.
- `instructions` may name a file in the client package (design L1178): it is read relative to the
  spec's folder, and an absolute path, a path that escapes the folder or a missing file is refused.
- The deploy file refuses an unknown key at every level, and the design's later sections
  (`artifacts`, `hosting`, `secrets`) with "not in stage 2". 04.10 validates MCP bindings offline.
  `identity` holds `tokens` since 02.42 part 2
 ; its `oidc_issuer` and `audience` are still refused (tests/hosts/test_api.py).
- The spec hash is sha256 over the canonical JSON of the validated spec, resolved instructions
  included: the same content in another key order is the same hash, an edited prompt file a new one.
- A YAML error or a refusal never echoes the file's text (a secret pasted in the wrong file stays out
  of the error).
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest
import yaml
from compose_harness import AGENT_YAML, DEV_YAML, FAKE_KEY

from agentogami.contracts import AgentSpec, Cost, SecretRef, SpecRejected
from agentogami.kernel.compose import DeploySpec, load_agent_spec, load_deploy, period_allowances, spec_hash


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _example_with(tmp_path: Path, **changes: object) -> Path:
    """The example's agent.yaml, with `changes` to its top-level keys, in `tmp_path`."""
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw.update(changes)
    return _write(tmp_path / "agent.yaml", yaml.safe_dump(raw, sort_keys=False))


def _deploy_with(tmp_path: Path, edit: object) -> Path:
    raw = yaml.safe_load(DEV_YAML.read_text(encoding="utf-8"))
    edit(raw)  # type: ignore[operator]
    return _write(tmp_path / "deploy" / "dev.yaml", yaml.safe_dump(raw, sort_keys=False))


def _refusals(error: pytest.ExceptionInfo[SpecRejected]) -> str:
    return " | ".join(error.value.report["refusals"])  # type: ignore[index]


# --------------------------------------------------------------------------------------------
# agent.yaml
# --------------------------------------------------------------------------------------------


def test_the_assist_example_loads() -> None:
    spec = load_agent_spec(AGENT_YAML)
    assert isinstance(spec, AgentSpec)
    assert (spec.name, spec.version, spec.profile.value) == ("assist-minimal", "0.1.0", "assist")
    assert spec.models["main"].model == "anthropic:claude-sonnet-4-6"
    assert spec.tools.modules == ("tools",)
    assert spec.instructions.startswith("You are a helpful assistant.")


def test_instructions_file_is_read_relative_to_the_spec(tmp_path: Path) -> None:
    _write(tmp_path / "prompts" / "system.md", "You count words.\nCall text.word_count.\n")
    spec = load_agent_spec(_example_with(tmp_path, instructions="prompts/system.md"))
    assert spec.instructions == "You count words.\nCall text.word_count.\n"


@pytest.mark.parametrize(
    "where",
    [
        pytest.param("/etc/system.md", id="posix-absolute"),
        pytest.param("C:/prompts/system.md", id="drive-absolute"),
        pytest.param("../system.md", id="parent"),
        pytest.param("prompts/../../system.md", id="escapes-through-a-folder"),
        pytest.param("prompts\\..\\..\\system.md", id="escapes-with-backslashes"),
        pytest.param("~/system.md", id="home"),
    ],
)
def test_absolute_or_escaping_instructions_path_refused(tmp_path: Path, where: str) -> None:
    folder = tmp_path / "client"
    _write(tmp_path / "system.md", "outside the client package")
    with pytest.raises(SpecRejected) as refused:
        load_agent_spec(_example_with(folder, instructions=where))
    assert "instructions" in _refusals(refused)
    assert "outside the client package" not in str(refused.value)


def test_missing_instructions_file_refused(tmp_path: Path) -> None:
    with pytest.raises(SpecRejected) as refused:
        load_agent_spec(_example_with(tmp_path, instructions="prompts/missing.md"))
    assert "prompts/missing.md" in _refusals(refused)


def test_agent_yaml_must_be_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(SpecRejected) as refused:
        load_agent_spec(_write(tmp_path / "agent.yaml", "- just\n- a list\n"))
    assert "top-level YAML value must be a mapping, got list" in _refusals(refused)


def test_a_yaml_error_names_the_line_and_never_echoes_the_text(tmp_path: Path) -> None:
    path = _write(tmp_path / "agent.yaml", f"name: assist\nkey: [{FAKE_KEY}\n")
    with pytest.raises(SpecRejected) as refused:
        load_agent_spec(path)
    assert re.search(r"line \d+", _refusals(refused))
    assert FAKE_KEY not in str(refused.value)


# --------------------------------------------------------------------------------------------
# The spec hash
# --------------------------------------------------------------------------------------------


def test_spec_hash_is_canonical_and_covers_the_prompt_file(tmp_path: Path) -> None:
    spec = load_agent_spec(AGENT_YAML)
    digest = spec_hash(spec)
    assert re.fullmatch(r"[0-9a-f]{64}", digest)

    # The same content with its keys in another order: the same hash.
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    reordered = _write(tmp_path / "reordered" / "agent.yaml", yaml.safe_dump(dict(reversed(raw.items()))))
    assert spec_hash(load_agent_spec(reordered)) == digest

    # The prompt file's text is the spec's: editing it is a new hash.
    prompt = _write(tmp_path / "file" / "prompts" / "system.md", spec.instructions)
    from_file = _example_with(tmp_path / "file", instructions="prompts/system.md")
    assert spec_hash(load_agent_spec(from_file)) == digest
    prompt.write_bytes(b"You are a terse assistant.")
    assert spec_hash(load_agent_spec(from_file)) != digest


# --------------------------------------------------------------------------------------------
# deploy/<env>.yaml
# --------------------------------------------------------------------------------------------


def test_the_dev_deploy_file_loads() -> None:
    deploy = load_deploy(DEV_YAML)
    assert isinstance(deploy, DeploySpec)
    assert deploy.environment == "dev"
    assert deploy.state.postgres_dsn == SecretRef(secret="assist-minimal/dev/postgres-dsn")
    provider = deploy.providers["anthropic"]
    assert (provider.wire, provider.base_url) == ("anthropic", "https://api.anthropic.com")
    assert provider.api_key == SecretRef(secret="assist-minimal/dev/anthropic")
    model = provider.models["claude-sonnet-4-6"]
    assert (model.window, model.max_output) == (1_000_000, 4096)
    prices = model.prices
    assert (prices.currency, prices.input, prices.output, prices.cache_read, prices.cache_write) == (
        "USD", 400_000, 2_000_000, 40_000, 500_000,  # the write at input x 1.25, the gateway's (cache audit gap 5)
    )
    assert model.price_date == date(2026, 9, 29) and model.price_source


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda raw: raw.update(client="acme"), id="top-level"),
        pytest.param(lambda raw: raw["state"].update(pool=5), id="state"),
        pytest.param(lambda raw: raw["providers"]["anthropic"].update(retries=2), id="provider"),
        pytest.param(lambda raw: raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"].update(tier="x"), id="model"),
        pytest.param(
            lambda raw: raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]["prices"].update(batch=1), id="prices"
        ),
    ],
)
def test_deploy_file_refuses_unknown_keys(tmp_path: Path, edit: object) -> None:
    with pytest.raises(SpecRejected) as refused:
        load_deploy(_deploy_with(tmp_path, edit))
    assert "Extra inputs are not permitted" in _refusals(refused)


@pytest.mark.parametrize("section", ["artifacts", "hosting", "secrets"])
def test_deploy_sections_of_later_stages_refused(tmp_path: Path, section: str) -> None:
    with pytest.raises(SpecRejected) as refused:
        load_deploy(_deploy_with(tmp_path, lambda raw: raw.update({section: {"x": {"secret": "s"}}})))
    assert f"{section}: not in stage 2" in _refusals(refused)


def test_deploy_refusal_never_echoes_a_value(tmp_path: Path) -> None:
    """A key pasted where its reference belongs is refused without its value in the error."""
    path = _deploy_with(tmp_path, lambda raw: raw["providers"]["anthropic"].update(api_key=FAKE_KEY))
    with pytest.raises(SpecRejected) as refused:
        load_deploy(path)
    assert "api_key" in _refusals(refused)
    assert FAKE_KEY not in str(refused.value) and FAKE_KEY not in repr(refused.value.report)


PASSWORD = "planted-pw-0451"


@pytest.mark.parametrize(
    "base_url",
    [
        pytest.param(f"https://u:{PASSWORD}@host", id="userinfo"),
        pytest.param(f"https://h/x?key={PASSWORD}", id="query"),
    ],
)
def test_deploy_base_url_with_a_credential_refused_and_never_echoed(tmp_path: Path, base_url: str) -> None:
    """The deploy file holds no secret but as a `SecretRef`: a user:password or a key in the query
    string of `base_url` is refused, and the error does not carry it."""
    path = _deploy_with(tmp_path, lambda raw: raw["providers"]["anthropic"].update(base_url=base_url))
    with pytest.raises(SpecRejected) as refused:
        load_deploy(path)
    assert "base_url" in _refusals(refused)
    assert PASSWORD not in str(refused.value) and PASSWORD not in repr(refused.value.report)


def test_deploy_base_url_without_a_credential_loads(tmp_path: Path) -> None:
    path = _deploy_with(tmp_path, lambda raw: raw["providers"]["anthropic"].update(base_url="https://api.example.com/v1"))
    assert load_deploy(path).providers["anthropic"].base_url == "https://api.example.com/v1"


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        pytest.param(lambda raw: raw.update(environment="staging"), "environment", id="environment"),
        pytest.param(lambda raw: raw["providers"]["anthropic"].update(wire="gemini"), "wire", id="wire"),
        pytest.param(lambda raw: raw["providers"].update({"bad:name": raw["providers"]["anthropic"]}), "bad:name",
                     id="provider-name-with-a-colon"),
        pytest.param(
            lambda raw: raw["providers"]["anthropic"]["models"]["claude-sonnet-4-6"]["prices"].update(input=0.4),
            "input", id="price-not-an-integer",
        ),
    ],
)
def test_deploy_file_refuses_bad_values(tmp_path: Path, edit: object, says: str) -> None:
    with pytest.raises(SpecRejected) as refused:
        load_deploy(_deploy_with(tmp_path, edit))
    assert says in _refusals(refused)


def test_period_allowances_come_from_the_spec_and_the_deploy_file(tmp_path: Path) -> None:
    """`PeriodAllowances` (02.61): the deployment day from `budget.per_deployment_day`, in micro-units,
    and the principal day from the deploy file's `budget.principal_day`; both off when unset."""
    spec = load_agent_spec(AGENT_YAML)
    deploy = load_deploy(DEV_YAML)
    off = period_allowances(spec, deploy)
    assert (off.deployment_day, off.principal_day) == (None, None)

    budget = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}
    daily = load_agent_spec(_example_with(tmp_path, budget=budget))
    capped = load_deploy(_deploy_with(tmp_path, lambda raw: raw.update(budget={"principal_day": {"amount": 5_000_000, "currency": "USD"}})))
    on = period_allowances(daily, capped)
    assert on.deployment_day == Cost(amount=50_000_000, currency="USD")
    assert on.principal_day == Cost(amount=5_000_000, currency="USD")
