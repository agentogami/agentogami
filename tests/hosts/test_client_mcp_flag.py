"""Item C: the private-network flag is the operator's, honoured only by a client's own delivered host."""
import pytest

from agentogami.hosts.client_mcp import ENV_FLAG, private_network_allowed


@pytest.mark.parametrize('value', ['1'])
def test_a_delivered_host_honours_the_operators_flag(value):
    assert private_network_allowed({ENV_FLAG: value}, platform=False) is True


@pytest.mark.parametrize('environ', [{}, {ENV_FLAG: ''}, {ENV_FLAG: '0'}, {ENV_FLAG: 'true'}, {ENV_FLAG: 'yes'}, {ENV_FLAG: ' 1'}])
def test_anything_but_exactly_one_is_off(environ):
    assert private_network_allowed(environ, platform=False) is False


def test_our_own_platform_hosts_never_honour_it_whatever_the_environment_says():
    assert private_network_allowed({ENV_FLAG: '1'}, platform=True) is False
