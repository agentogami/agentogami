"""04.59b: deployment channels are host facts, never agent claims."""
import pytest

from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.compose.validation import validate
from test_validate import _raw_deploy, _raw_spec


@pytest.mark.parametrize("channel", ["public_widget", "anonymous_api", "customer", "authenticated_api", "cli"])
def test_internal_agent_rejects_customer_channels(channel):
    raw = _raw_deploy("dev")
    raw["channels"] = [channel]
    deploy = DeploySpec.model_validate(raw)
    spec = AgentSpec.model_validate({**_raw_spec(), "audience": "internal"})
    report = validate(spec, deploy)
    refused = [item for item in report.refusals if item.rule == "internal-channels"]
    assert bool(refused) == (channel in {"public_widget", "anonymous_api", "customer"})


def test_internal_channel_unknown_binding_fails_closed():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        DeploySpec.model_validate({**_raw_deploy("dev"), "channels": ["unclassified"]})


def test_internal_channels_retain_operator_credential_key_references_in_union():
    deploy = DeploySpec.model_validate({**_raw_deploy('dev'), 'channels': ['authenticated_api'],
        'credentials': {'active_key_id': 'primary', 'keys': {'primary': {'secret': 'custody/primary'}}}})
    assert deploy.credentials.keys['primary'].secret == 'custody/primary'
    assert deploy.channels == ('authenticated_api',)
