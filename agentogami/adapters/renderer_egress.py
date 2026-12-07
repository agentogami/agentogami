"""04.85 / D192: renderer-only serialized host control of exact destinations.

The default 04.52 session and immutable execution-journal approvals are unchanged.
This separate broker image/control protocol is used only by fixed renderer jobs.
The initial policy label remains an initial snapshot, never a claimed final scope.
"""
import json
import queue
import re
import threading
import time

from agentogami.adapters.egress import DockerEgress, _Session
from agentogami.adapters.egress_broker import authority


class RendererEgress(DockerEgress):
    def __init__(self, *, image, network="bridge", docker="docker", _identity=None):
        super().__init__(image=image, network=network, docker=docker)
        self._identity = _identity

    def for_job(self, job_id, *, owner_id, generation):
        if (not re.fullmatch(r"[0-9a-f]{32}", job_id) or not re.fullmatch(r"[0-9a-f]{64}", owner_id)
                or type(generation) is not int or generation < 0):
            raise ValueError("renderer broker requires scoped job identity")
        return RendererEgress(image=self.image, network=self.network, docker=self.docker,
            _identity=(job_id, owner_id, str(generation)))

    def _session(self, name):
        if self._identity is None:
            raise ValueError("renderer broker requires immutable host job binding")
        return _RendererSession(self, name)

    def _extra_labels(self, session):
        job, owner, generation = self._identity
        return ("--label", "agentogami.renderer.broker=1", "--label", "agentogami.renderer.job="+job,
            "--label", "agentogami.renderer.owner="+owner, "--label", "agentogami.renderer.generation="+generation)


class _RendererSession(_Session):
    def __init__(self, owner, name):
        super().__init__(owner, name)
        self._control_lock = threading.Lock()
        self._sequence = 0

    def _heartbeat(self):
        while not self.stopped.wait(.2):
            try:
                with self._control_lock:
                    if self.stopped.is_set():
                        return
                    self.control.write(b"live\n")
                    self.control.flush()
            except (OSError, ValueError):
                self.stopped.set()

    def revoke(self):
        """Stop private grants/lease before any potentially slow owned removal."""
        self.stopped.set()
        with self._control_lock:
            if self.control is not None and not self.control.closed:
                try:
                    self.control.close()
                except OSError:
                    pass  # Stopped heartbeat still bounds the broker's lease.

    def extend(self, endpoint):
        authority(endpoint)
        with self._control_lock:
            if not self.alive():
                raise PermissionError("renderer broker control stopped")
            self._sequence += 1
            self.control.write((json.dumps({"add": endpoint, "sequence": self._sequence})+"\n").encode())
            self.control.flush()
            ready = queue.Queue(maxsize=1)
            def read():
                try:
                    ready.put(self.process.stdout.readline(256))
                except OSError:
                    ready.put(b"")
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                if json.loads(ready.get(timeout=.8)) != {"authorized": self._sequence}:
                    raise ValueError("renderer broker acknowledgement differs")
            except (ValueError, queue.Empty):
                self.stopped.set()
                raise PermissionError("renderer broker approval is unacknowledged") from None
            reader.join(timeout=.1)
