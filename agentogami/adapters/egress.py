"""04.52 trusted Docker broker lifecycle, brain-growth 4.2 / I14.

The host supplies approval; an ExecRequest alone never enables networking.
Only the data socket volume is shared with the untrusted network-none container.
"""
import json
import hashlib
import queue
import re
import subprocess
import threading
import time

from agentogami.adapters.egress_broker import Policy
from agentogami.adapters.execution import _process_env


def _policy_hash(policy):
    data = {"endpoints": list(policy.endpoints), "expires_at": policy.expires_at}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class DockerEgress:
    def __init__(self, *, image, network="bridge", docker="docker"):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("broker requires an operator-pinned local image identity")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", network) or network in {"host", "none"}:
            raise ValueError("broker requires its own network namespace")
        self.image, self.network, self.docker = image, network, docker

    def _command(self, *args):
        result = subprocess.run([self.docker, *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, env=_process_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError("broker lifecycle command failed")
        return result.stdout

    def _session(self, name):
        return _Session(self, name)

    def _extra_labels(self, session):
        return ()

    def start(self, execution_name, policy):
        if not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", execution_name):
            raise ValueError("invalid broker execution identity")
        if not isinstance(policy, Policy) or not policy.endpoints or time.time() >= policy.expires_at:
            raise ValueError("broker requires current trusted approval")
        session = self._session(execution_name + "-egress")
        try:
            digest = _policy_hash(policy)
            labels = self._extra_labels(session)
            self._command("volume", "create", "--label", "agentogami.egress=1",
                "--label", "agentogami.egress.policy=" + digest, *labels, session.volume)
            session.process = subprocess.Popen([self.docker, "run", "--interactive", "--pull", "never",
                "--name", session.name, "--network", self.network, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--ipc", "none", "--pids-limit", "64",
                "--memory", "67108864", "--memory-swap", "67108864", "--cpus", "1",
                "--mount", f"type=volume,src={session.volume},dst=/egress",
                "--log-driver", "none", "--label", "agentogami.egress=1",
                "--label", "agentogami.egress.policy=" + digest,
                *labels,
                "--entrypoint", "python", self.image, "-B", "-u", "/app/broker.py"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=_process_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            session.control = session.process.stdin
            session.control.write((json.dumps(dict(endpoints=policy.endpoints,
                expires_at=policy.expires_at)) + "\n").encode())
            session.control.flush()
            session.pump = threading.Thread(target=session._heartbeat, daemon=True)
            session.pump.start()
            ready = queue.Queue(maxsize=1)
            reader = threading.Thread(target=lambda: ready.put(session.process.stdout.readline(64)), daemon=True)
            reader.start()
            if ready.get(timeout=10) != b"ready\n":
                raise RuntimeError("broker did not acknowledge readiness")
            reader.join(timeout=1)
            return session
        except BaseException:
            session.close()
            raise

    def recover(self, execution_name, policy):
        """Fenced host cleanup only; missing resources never prove no effect."""
        if not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}", execution_name):
            raise ValueError("invalid broker execution identity")
        name, digest = execution_name + "-egress", _policy_hash(policy)
        fmt = ('{"id":{{json .Id}},"image":{{json .Config.Image}},'
            '"network":{{json .HostConfig.NetworkMode}},'
            '"policy":{{json (index .Config.Labels "agentogami.egress.policy")}}}')
        try:
            row = json.loads(self._command("inspect", "--type", "container", name, "--format", fmt))
        except RuntimeError:
            row = None
        if row is not None:
            if (row.get("image") != self.image or row.get("network") != self.network
                    or row.get("policy") != digest or not re.fullmatch(r"[0-9a-f]{64}", row.get("id", ""))):
                raise PermissionError("broker recovery identity differs from durable policy")
            self._command("rm", "--force", row["id"])
        try:
            volume = json.loads(self._command("volume", "inspect", name, "--format",
                '{"policy":{{json (index .Labels "agentogami.egress.policy")}},"driver":{{json .Driver}},"options":{{json .Options}}}'))
        except RuntimeError:
            return
        if volume.get("policy") != digest or volume.get("driver") != "local" or volume.get("options") not in (None, {}):
            raise PermissionError("broker volume identity differs from durable policy")
        self._command("volume", "rm", name)


class _Session:
    def __init__(self, owner, name):
        self.owner, self.name, self.volume = owner, name, name
        self.mount = f"type=volume,src={name},dst=/egress,readonly"
        self.process = self.control = self.pump = None
        self.stopped = threading.Event()

    def _heartbeat(self):
        while not self.stopped.wait(0.2):
            try:
                self.control.write(b"live\n")
                self.control.flush()
            except (OSError, ValueError):
                self.stopped.set()

    def alive(self):
        return not self.stopped.is_set() and self.process.poll() is None

    def close(self):
        self.stopped.set()
        if self.pump is not None:
            self.pump.join(timeout=2)
        if self.control is not None and not self.control.closed:
            try:
                self.control.close()
            except OSError:
                pass  # Windows broken Docker stdin must not skip owned cleanup.
        # Broker death closes existing upstream sockets, not merely new requests.
        # Cleanup is idempotent by this execution's unguessable, journaled name.
        for args in (("rm", "--force", self.name), ("volume", "rm", self.volume)):
            try:
                self.owner._command(*args)
            except RuntimeError:
                pass
        if self.process is not None:
            try:
                self.process.wait(timeout=10)
            finally:
                self.process.stdout.close()
