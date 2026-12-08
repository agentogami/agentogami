"""Explicit native fixture inputs never widen the product SSH declaration."""
import hashlib
from pathlib import Path

import pytest

import ssh_server_acceptance as native
from agentogami.adapters.sql import SqlDestination, SqlSshRoute
from agentogami.contracts import Secret, SecretRef
from test_sql_ssh import host_key


@pytest.mark.parametrize("damage", ["none", "hash", "missing-hash", "missing-path", "relative"])
def test_ssh_native_fixture_requires_explicit_absolute_client_and_exact_bytes(tmp_path, damage):
    assert hasattr(native, "selected_ssh_client"), "Native SSH fixture has no portable explicit client inventory"
    client = tmp_path / "synthetic-ssh"
    client.write_bytes(b"offline executable inventory only")
    environment = {"AGENTOGAMI_SSH_TEST_CLIENT": str(client),
                   "AGENTOGAMI_SSH_TEST_CLIENT_SHA256": hashlib.sha256(client.read_bytes()).hexdigest()}
    if damage == "hash": environment["AGENTOGAMI_SSH_TEST_CLIENT_SHA256"] = "0" * 64
    elif damage == "missing-hash": environment.pop("AGENTOGAMI_SSH_TEST_CLIENT_SHA256")
    elif damage == "missing-path": environment.pop("AGENTOGAMI_SSH_TEST_CLIENT")
    elif damage == "relative": environment["AGENTOGAMI_SSH_TEST_CLIENT"] = "synthetic-ssh"
    if damage == "none":
        assert native.selected_ssh_client(environment) == (client, environment["AGENTOGAMI_SSH_TEST_CLIENT_SHA256"])
    else:
        with pytest.raises(AssertionError):
            native.selected_ssh_client(environment)


@pytest.mark.parametrize("backend", ["postgresql", "mysql", "legacy"])
def test_ssh_native_fixture_binds_backend_target_without_changing_bastion_or_legacy_route(backend):
    assert hasattr(native, "SshFixture"), "Native SSH fixture cannot bind inspected backend-specific targets"
    route = SqlSshRoute(SecretRef(secret="synthetic-ssh"), "0", "127.0.0.1", 2222, host_key(), "192.0.2.1")
    destination = SqlDestination("db.example.com", 5432, "fixture_test", "fixture_schema", "postgresql")
    targets = {} if backend == "legacy" else {backend: {"ip": "192.0.2.2", "port": 5432 if backend == "postgresql" else 3306}}
    if backend == "mysql":
        from dataclasses import replace
        destination = replace(destination, driver="mysql")
    fixture = native.SshFixture("client", route, Secret("synthetic-key"), targets)
    client, bound, secret, selected = fixture.connection(destination)
    assert client == "client" and secret.reveal() == "synthetic-key"
    assert bound.bastion_host == route.bastion_host and bound.bastion_port == route.bastion_port
    assert bound.credential == route.credential and bound.host_key == route.host_key
    assert selected.host == destination.host and selected.database == destination.database
    assert (bound.target_ip, selected.port) == ((route.target_ip, destination.port) if backend == "legacy" else
        (targets[backend]["ip"], targets[backend]["port"]))
