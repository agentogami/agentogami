"""T03.25: production readiness requires the actual generated brain and host."""
import json
from pathlib import Path
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client


@pytest.mark.postgres
def test_brain_production_check_uses_the_generated_act_artifact_and_real_build_metadata(
    brain_api_db, brain_client, tmp_path, monkeypatch, capsys,
):
    root = Path(__file__).resolve().parents[2] / "clients/brain"
    assert (root / "deploy/prod.yaml").is_file(), "brain has no real production deploy file"
    from agentogami.adapters.secrets import variable_for
    from agentogami.contracts import Profile, SecretRef
    from brain.kernel import BRAIN_MAX_COST_USD, brain_agentspec
    from agentogami.hosts.cli import main
    from agentogami.kernel.compose import load_agent_spec
    for name in ("anthropic_api_key", "openai_api_key", "openrouter_api_key", "postgres_dsn", "brain/prod/client_token"):
        monkeypatch.setenv(variable_for(SecretRef(secret=name)), "offline-brain-check-placeholder-value")
    monkeypatch.chdir(root)
    assert main(["check", "--env", "prod", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["environment"] == "prod" and report["ok"] is False
    assert report["validation"]["refusals"] == [{
        "rule": "act-requirement", "where": "profile.requires.execution-backend",
        "message": "profile requires a trusted host binding for execution-backend",
        "hint": "use the kernel host with its PostgreSQL, approval, recovery scanner and operator services",
    }]
    assert report["file_refusals"] == [] and report["client"]["problems"] == []
    assert report["composition"] is None
    actual = load_agent_spec(root / "agent.yaml")
    from brain.kernel import PROMPT_VERSION, playbooks_for
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    pins = {name: skill_tree_pin(root / "skills" / name) for name in playbooks_for(PROMPT_VERSION)}  # the writer's pins (p12's include its own)
    assert actual == brain_agentspec(skill_pins=pins) and actual.profile is Profile.OPERATOR
    assert actual.budget.per_run == BRAIN_MAX_COST_USD

    import httpx
    from wiring_harness import settings_for
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.dispatch import KernelToolCapability
    from agentogami.testing.census.models import CensusTransport
    from agentogami.testing.db import run_async

    settings = settings_for(brain_api_db, tmp_path, root)
    model = CensusTransport("anthropic", [])
    secrets = EnvSecretResolver({variable_for(SecretRef(secret=name)): "offline-brain-check-placeholder-value"
        for name in ("anthropic_api_key", "openai_api_key", "openrouter_api_key", "postgres_dsn", "brain/prod/client_token")})

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, load_client(root, "prod"), http_client=http,
                    products=ProductServices(tmp_path / "workspaces"),
                    _task_sandbox=configured_task_sandbox()) as kernel:
                assembled = await kernel.composer.assemble(kernel.spec_ref)
                [capability] = [cap for cap in assembled.engine.root_capability.capabilities
                    if isinstance(cap, KernelToolCapability)]
                build = capability.registry.resolve("brain.build_agent")
                proposal = capability.registry.resolve("propose_spec")
                assert (build.effect.value, build.approval.kind,
                        getattr(build.resolve_resource, "_agentogami_resource_template")) == (
                    "write_reconcilable", "always", "brain:workspace:{id}")
                assert (proposal.effect.value, proposal.approval.kind) == ("write_idempotent", "never")
                assert kernel.spec_ref.spec_hash == assembled.spec_hash

    run_async(scenario())
    assert model.requests == [], "readiness cannot make a model call"


def test_brain_generated_daily_cap_is_explicit_and_revalidates_finite_money():
    from brain.kernel import BRAIN_MAX_COST_USD, brain_agentspec
    customized = brain_agentspec(deployment_day=2.0)
    assert customized.budget.per_run == BRAIN_MAX_COST_USD
    assert customized.budget.per_deployment_day == 2.0
    for invalid in (-1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            brain_agentspec(deployment_day=invalid)


def test_brain_prod_has_the_owners_two_plans_and_a_deployment_day_that_never_binds_below_them():
    """(8), B1-13: a trial client has USD 2 a day and a paid client USD 50 (`deploy/prod.plans.yaml`); the brain's
    deployment-day cap (one row for every client together) is finite, as production requires, and not below the paid cap, so it
    cannot stop a paid client before that client's own cap. The per-run cap stays USD 5 (a live brain turn reached USD 3.4)."""
    from types import SimpleNamespace

    from agentogami.contracts import Cost
    from agentogami.hosts.plans import load_plans, with_plans
    from agentogami.kernel.compose import load_agent_spec, load_deploy, period_allowances
    root = Path(__file__).resolve().parents[2] / "clients/brain"
    deploy, spec = load_deploy(root / "deploy/prod.yaml"), load_agent_spec(root / "agent.yaml")
    plans = load_plans(SimpleNamespace(root=root, env="prod"))
    assert deploy.budget.principal_day == Cost(amount=2_000_000, currency="USD")    # trial: the default plan
    assert plans is not None and plans.paid.day == Cost(amount=50_000_000, currency="USD")   # paid
    assert plans.paid.accounts == (), "no client is on the paid plan until the owner's team lists it"
    allowances = with_plans(period_allowances(spec, deploy), plans, "prod")   # also: the two caps agree on the currency
    assert allowances.deployment_day is not None and allowances.deployment_day.amount >= plans.paid.day.amount
    assert spec.budget.per_run_micro == 40_000_000
    # The platform's day cap starts at USD 5,000; the admin panel changes it.
    from brain.kernel import BRAIN_DEPLOYMENT_DAY_USD
    assert BRAIN_DEPLOYMENT_DAY_USD == 5000.0 and spec.budget.per_deployment_day_micro == 5_000_000_000
    assert allowances.paid_day == plans.paid.day, "the paid cap is known even with no account on it (the admin panel shows it)"


def test_brain_prod_keeps_production_google_sign_in():
    """The repo's prod.yaml carries the Google block production runs, so a release
    built from it keeps the owner's Gmail sign-in as admin and inviting on. The admin's grant is the agent's `client` role (one
    person, one grant), the invite grant never names `operator`, and the client id and secret stay references."""
    import yaml
    from agentogami.hosts.client import load_client
    root = Path(__file__).resolve().parents[2] / "clients" / "brain"
    raw = yaml.safe_load((root / "deploy/prod.yaml").read_text(encoding="utf-8"))["identity"]["google"]
    assert raw["client_id"] == {"secret": "google_client_id"} and raw["client_secret"] == {"secret": "google_client_secret"}
    google = load_client(root, "prod").deploy.identity.google
    assert google.public_origin == "https://app.agentogami.com"
    (admin,) = google.allow
    client_role = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8"))["policy"]["roles"]["client"]
    assert (admin.email, admin.account, admin.user, admin.admin, admin.client_staff) == ("owner@example.com", "owner", "owner", True, True)
    assert list(admin.scopes) == client_role and list(admin.roles) == ["client"]
    assert google.invite_grant is not None and "operator" not in google.invite_grant.scopes
    assert "operator" not in google.invite_grant.roles and not google.invite_grant.client_staff
