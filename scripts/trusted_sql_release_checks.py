"""05.41: explicit owned SQL/SSH acceptance, source-only test provisioning.

Reuse the reviewed native MySQL lifecycle and renderer's locked input/image
preparation primitives. No product deployment or shared-resource lifecycle.
"""
from __future__ import annotations

import hashlib
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
import traceback
from urllib.parse import urlparse
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import renderer_release_inputs as renderer
from agentogami.testing.native_release import (docker, validate_mysql_resource, OwnedMySQL,
    private_file, LABEL, INVOCATION_LABEL, HEX_ID, no_links, MYSQL_IMAGE)

POSTGRES_IMAGE = "pgvector/pgvector@sha256:1d533553fefe4f12e5d80c7b80622ba0c382abb5758856f52983d8789179f0fb"
SSH_CASES = ["test_sql_ssh_native_postgres_readonly_caps_deadline_and_exact_child_cleanup",
    "test_sql_ssh_native_wrong_host_key_never_authenticates_or_queries",
    "test_sql_ssh_native_mysql_keeps_tls_caps_readonly_and_native_drain",
    "test_sql_ssh_native_repeated_cancel_retains_companion_until_exact_child_reaped",
    "test_sql_ssh_native_private_files_support_windows_paths_with_spaces"] + [
    "test_sql_ssh_owned_host_death_kills_authenticated_child_and_recovers_private_files[" + phase + "]"
    for phase in ("guard_start", "empty", "files", "spawn", "ready")] + ["test_sql_ssh_linux_owned_host_death_and_launch_race"]
BRIDGE_CASES = ["test_sql_bridge_paired_ssh_uses_only_owned_io_task_and_rechecks_replay[" + backend + "]"
    for backend in ("sql_database", "mysql_server")] + ["test_sql_bridge_mysql_real_server_runs_only_declared_bound_capped_reads",
    "test_sql_bridge_mysql_real_server_rechecks_changed_writable_role"]
SELECTIONS = {"ssh-native": ["tests/adapters/ssh_server_acceptance.py::" + name for name in SSH_CASES],
    "sql-bridge-native": ["tests/kernel/runtime/sql_bridge_mysql_acceptance.py::" + name for name in BRIDGE_CASES]}


def prepare_ssh_context(root, output, lock, *, download=False, inputs=None):
    if download and inputs is not None:
        raise ValueError("Select one explicit locked-input acquisition path")
    directory = output / "inputs" if inputs is None else Path(inputs)
    if download:
        renderer.acquire(directory, lock["downloads"])
    renderer.verify_inputs(directory, lock["downloads"])
    for relative, expected in lock["sources"].items():
        if hashlib.sha256(renderer.canonical(renderer.child(root, relative))).hexdigest() != expected:
            raise ValueError("SSH recipe source SHA256 differs")
    context = output / "ssh-context"
    context.mkdir()
    for relative in lock["sources"]:
        (context / Path(relative).name).write_bytes(renderer.canonical(renderer.child(root, relative)))
    (context / "packages").mkdir()
    for item in lock["downloads"]:
        shutil.copyfile(renderer.child(directory, item["path"]), renderer.child(context / "packages", item["path"]))
    (context / "packages/SHA256SUMS").write_text("".join(item["sha256"] + "  " + item["path"] + "\n"
        for item in lock["downloads"]), encoding="ascii", newline="")
    return context


