"""04.52 approval and connect-time DNS attacks, with a test-only DNS transport."""
import importlib.util
import socket
import time

import pytest


def policy_module():
    assert importlib.util.find_spec("agentogami.adapters.egress_broker"), "04.52 requires a confined egress broker"
    from agentogami.adapters import egress_broker
    return egress_broker


def test_egress_denied_and_allowlist_needs_approval():
    broker = policy_module()
    approved = broker.Policy(("Example.TEST.:443",), time.time() + 60)
    assert approved.authorize("example.test:443") == ("example.test", 443)
    for target in ("other.test:443", "example.test:80", "example.test.evil:443", "example.test:0443",
                   "user@example.test:443", "example.test:443/path", "example.test%00:443"):
        with pytest.raises(ValueError):
            approved.authorize(target)
    with pytest.raises(ValueError):
        broker.Policy((), time.time() + 60).authorize("example.test:443")
    with pytest.raises(ValueError):
        broker.Policy(("example.test:443",), time.time() - 1).authorize("example.test:443")


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1",
    "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:0:127.0.0.1"])
def test_egress_every_dns_answer_is_checked_before_any_dial(monkeypatch, address):
    broker = policy_module()
    calls = []
    def resolve(*args):
        calls.append(args)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                for ip in ["8.8.8.8"] * 9 + [address]]
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(ValueError):
        broker.resolve("example.test", 443)
    assert len(calls) == 1


def test_egress_pins_numeric_answers_without_a_second_hostname_resolution(monkeypatch):
    broker = policy_module()
    queries = []
    def resolve(*args):
        queries.append(args)
        if len(queries) != 1:
            raise AssertionError("DNS rebind reached a second lookup")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert broker.resolve("example.test", 443) == ("8.8.8.8",)
    assert len(queries) == 1
