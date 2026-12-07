"""Only this platform's Go live relays an agent's email through the platform; a download carries the agent
without a relay, and its own host sends from the mail account the owner enters there.

- `test_the_go_live_export_carries_email_as_a_relay_with_no_account_or_password`
- `test_a_download_carries_an_agent_that_emails_with_no_relay_and_no_password`
"""
import io
import json
import zipfile

import pytest

from agentogami.connector_recipes import CONNECTOR_WRITE_RULE, CONNECTOR_WRITE_SCOPE
from agentogami.contracts import AgentSpec, SpecRef
from agentogami.hosts.client import load_client
from agentogami.hosts.client_export import ExportRefused, render_project
from agentogami.hosts.email import RELAY, load_email_owner
from agentogami.hosts.golive_credentials import needs_of_zip
from agentogami.hosts.new import create_client
from agentogami.kernel.compose.load import spec_hash

REF = "bakery_mail"


def _spec(tmp_path):
    root = tmp_path / "source"
    create_client("source-agent", root)
    client = load_client(root, "dev")
    raw = client.spec.model_dump(mode="json")
    raw.update(profile="act", tools={"modules": []}, capabilities={"email": {"account": REF,
                                                                            "allowed_recipients": ["@client.example"]}})
    raw["policy"] = {"approvals": {CONNECTOR_WRITE_RULE: {"reviewers": {"role": "client"}}},
                     "roles": {"client": ["connectors.write"]}}
    spec = AgentSpec.model_validate(raw)
    ref = SpecRef(client_id="client", name=spec.name, version=spec.version, spec_hash=spec_hash(spec))
    staging = tmp_path / "staging"
    staging.mkdir()
    return spec, client, ref, staging


def test_the_go_live_export_carries_email_as_a_relay_with_no_account_or_password(tmp_path):
    spec, client, ref, staging = _spec(tmp_path)
    data = render_project(spec, client.deploy, (), client="mail-agent", audience="customer", channels=("authenticated_api",),
                          staging=staging, spec_ref=ref, tool_owner={}, tool_scopes={}, email_relay=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        files = {name: archive.read(name).decode("utf-8") for name in names}
    prefix = next(name[:-len("agent.yaml")] for name in names if name.endswith("agent.yaml"))   # the project folder, if any
    for env in ("dev", "prod"):
        assert json.loads(files[f"{prefix}deploy/{env}.email.yaml"]) == {"relay": RELAY}, "the platform sends for it"
        assert REF not in files[f"{prefix}deploy/{env}.yaml"], "no mail account reference is in the deploy file"
    agent = json.loads(files[f"{prefix}agent.yaml"])
    assert agent["capabilities"]["email"]["account"] == REF, "the spec names its card by reference, as on the platform"
    assert CONNECTOR_WRITE_RULE in agent["policy"]["approvals"], "the email keeps its one reviewer rule"
    assert CONNECTOR_WRITE_SCOPE in agent["policy"]["roles"]["visitor"], "a visitor may ask for an email; staff approve it"
    # nothing is released from the vault for it: Go live seals no mail account password to the deployer
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as rezip:
        for name, text in files.items():
            rezip.writestr(name[len(prefix):], text)
    assert [need.ref for need in needs_of_zip(bundle.getvalue())] == []
    # the served host reads the file as "relay through the platform"
    served = tmp_path / "served"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(served)
    assert load_email_owner(load_client(served / prefix, "dev")) == RELAY


@pytest.mark.parametrize("relay", [False, None, "yes"], ids=["download", "unset", "not-a-bool"])
def test_a_download_carries_an_agent_that_emails_with_no_relay_and_no_password(tmp_path, relay):
    """The download and the appliance carry an agent that emails. Nothing of the mail
    account leaves: the spec names its card by reference, as it always did, and no relay is written, so the agent never waits on
    a platform that does not serve it. On the client's own host the owner enters the mail account there (the appliance's
    credential store, `hosts/appliance.py`); until then the agent says plainly that the mail account is not connected."""
    spec, client, ref, staging = _spec(tmp_path)
    more = {} if relay is None else {"email_relay": relay}
    data = render_project(spec, client.deploy, (), client="mail-agent", audience="customer", channels=("authenticated_api",),
                          staging=staging, spec_ref=ref, tool_owner={}, tool_scopes={}, **more)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {name: archive.read(name).decode("utf-8") for name in archive.namelist()}
    assert not any(name.endswith(".email.yaml") for name in files), "no relay: no platform sends for a downloaded agent"
    agent = json.loads(files["agent.yaml"])
    assert agent["capabilities"]["email"]["account"] == REF, "the card is named by reference, as on the platform"
    assert CONNECTOR_WRITE_RULE in agent["policy"]["approvals"], "each email still waits for the client's team"
    assert "own mail account" in files["README.md"] and REF in files["README.md"]
    assert [need.ref for need in needs_of_zip(data)] == [], "no value is released from the vault for it"
    served = tmp_path / "served"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(served)
    assert load_email_owner(load_client(served, "dev")) is None   # a host of its own binds no sender until told who owns the card