def observed_sql_targets(mysql, pg_id, intent):
    """Inspect existing approved peers; this function never mutates any resource."""
    def inspect(kind, identifier):
        if not re.fullmatch(r"[0-9a-f]{64}", identifier):
            raise ValueError("Exact backend resource ID required")
        item, = json.loads(docker(kind, "inspect", identifier).stdout)
        if item["Id"] != identifier:
            raise ValueError("Inspected backend ID differs")
        return item
    try:
        actual = inspect("container", mysql["container_id"])
        network = inspect("network", mysql["network_id"])
        validate_mysql_resource(mysql, actual, network)
        pg = inspect("container", pg_id)
        owner = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
        labels, host = pg["Config"]["Labels"], pg["HostConfig"]
        url = urlparse(os.environ["AGENTOGAMI_TEST_DATABASE_URL"])
        if (set(intent) != {"owner", "invocation", "name", "image", "image_id"}
                or intent["owner"] != owner or not re.fullmatch(r"[0-9a-f]{32}", intent["invocation"])
                or intent["name"] != "native-release-postgres-" + owner + "-" + intent["invocation"]
                or intent["image"] != POSTGRES_IMAGE or not re.fullmatch(r"sha256:[0-9a-f]{64}", intent["image_id"])
                or pg["Name"] != "/" + intent["name"] or pg["Image"] != intent["image_id"]
                or pg["Config"]["Image"] != POSTGRES_IMAGE or pg["State"]["Running"] is not True
                or labels.get("agentogami.native-release") != owner
                or labels.get("agentogami.native-release-invocation") != intent["invocation"]
                or url.hostname != "127.0.0.1" or not url.path.endswith("_test")
                or host["PortBindings"] not in tuple({"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]}
                    for port in (str(url.port), "0", ""))
                or pg["NetworkSettings"]["Ports"] != {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(url.port)}]}
                or host["Privileged"] is not False or host["NetworkMode"] != "bridge"
                or set(pg["NetworkSettings"]["Networks"]) != {"bridge"}):
            raise ValueError("Workflow Postgres target identity/configuration refused")
        attached = pg["NetworkSettings"]["Networks"]["bridge"]
        pg_network = inspect("network", attached["NetworkID"])
        if pg_network["Name"] != "bridge" or pg_network["Driver"] != "bridge":
            raise ValueError("Workflow Postgres network differs")
        targets = {"postgresql": {"ip": attached["IPAddress"], "port": 5432},
            "mysql": {"ip": actual["NetworkSettings"]["Networks"][mysql["network"]]["IPAddress"], "port": 3306}}
        for target in targets.values():
            ip = ipaddress.ip_address(target["ip"])
            if ip.version != 4 or ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local:
                raise ValueError("Exact inspected backend IPv4 required")
        return targets, {mysql["network"]: mysql["network_id"], "bridge": pg_network["Id"]}
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ValueError("Inspected SQL backend identity refused") from None


