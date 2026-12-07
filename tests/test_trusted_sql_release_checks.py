"""Bounded portable trusted SQL/SSH release prerequisites, offline boundaries."""
import hashlib
import importlib.util
import json
from pathlib import Path
from copy import deepcopy
import subprocess
import sys
from xml.etree import ElementTree
from agentogami.testing import native_release as native

import pytest
from test_native_release_checks import mysql_observations

ROOT = Path(__file__).resolve().parents[1]


def helper():
    path = ROOT / "scripts/trusted_sql_release_checks.py"
    assert path.is_file(), "Trusted SQL release lacks a portable owned SSH acceptance helper"
    spec = importlib.util.spec_from_file_location("trusted_sql_release_checks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("damage", ["none", "missing", "changed", "source"])
def test_trusted_sql_recipe_admits_only_hash_locked_archives_and_explicit_sources(tmp_path, damage):
    api = helper()
    root, output = tmp_path / "source", tmp_path / "output"
    recipe = root / "deploy/sandbox/ssh-native"
    recipe.mkdir(parents=True)
    (recipe / "Dockerfile").write_bytes(b"FROM exact\n")
    (recipe / "server.py").write_bytes(b"# fixed SSH fixture\n")
    (recipe / "ambient.txt").write_bytes(b"must never enter context")
    (output / "inputs").mkdir(parents=True)
    archive = output / "inputs/openssh-server.deb"
    archive.write_bytes(b"exact test archive")
    sha = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    lock = {"downloads": [{"path": archive.name, "url": "https://deb.debian.org/exact.deb", "sha256": sha(archive)}],
            "sources": {"deploy/sandbox/ssh-native/" + name: sha(recipe / name) for name in ("Dockerfile", "server.py")}}
    if damage == "missing": archive.unlink()
    elif damage == "changed": archive.write_bytes(b"changed package")
    elif damage == "source": (recipe / "server.py").write_bytes(b"changed source")
    if damage == "none":
        context = api.prepare_ssh_context(root, output, lock)
        assert {path.relative_to(context).as_posix() for path in context.rglob("*") if path.is_file()} == {
            "Dockerfile", "server.py", "packages/openssh-server.deb", "packages/SHA256SUMS"}
        assert (context / "packages/openssh-server.deb").read_bytes() == b"exact test archive"
    else:
        with pytest.raises(ValueError):
            api.prepare_ssh_context(root, output, lock)
        assert not (output / "ssh-context").exists()


def test_trusted_sql_recipe_reuses_explicit_verified_inputs_without_reacquisition(tmp_path):
    api = helper()
    import inspect
    assert "inputs" in inspect.signature(api.prepare_ssh_context).parameters, "Trusted SQL retry cannot reuse its exact verified archives"
    root, output, inputs = tmp_path / "source", tmp_path / "output", tmp_path / "cached"
    root.mkdir(); output.mkdir(); inputs.mkdir()
    (root / "Dockerfile").write_bytes(b"FROM pinned\n")
    (inputs / "fixed.deb").write_bytes(b"already acquired exact package")
    lock = {"sources": {"Dockerfile": hashlib.sha256((root / "Dockerfile").read_bytes()).hexdigest()},
            "downloads": [{"path": "fixed.deb", "url": "https://deb.debian.org/fixed.deb",
                           "sha256": hashlib.sha256((inputs / "fixed.deb").read_bytes()).hexdigest()}]}
    context = api.prepare_ssh_context(root, output, lock, inputs=inputs)
    assert (context / "packages/fixed.deb").read_bytes() == (inputs / "fixed.deb").read_bytes()
    assert not (output / "inputs").exists()


def sql_targets():
    mysql, observed, network = mysql_observations()
    observed["NetworkSettings"]["Networks"][mysql["network"]]["IPAddress"] = "172.20.0.2"
    image = "pgvector/pgvector@sha256:1d533553fefe4f12e5d80c7b80622ba0c382abb5758856f52983d8789179f0fb"
    intent = {"owner": "71-2", "invocation": "1" * 32, "name": "native-release-postgres-71-2-" + "1" * 32,
              "image": image, "image_id": "sha256:" + "f" * 64}
    pg = {"Id": "e" * 64, "Name": "/" + intent["name"], "Image": intent["image_id"], "State": {"Running": True},
          "Config": {"Image": image, "Labels": {"agentogami.native-release": "71-2", "agentogami.native-release-invocation": "1" * 32}},
          "HostConfig": {"NetworkMode": "bridge", "Privileged": False,
                         "PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]}},
          "NetworkSettings": {"Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]},
                              "Networks": {"bridge": {"NetworkID": "9" * 64, "IPAddress": "172.17.0.3"}}}}
    pg_network = {"Id": "9" * 64, "Name": "bridge", "Driver": "bridge", "Internal": False}
    return mysql, observed, network, intent, pg, pg_network


@pytest.mark.parametrize("damage", ["none", "random-port", "mysql-owner", "pg-owner", "pg-invocation", "pg-image", "pg-port", "published-port", "network-id", "invalid-ip"])
def test_trusted_sql_targets_derive_only_from_inspected_owned_mysql_and_workflow_postgres(monkeypatch, damage):
    api = helper()
    assert hasattr(api, "observed_sql_targets"), "SSH PermitOpen targets lack inspected backend identity validation"
    mysql, actual, network, intent, pg, pg_network = sql_targets()
    if damage == "mysql-owner": actual["Config"]["Labels"]["agentogami.test-owner"] = "foreign"
    elif damage == "pg-owner": pg["Config"]["Labels"]["agentogami.native-release"] = "foreign"
    elif damage == "pg-invocation": pg["Config"]["Labels"]["agentogami.native-release-invocation"] = "foreign"
    elif damage == "pg-image": pg["Image"] = "sha256:" + "0" * 64
    elif damage == "pg-port": pg["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostIp"] = "0.0.0.0"
    elif damage == "random-port": pg["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostPort"] = "0"
    elif damage == "published-port": pg["NetworkSettings"]["Ports"]["5432/tcp"][0]["HostPort"] = "5433"
    elif damage == "network-id": pg_network["Id"] = "8" * 64
    elif damage == "invalid-ip": pg["NetworkSettings"]["Networks"]["bridge"]["IPAddress"] = "unverified.example"
    def docker(*args, **kwargs):
        assert "rm" not in args and "connect" not in args
        values = {("container", mysql["container_id"]): actual, ("network", mysql["network_id"]): network,
                  ("container", pg["Id"]): pg, ("network", "9" * 64): pg_network}
        assert args[1] == "inspect"
        return subprocess.CompletedProcess(args, 0, json.dumps([values[(args[0], args[2])]]), "")
    monkeypatch.setattr(api, "docker", docker)
    monkeypatch.setenv("GITHUB_RUN_ID", "71")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("AGENTOGAMI_TEST_DATABASE_URL", "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test")
    if damage in ("none", "random-port"):
        targets, networks = api.observed_sql_targets(mysql, pg["Id"], intent)
        assert targets == {"postgresql": {"ip": "172.17.0.3", "port": 5432}, "mysql": {"ip": "172.20.0.2", "port": 3306}}
        assert networks == {mysql["network"]: mysql["network_id"], "bridge": "9" * 64}
    else:
        with pytest.raises(ValueError):
            api.observed_sql_targets(mysql, pg["Id"], intent)


@pytest.mark.parametrize("mode", ["owned", "lost-create-ack", "lost-connect-ack", "foreign-owner", "foreign-invocation", "wrong-image", "mismatched-inspection", "remove-failed"])
def test_trusted_sql_ssh_lifecycle_reuses_exact_id_recovery_and_never_removes_backend_networks(tmp_path, monkeypatch, mode):
    api = helper()
    assert hasattr(api, "OwnedSSH"), "Portable SSH lacks the reviewed owned lifecycle and lost-ack cleanup"
    mysql, mysql_seen, network, intent, pg, pg_network = sql_targets()
    monkeypatch.setenv("GITHUB_RUN_ID", "71")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("AGENTOGAMI_TEST_DATABASE_URL", "postgresql+psycopg://agentogami:agentogami@127.0.0.1:5432/agentogami_test")
    image = {"image_id": "sha256:" + "7" * 64}
    owned = api.OwnedSSH(tmp_path / "ssh-private", image, mysql, pg["Id"], intent)
    state, calls, removed = {}, [], []
    def docker(*args, **kwargs):
        calls.append(args)
        value = ""
        if args[:2] == ("container", "inspect") or args[:2] == ("network", "inspect"):
            known = {mysql["container_id"]: mysql_seen, mysql["network_id"]: network, pg["Id"]: pg, "9" * 64: pg_network}
            item = known.get(args[2], state.get("ssh"))
            value = json.dumps([deepcopy(item)])
        elif args[0] == "create":
            labels = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")
            env = [args[i + 1] for i, arg in enumerate(args) if arg == "--env"]
            item = {"Id": "6" * 64, "Name": "/" + owned.name, "Image": image["image_id"],
                "State": {"Status": "created", "Running": False},
                "Config": {"Image": image["image_id"], "Labels": labels, "Env": env,
                           "Cmd": ["-B", "/fixture.py"], "Entrypoint": ["/usr/local/bin/python"]},
                "HostConfig": {"ReadonlyRootfs": True, "Memory": 134217728, "MemorySwap": 134217728,
                    "NanoCpus": 500000000, "PidsLimit": 48, "Privileged": False, "Mounts": [], "Binds": None,
                    "NetworkMode": mysql["network_id"], "PortBindings": {"2222/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]},
                    "Tmpfs": {"/tmp": "rw,nosuid,noexec,size=16777216", "/run": "rw,nosuid,noexec,size=4194304"}},
                "NetworkSettings": {"Networks": {mysql["network"]: {"NetworkID": mysql["network_id"]}},
                    "Ports": {"2222/tcp": [{"HostIp": "127.0.0.1", "HostPort": "22222"}]}}}
            if mode == "foreign-owner": item["Config"]["Labels"][native.LABEL] = "foreign"
            elif mode == "foreign-invocation": item["Config"]["Labels"][native.INVOCATION_LABEL] = "foreign"
            elif mode == "wrong-image": item["Image"] = "sha256:" + "0" * 64
            elif mode == "mismatched-inspection": item["Id"] = "5" * 64
            state["ssh"] = item
            if mode in ("lost-create-ack", "foreign-owner", "foreign-invocation", "wrong-image"):
                raise RuntimeError("create took effect before reply was lost")
            value = "6" * 64
        elif args[:2] == ("network", "connect"):
            assert args[2:] == ("9" * 64, "6" * 64)
            state["ssh"]["NetworkSettings"]["Networks"]["bridge"] = {"NetworkID": "9" * 64}
            if mode == "lost-connect-ack": raise RuntimeError("connect took effect before reply was lost")
        elif args[0] == "start": state["ssh"]["State"].update(Status="running", Running=True)
        elif args[0] == "exec":
            value = json.dumps({"host_key": "synthetic-public-host-key"}) if args[-1].endswith("public.json") else "SYNTHETIC PRIVATE FIXTURE KEY"
        elif args[0] == "rm":
            assert args == ("rm", "--force", "6" * 64)
            if mode == "remove-failed": raise RuntimeError("remove unavailable")
            removed.append(args[-1]); state.pop("ssh")
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, value, "")
    monkeypatch.setattr(api, "docker", docker)
    monkeypatch.setattr(native, "docker", docker)
    if mode == "owned":
        with owned:
            assert owned.resource["targets"] == {"postgresql": {"ip": "172.17.0.3", "port": 5432}, "mysql": {"ip": "172.20.0.2", "port": 3306}}
            assert (owned.root / "client").read_text() == "SYNTHETIC PRIVATE FIXTURE KEY"
            assert hasattr(api, "validate_ssh_resource"), "Portable SSH manifest can redirect acceptance away from inspected targets"
            api.validate_ssh_resource(owned.resource, deepcopy(state["ssh"]), owned.manifest)
            for field in ("target", "network", "private-path"):
                candidate = deepcopy(owned.resource)
                if field == "target": candidate["targets"]["mysql"]["ip"] = "192.0.2.9"
                elif field == "network": candidate["networks"]["bridge"] = "8" * 64
                else: candidate["client_file"] = str(tmp_path / "unowned-client")
                with pytest.raises(ValueError):
                    api.validate_ssh_resource(candidate, deepcopy(state["ssh"]), owned.manifest)
    else:
        with pytest.raises((RuntimeError, ValueError)):
            with owned:
                if mode == "remove-failed": raise RuntimeError("test failed before cleanup")
                pytest.fail("unacknowledged setup must never yield")
    safe = mode in ("owned", "lost-create-ack", "lost-connect-ack")
    assert removed == (["6" * 64] if safe else [])
    assert owned.cleanup_complete is safe
    assert not any(args[:2] in (("network", "rm"), ("network", "disconnect")) for args in calls)
    assert not any("prune" in args or "ls" in args for args in calls)
    if not safe:
        assert owned.root.exists(), "Uncertain ownership/cleanup must retain private inputs"
    if mode == "mismatched-inspection":
        assert not any(args[0] in ("start", "exec") or args[:2] == ("network", "connect") for args in calls)


SSH_NAMES = ["test_sql_ssh_native_postgres_readonly_caps_deadline_and_exact_child_cleanup",
    "test_sql_ssh_native_wrong_host_key_never_authenticates_or_queries",
    "test_sql_ssh_native_mysql_keeps_tls_caps_readonly_and_native_drain",
    "test_sql_ssh_native_repeated_cancel_retains_companion_until_exact_child_reaped",
    "test_sql_ssh_native_private_files_support_windows_paths_with_spaces"] + [
    "test_sql_ssh_owned_host_death_kills_authenticated_child_and_recovers_private_files[" + phase + "]"
    for phase in ("guard_start", "empty", "files", "spawn", "ready")] + ["test_sql_ssh_linux_owned_host_death_and_launch_race"]
BRIDGE_NAMES = ["test_sql_bridge_paired_ssh_uses_only_owned_io_task_and_rechecks_replay[" + backend + "]"
    for backend in ("sql_database", "mysql_server")] + ["test_sql_bridge_mysql_real_server_runs_only_declared_bound_capped_reads",
    "test_sql_bridge_mysql_real_server_rechecks_changed_writable_role"]


@pytest.mark.parametrize("group", ["ssh-native", "sql-bridge-native"])
@pytest.mark.parametrize("damage", ["none", "skip", "failure", "error", "missing", "duplicate", "wrong-case", "exit", "timeout"])
def test_trusted_sql_native_command_requires_exact_disjoint_cases_and_refuses_unknown_results(tmp_path, monkeypatch, group, damage):
    api = helper()
    assert hasattr(api, "run_check"), "Trusted SQL release has no exact native acceptance command/result gate"
    path = "tests/adapters/ssh_server_acceptance.py" if group == "ssh-native" else "tests/kernel/runtime/sql_bridge_mysql_acceptance.py"
    names = SSH_NAMES if group == "ssh-native" else BRIDGE_NAMES
    selection = [path + "::" + name for name in names]
    environment = {"AGENTOGAMI_REQUIRE_POSTGRES": "1", "AGENTOGAMI_REQUIRE_DOCKER": "1", "private-test-reference": "LOCAL-ONLY"}
    def run(command, **kwargs):
        assert command == [sys.executable, "-B", "-m", "pytest", *selection, "-q", "-p", "no:cacheprovider",
            "--strict-markers", "--junitxml=" + str(tmp_path / (group + ".xml"))]
        assert kwargs["cwd"] == ROOT and kwargs["env"] == environment
        if damage == "timeout": raise subprocess.TimeoutExpired(command, 300)
        cases = list(names)
        if damage == "missing": cases.pop()
        elif damage == "duplicate": cases[-1] = cases[0]
        elif damage == "wrong-case": cases[-1] = "unrelated_pass"
        report = ElementTree.Element("testsuite")
        for i, name in enumerate(cases):
            case = ElementTree.SubElement(report, "testcase", classname=path[:-3].replace("/", "."), name=name)
            if i == 0 and damage in ("skip", "failure", "error"):
                ElementTree.SubElement(case, "skipped" if damage == "skip" else damage)
        ElementTree.ElementTree(report).write(tmp_path / (group + ".xml"))
        kwargs["stdout"].write("LOCAL-ONLY private synthetic diagnostic\n")
        return subprocess.CompletedProcess(command, 1 if damage == "exit" else 0)
    monkeypatch.setattr(subprocess, "run", run)
    if damage == "none":
        record = api.run_check(tmp_path, group, environment)
        assert record["passed_cases"] == len(names) and record["exit_code"] == 0
    else:
        with pytest.raises((ValueError, RuntimeError, subprocess.TimeoutExpired)):
            api.run_check(tmp_path, group, environment)


@pytest.mark.parametrize("damage", ["none", "failed", "unknown", "cleanup", "missing-group", "duplicate-group", "command", "exit", "log", "report", "source", "extra-field"])
def test_trusted_sql_public_projection_requires_clean_exact_evidence_and_excludes_private_material(tmp_path, damage):
    api = helper()
    assert hasattr(api, "public_receipts"), "Trusted SQL native evidence lacks a sanitized failclosed public projection"
    checks = []
    for name, path, names in (("ssh-native", "tests/adapters/ssh_server_acceptance.py", SSH_NAMES),
                             ("sql-bridge-native", "tests/kernel/runtime/sql_bridge_mysql_acceptance.py", BRIDGE_NAMES)):
        report = ElementTree.Element("testsuite")
        for case in names:
            ElementTree.SubElement(report, "testcase", classname=path[:-3].replace("/", "."), name=case)
        ElementTree.ElementTree(report).write(tmp_path / (name + ".xml"))
        (tmp_path / (name + ".log")).write_bytes(b"LOCAL-ONLY-PRIVATE-MATERIAL C:/private/fixture\n")
        checks.append({"name": name, "command": api.check_command(tmp_path, name), "exit_code": 0, "passed_cases": len(names),
                       "log": name + ".log", "log_sha256": hashlib.sha256((tmp_path / (name + ".log")).read_bytes()).hexdigest(),
                       "report_sha256": hashlib.sha256((tmp_path / (name + ".xml")).read_bytes()).hexdigest()})
    receipt = {"schema": 1, "scope": "trusted-sql-ssh15", "status": "passed", "checks": checks,
               "cleanup": {"mysql": True, "ssh": True, "ssh_tag": True}, "image_id": "sha256:" + "7" * 64,
               "source_sha256": api.source_seal()}
    if damage in ("failed", "unknown"): receipt["status"] = damage
    elif damage == "cleanup": receipt["cleanup"]["ssh"] = False
    elif damage == "missing-group": checks.pop()
    elif damage == "duplicate-group": checks[-1] = checks[0]
    elif damage == "command": checks[0]["command"][4] = "tests/unrelated.py"
    elif damage == "exit": checks[0]["exit_code"] = 1
    elif damage == "log": (tmp_path / "ssh-native.log").write_bytes(b"replaced")
    elif damage == "report": (tmp_path / "ssh-native.xml").write_bytes(b"replaced")
    elif damage == "source": receipt["source_sha256"] = {}
    elif damage == "extra-field": receipt["private"] = "must never publish"
    (tmp_path / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    if damage == "none":
        api.public_receipts(tmp_path)
        public = (tmp_path / "public-receipt.json").read_bytes() + (tmp_path / "public-cases.json").read_bytes()
        assert b"LOCAL-ONLY" not in public and b"C:/private" not in public and str(tmp_path).encode() not in public
        assert len(json.loads((tmp_path / "public-cases.json").read_bytes())["cases"]) == 15
    else:
        with pytest.raises(ValueError):
            api.public_receipts(tmp_path)
        assert not (tmp_path / "public-receipt.json").exists()


def test_trusted_sql_actual_cli_refuses_missing_required_pg_before_acquisition(tmp_path):
    api = helper()
    command = [sys.executable, "-I", str(ROOT / "scripts/trusted_sql_release_checks.py"), "run", "--output-dir", str(tmp_path / "output"),
        "--postgres-cidfile", str(tmp_path / "pg.cid"), "--postgres-intent", str(tmp_path / "pg-intent.json"),
        "--ssh-client", str(Path(sys.executable)), "--ssh-client-sha256", hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(), "--download-inputs"]
    import os
    environment = dict(os.environ, AGENTOGAMI_REQUIRE_POSTGRES="0")
    environment.pop("AGENTOGAMI_TEST_DATABASE_URL", None)
    result = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 1, "Trusted SQL CLI did not enforce required native prerequisites"
    receipt = json.loads((tmp_path / "output/receipt.json").read_bytes())
    assert receipt["status"] == "failed" and not receipt["checks"] and not receipt["cleanup"]
    assert not (tmp_path / "output/inputs").exists() and not (tmp_path / "output/mysql-private").exists()
