"""round 2: the brain's policy names an `operator` role, so the deployment's own operator can sign in to the admin area (and
its caps page) through the real token authenticator, while the ceiling still narrows every other record (design I4).

The brain is composed from its own files (the fixtures of `test_asgi_brain.py`); its token table gets four records:
- `owner`: the deployment's own account (the client id), granted and roled `operator`: GET /api/admin/budget-caps is 200;
- `narrowed`: the same account granted `operator` but roled `client`: the client role's ceiling drops it, so 404;
- `stranger`: another account, granted and roled `operator`: the caps are the deployment's, so 404 (review round 1);
- `alice`: an ordinary client: 404.
"""
from __future__ import annotations

import dataclasses

import pytest
import yaml

from clients.brain import test_asgi_brain as asgi
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async
from wiring_harness import settings_for

CLIENT_ID = "brain-api-test"
CLIENT_SCOPES = ['tools.read', 'workspace.propose', 'workspace.build', 'tasks.read', 'tasks.write', 'tools.execute',
                 'workspace.notes', 'credentials.write', 'workspace.evaluate', 'woocommerce.read', 'woocommerce.write',
                 'visitor.read', 'schedules.read', 'schedules.write',
                 'connectors.write', 'handoff.ask']   
EXTRA = {"owner": ("akt-brain-owner-3e5a7c9b1d2f4a6c8e0b1d3f5a7c9e2b", CLIENT_ID, "ops-1", ["operator"]),
         "narrowed": ("akt-brain-narrow-9b1d3f5a7c9e2b3e5a7c9b1d2f4a6c8e", CLIENT_ID, "ops-2", ["client"]),
         "stranger": ("akt-brain-strange-5a7c9e2b3e5a7c9b1d2f4a6c8e0b1d3f", "t2", "ops-3", ["operator"])}


def test_the_brains_roles_are_the_client_ceiling_and_the_operator_role() -> None:
    from brain.kernel import brain_agentspec
    roles = brain_agentspec().policy.roles
    assert sorted(roles) == ["client", "operator"]
    assert list(roles["client"]) == CLIENT_SCOPES, "the client role's scopes are unchanged"
    assert list(roles["operator"]) == ["operator"]


@pytest.mark.postgres
def test_only_the_deployments_own_operator_reaches_the_caps_through_the_token_table(brain_api_db, brain_client, tmp_path,
                                                                                   monkeypatch) -> None:
    deploy_path = brain_client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    for name, (token, account, user, roles) in EXTRA.items():
        monkeypatch.setitem(asgi.TOKENS, name, token)
        deploy["identity"]["tokens"].append({"token": {"secret": f"tokens/{name}"}, "account": account, "user": user,
                                             "scopes": ["operator"], "roles": roles})
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = dataclasses.replace(settings_for(brain_api_db, tmp_path, brain_client), client_id=CLIENT_ID)

    async def scenario():
        async with asgi._serving(settings, brain_client, CensusTransport("anthropic", [])) as (api, kernel, host):
            answers = {}
            for name in ("owner", "narrowed", "stranger", "alice"):
                answers[name] = {path: await api.get(path, headers=asgi._headers(name))
                                 for path in ("/api/admin/budget-caps", "/api/admin/tenants")}
            return answers
    answers = run_async(scenario())
    owner = answers["owner"]["/api/admin/budget-caps"]
    assert owner.status_code == 200, owner.text
    assert owner.json()["platform_day"] == 5_000_000_000 and owner.json()["trial_day"] == 5_000_000   # the fixture's day cap
    assert answers["owner"]["/api/admin/tenants"].status_code == 200
    for name in ("narrowed", "alice"):   # the ceiling narrows: no operator scope, so no admin area at all
        for path, answer in answers[name].items():
            assert answer.status_code == 404, (name, path, answer.text)
    stranger = answers["stranger"]
    assert stranger["/api/admin/budget-caps"].status_code == 404, "an operator of another account never reaches the caps"
    assert stranger["/api/admin/tenants"].status_code == 200, "its own-tenant admin reads stay"