class OwnedSSH(OwnedMySQL):
    """Reuse exact-ID/lost-ack teardown; peer networks are borrowed, never owned."""
    def __init__(self, root, image, mysql, pg_id, intent, *, owner=None):
        super().__init__(root, owner=owner)
        self.image_id, self.mysql, self.pg_id, self.pg_intent = image["image_id"], mysql, pg_id, intent
        self.targets = self.target_networks = None

    def validate_creation(self, kind, item):
        try:
            host, config = item["HostConfig"], item["Config"]
            attached = item["NetworkSettings"]["Networks"]
            primary = self.mysql["network"]
            env = "AGENTOGAMI_SSH_TARGETS=" + json.dumps(self.targets, sort_keys=True)
            bindings = host["PortBindings"]
            valid = (kind == "container" and HEX_ID.fullmatch(item["Id"])
                and (self.container_id is None or item["Id"] == self.container_id)
                and item["Name"] == "/" + self.name and item["Image"] == self.image_id
                and config["Image"] == self.image_id and config["Labels"].get(LABEL) == self.owner
                and config["Labels"].get(INVOCATION_LABEL) == self.invocation
                and config["Cmd"] == ["-B", "/fixture.py"] and config["Entrypoint"] == ["/usr/local/bin/python"]
                and [value for value in config["Env"] if value.startswith("AGENTOGAMI_SSH_TARGETS=")] == [env]
                and host["ReadonlyRootfs"] is True and host["Privileged"] is False
                and host["Memory"] == host["MemorySwap"] == 134217728 and host["NanoCpus"] == 500000000
                and host["PidsLimit"] == 48 and host.get("Mounts") in (None, []) and host.get("Binds") in (None, [])
                and host["NetworkMode"] == self.mysql["network_id"]
                and host["Tmpfs"] == {"/tmp": "rw,nosuid,noexec,size=16777216", "/run": "rw,nosuid,noexec,size=4194304"}
                and set(bindings) == {"2222/tcp"} and len(bindings["2222/tcp"]) == 1
                and bindings["2222/tcp"][0]["HostIp"] == "127.0.0.1"
                and (bindings["2222/tcp"][0]["HostPort"] in ("", "0") or
                     bindings["2222/tcp"][0]["HostPort"] == item["NetworkSettings"]["Ports"]["2222/tcp"][0]["HostPort"])
                and primary in attached and set(attached) <= set(self.target_networks)
                and all(value["NetworkID"] == self.target_networks[name] or
                    (value["NetworkID"] == "" and item["State"]["Status"] == "created" and item["State"]["Running"] is False)
                    for name, value in attached.items()))
        except (KeyError, TypeError, IndexError):
            valid = False
        if not valid:
            raise ValueError("SSH creation identity/configuration ownership refused")

    def start(self):
        self.targets, self.target_networks = observed_sql_targets(self.mysql, self.pg_id, self.pg_intent)
        self.root.mkdir(mode=0o700)
        self.created_root, self.created_files = True, ["client"]
        self.creation_intents["container"] = {"name": self.name}
        self.pending_creates.add("container")
        self.container_id = docker("create", "--name", self.name,
            "--label", LABEL + "=" + self.owner, "--label", INVOCATION_LABEL + "=" + self.invocation,
            "--platform", "linux/amd64", "--pull=never", "--read-only", "--memory", "128m", "--memory-swap", "128m",
            "--cpus", "0.5", "--pids-limit", "48", "--network", self.mysql["network_id"],
            "--publish", "127.0.0.1::2222", "--tmpfs", "/tmp:rw,nosuid,noexec,size=16777216",
            "--tmpfs", "/run:rw,nosuid,noexec,size=4194304",
            "--env", "AGENTOGAMI_SSH_TARGETS=" + json.dumps(self.targets, sort_keys=True),
            "--entrypoint", "/usr/local/bin/python", self.image_id, "-B", "/fixture.py").stdout.strip()
        if not HEX_ID.fullmatch(self.container_id):
            self.container_id = None
            raise ValueError("Immutable SSH container ID required")
        self.pending_creates.remove("container")
        # Also validate returned IDs on every teardown, not only reconciled ones.
        self.reconciled_creates.add("container")
        actual, = json.loads(docker("container", "inspect", self.container_id).stdout)
        self.validate_creation("container", actual)
        docker("network", "connect", self.target_networks["bridge"], self.container_id)
        docker("start", self.container_id)
        # NET-NEW: ten seconds bounds readiness under the fixture's CPU/RAM cap.
        end = time.monotonic() + 10
        while time.monotonic() < end:
            public = docker("exec", self.container_id, "/bin/cat", "/run/ssh0458/public.json", check=False)
            if public.returncode == 0:
                break
            threading.Event().wait(.05)
        else:
            raise RuntimeError("Owned SSH readiness unavailable")
        actual, = json.loads(docker("container", "inspect", self.container_id).stdout)
        self.validate_creation("container", actual)
        if actual["State"]["Running"] is not True or set(actual["NetworkSettings"]["Networks"]) != set(self.target_networks):
            raise ValueError("SSH target networks not attached exactly")
        port, = actual["NetworkSettings"]["Ports"]["2222/tcp"]
        if port["HostIp"] != "127.0.0.1" or not 0 < int(port["HostPort"]) < 65536:
            raise ValueError("SSH loopback listener identity refused")
        private_file(self.root / "client", docker("exec", self.container_id, "/bin/cat", "/run/ssh0458/client").stdout.encode())
        self.resource = {"schema": "portable-ssh1", "owner": self.owner, "invocation": self.invocation,
            "name": self.name, "container_id": self.container_id, "image_id": self.image_id,
            "port": int(port["HostPort"]), "host_key": json.loads(public.stdout)["host_key"], "user": "root",
            "target_ip": self.targets["postgresql"]["ip"], "targets": self.targets, "networks": self.target_networks,
            "client_file": str(self.root / "client"), "private_root": str(self.root),
            "mysql": self.mysql, "postgres_id": self.pg_id, "postgres_intent": self.pg_intent}
        self.manifest = self.root.parent / "ssh-resource.json"
        renderer.write_json(self.manifest, self.resource)


def validate_ssh_resource(resource, actual, manifest):
    """Fixture readback cannot redirect either SQL route or private key lookup."""
    try:
        targets, networks = observed_sql_targets(resource["mysql"], resource["postgres_id"], resource["postgres_intent"])
        private = Path(manifest).absolute().parent / "ssh-private"
        no_links(private)
        if (resource["schema"] != "portable-ssh1" or resource["targets"] != targets or resource["networks"] != networks
                or resource["target_ip"] != targets["postgresql"]["ip"]
                or resource["private_root"] != str(private) or resource["client_file"] != str(private / "client")
                or not re.fullmatch(r"[0-9a-f]{32}", resource["invocation"])
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", resource["image_id"])
                or actual["Id"] != resource["container_id"] or actual["State"]["Running"] is not True
                or set(actual["NetworkSettings"]["Networks"]) != set(networks)
                or type(resource["port"]) is not int or not 0 < resource["port"] < 65536
                or actual["NetworkSettings"]["Ports"]["2222/tcp"] != [{"HostIp": "127.0.0.1", "HostPort": str(resource["port"])}]):
            raise ValueError("Portable SSH resource differs from inspected target/identity bounds")
        owned = OwnedSSH(private, {"image_id": resource["image_id"]}, resource["mysql"], resource["postgres_id"],
            resource["postgres_intent"], owner=resource["owner"])
        owned.invocation, owned.targets, owned.target_networks = resource["invocation"], targets, networks
        if resource["name"] != owned.name:
            raise ValueError("Portable SSH name differs")
        owned.validate_creation("container", actual)
        public = json.loads(docker("exec", resource["container_id"], "/bin/cat", "/run/ssh0458/public.json").stdout)
        if resource["user"] != "root" or resource["host_key"] != public["host_key"]:
            raise ValueError("Portable SSH public key/user differs")
    except (KeyError, TypeError, AttributeError, IndexError):
        raise ValueError("Portable SSH resource inspection refused") from None


def check_command(output, name):
    return [sys.executable, "-B", "-m", "pytest", *SELECTIONS[name], "-q", "-p", "no:cacheprovider",
        "--strict-markers", "--junitxml=" + str(output / (name + ".xml"))]


def exact_cases(report, name):
    cases = ElementTree.parse(report).findall(".//testcase")
    expected = {(node.split("::")[0][:-3].replace("/", "."), node.split("::")[1]) for node in SELECTIONS[name]}
    if (len(cases) != len(expected) or {(case.get("classname"), case.get("name")) for case in cases} != expected
            or any(case.find(kind) is not None for case in cases for kind in ("skipped", "failure", "error"))):
        raise ValueError("Exact trusted SQL native cases missing, duplicated, skipped or failed")
    return len(expected)


def run_check(output, name, environment):
    command = check_command(output, name)
    log, report = output / (name + ".log"), output / (name + ".xml")
    with log.open("x", encoding="utf-8", newline="") as stream:
        result = subprocess.run(command, cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT, timeout=300)
    if result.returncode != 0:
        raise RuntimeError("Required trusted SQL native command failed")
    count = exact_cases(report, name)
    return {"name": name, "command": command, "exit_code": result.returncode, "passed_cases": count,
        "log": log.name, "log_sha256": renderer.digest(log), "report_sha256": renderer.digest(report)}


def source_seal():
    paths = {p for directory in ("agentogami", "tests", "scripts") for p in (ROOT / directory).rglob("*.py")}
    paths.update((ROOT / ".github").rglob("*.yml"))
    paths.update(p for p in (ROOT / "deploy/sandbox/ssh-native").rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    paths.update((ROOT / "pyproject.toml", ROOT / ".github/requirements-native-ci.txt"))
    return {p.relative_to(ROOT).as_posix(): renderer.digest(p) for p in sorted(paths)}


def public_receipts(output):
    receipt = json.loads((output / "receipt.json").read_bytes())
    if (set(receipt) != {"schema", "scope", "status", "checks", "cleanup", "image_id", "source_sha256"}
            or type(receipt["schema"]) is not int or receipt["schema"] != 1 or receipt["scope"] != "trusted-sql-ssh15"
            or receipt["status"] != "passed" or set(receipt["cleanup"]) != {"mysql", "ssh", "ssh_tag"}
            or any(value is not True for value in receipt["cleanup"].values())
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", receipt["image_id"])
            or receipt["source_sha256"] != source_seal()):
        raise ValueError("Trusted SQL receipt lacks exact successful clean source identity")
    checks = receipt["checks"]
    if len(checks) != 2 or {check.get("name") for check in checks} != set(SELECTIONS):
        raise ValueError("Trusted SQL receipt lacks exact required native groups")
    public_checks, cases = [], []
    for check in checks:
        name = check["name"]
        log, report = output / (name + ".log"), output / (name + ".xml")
        if (set(check) != {"name", "command", "exit_code", "passed_cases", "log", "log_sha256", "report_sha256"}
                or check["command"] != check_command(output, name) or type(check["exit_code"]) is not int or check["exit_code"] != 0
                or type(check["passed_cases"]) is not int or check["passed_cases"] != len(SELECTIONS[name])
                or check["log"] != log.name or log.is_symlink() or report.is_symlink()
                or renderer.digest(log) != check["log_sha256"] or renderer.digest(report) != check["report_sha256"]):
            raise ValueError("Trusted SQL command/result/evidence identity differs")
        exact_cases(report, name)
        public_checks.append({"name": name, "command": ["python", *check["command"][1:-1], "--junitxml=" + report.name],
            "exit_code": 0, "passed_cases": len(SELECTIONS[name]), "log_sha256": check["log_sha256"], "report_sha256": check["report_sha256"]})
        cases.extend({"nodeid": node, "status": "passed"} for node in SELECTIONS[name])
    public = {"schema": 1, "scope": "trusted-sql-ssh15", "status": "passed", "distribution_ready": False,
        "image_id": receipt["image_id"], "cleanup": receipt["cleanup"], "checks": public_checks,
        "source_manifest_sha256": hashlib.sha256(json.dumps(receipt["source_sha256"], sort_keys=True).encode()).hexdigest()}
    for filename, value in (("public-receipt.json", public), ("public-cases.json", {"schema": 1, "cases": cases})):
        with (output / filename).open("x", encoding="utf-8", newline="") as stream:
            stream.write(json.dumps(value, indent=2) + "\n")


def run(args):
    output = args.output_dir.absolute()
    receipt = {"schema": 1, "scope": "trusted-sql-ssh15", "status": "failed", "checks": [], "cleanup": {}}
    image = mysql = ssh = None
    created = False
    def interrupted(signum, frame):
        raise KeyboardInterrupt("Trusted SQL native invocation interrupted")
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        no_links(output.parent)
        output.mkdir(mode=0o700)
        created = True
        if os.environ.get("AGENTOGAMI_REQUIRE_POSTGRES") != "1" or not os.environ.get("AGENTOGAMI_TEST_DATABASE_URL"):
            raise ValueError("Explicit required test Postgres environment missing")
        client = args.ssh_client
        if not client.is_absolute() or not client.is_file() or client.is_symlink() or renderer.digest(client) != args.ssh_client_sha256:
            raise ValueError("Explicit inspected SSH client identity required")
        receipt["source_sha256"] = source_seal()
        pg_id = args.postgres_cidfile.read_text().strip()
        intent = json.loads(args.postgres_intent.read_bytes())
        lock = json.loads((ROOT / "deploy/sandbox/ssh-native/inputs.lock.json").read_bytes())
        prepare_ssh_context(ROOT, output, lock, download=args.download_inputs, inputs=args.inputs_dir)
        image, = renderer.build(output, lock, builder=args.builder, download=args.download_inputs).values()
        receipt["image_id"] = image["image_id"]
        renderer.write_json(output / "ssh-image.json", image)
        inventory = {"path": str(client), "sha256": args.ssh_client_sha256, "authority": "D186 unmodified test OS utility"}
        if os.name != "nt":
            package = subprocess.run(["/usr/bin/dpkg-query", "--show", "--showformat=${Package} ${Version} ${Architecture}", "openssh-client"],
                check=True, capture_output=True, text=True, timeout=10)
            inventory.update(package=package.stdout.strip(), notice_sha256=renderer.digest(Path("/usr/share/doc/openssh-client/copyright")))
        renderer.write_json(output / "ssh-client-os-inventory.json", inventory)
        if args.download_inputs:
            docker("pull", "--platform", "linux/amd64", MYSQL_IMAGE, timeout=300)
        mysql = OwnedMySQL(output / "mysql-private")
        with mysql:
            ssh = OwnedSSH(output / "ssh-private", image, mysql.resource, pg_id, intent)
            with ssh:
                environment = dict(os.environ, AGENTOGAMI_MYSQL_TEST_RESOURCE=str(mysql.manifest), AGENTOGAMI_SSH_TEST_RESOURCE=str(ssh.manifest),
                    AGENTOGAMI_SSH_TEST_CLIENT=str(client), AGENTOGAMI_SSH_TEST_CLIENT_SHA256=args.ssh_client_sha256,
                    AGENTOGAMI_REQUIRE_DOCKER="1", AGENTOGAMI_REQUIRE_POSTGRES="1", PYTHONUTF8="1")
                for name in SELECTIONS:
                    receipt["checks"].append(run_check(output, name, environment))
        renderer.verify_inputs(args.inputs_dir or output / "inputs", lock["downloads"])
        if receipt["source_sha256"] != source_seal() or renderer.digest(client) != args.ssh_client_sha256:
            raise ValueError("Trusted SQL source/client/locked inputs changed during execution")
        receipt["status"] = "passed"
    except (Exception, KeyboardInterrupt) as error:
        receipt["error_type"] = type(error).__name__
        receipt["error_frames"] = [{"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
            for frame in traceback.extract_tb(error.__traceback__)]
        print("Trusted SQL native phase failed (" + type(error).__name__ + "); private diagnostics retained locally", file=sys.stderr)
    finally:
        signal.signal(signal.SIGTERM, previous)
        if mysql is not None:
            receipt["cleanup"]["mysql"] = mysql.cleanup_complete
        if ssh is not None:
            receipt["cleanup"]["ssh"] = ssh.cleanup_complete
        if image is not None:
            try:
                actual, = json.loads(docker("image", "inspect", image["local_tag"]).stdout)
                if actual["Id"] != image["image_id"]:
                    raise ValueError("Owned SSH image tag changed")
                docker("image", "rm", image["local_tag"])
                receipt["cleanup"]["ssh_tag"] = not docker("image", "ls", "--filter", "reference=" + image["local_tag"], "--format", "{{.Repository}}:{{.Tag}}").stdout.strip()
            except Exception as error:
                receipt["cleanup"]["ssh_tag"] = False
                receipt["cleanup_error_type"] = type(error).__name__
        if receipt["status"] == "passed" and (set(receipt["cleanup"]) != {"mysql", "ssh", "ssh_tag"}
                or any(value is not True for value in receipt["cleanup"].values())):
            receipt["status"] = "failed"
        if created:
            with (output / "receipt.json").open("x", encoding="utf-8", newline="") as stream:
                stream.write(json.dumps(receipt, indent=2) + "\n")
    return 0 if receipt["status"] == "passed" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    phases = parser.add_subparsers(dest="phase", required=True)
    native = phases.add_parser("run")
    public = phases.add_parser("public")
    for phase in (native, public):
        phase.add_argument("--output-dir", type=Path, required=True)
    native.add_argument("--postgres-cidfile", type=Path, required=True)
    native.add_argument("--postgres-intent", type=Path, required=True)
    native.add_argument("--ssh-client", type=Path, required=True)
    native.add_argument("--ssh-client-sha256", required=True)
    acquisition = native.add_mutually_exclusive_group()
    acquisition.add_argument("--download-inputs", action="store_true")
    acquisition.add_argument("--inputs-dir", type=Path)
    native.add_argument("--builder")
    args = parser.parse_args(argv)
    if not args.output_dir.is_absolute():
        parser.error("--output-dir must be absolute")
    if args.phase == "public":
        public_receipts(args.output_dir)
        return 0
    return run(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print("Trusted SQL evidence refused (" + type(error).__name__ + ")", file=sys.stderr)
        raise SystemExit(1)
