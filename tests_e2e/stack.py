"""tests_e2e.stack — process orchestration for the assembled-stack rings.

E2E-TEST-SYSTEM §2: spawns the REAL processes (backend now; UI in Ring 3),
health-waits on the actual wire, captures every process's stdout+stderr to an
artifact file, and turns those LOGS INTO ASSERTIONS (§2.3): a run fails on a
Traceback or a 5xx in the server log even when the driven flow "worked".
Failure leaves the full artifact bundle behind (§2.4) so the developer agent
debugs without re-running.

Windows-first (the current box); nothing here assumes docker — when the stack
is containerized later, `spawn` grows a sibling that tails container logs
through the same interface.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Patterns that fail a run when seen in a service log (§2.3). 4xx are NOT
# forbidden — attack tests legitimately produce 403/409; server errors are.
FORBIDDEN_LOG_PATTERNS = (
    "Traceback (most recent call last)",
    '" 500',            # BaseHTTPRequestHandler access-log line with status 500
    '" 502',
    "UnicodeEncodeError",
)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Stack:
    """Owns child processes + their log files for one e2e session."""

    def __init__(self, artifacts: Path) -> None:
        self.artifacts = artifacts
        artifacts.mkdir(parents=True, exist_ok=True)
        self._procs: dict[str, tuple[subprocess.Popen, Path, object]] = {}

    def spawn(self, name: str, cmd: list[str], *, env: dict | None = None,
              cwd: Path = REPO) -> subprocess.Popen:
        log_path = self.artifacts / f"{name}.log"
        log_file = open(log_path, "w", encoding="utf-8")   # noqa: SIM115 — lifetime = process
        proc = subprocess.Popen(
            cmd, cwd=str(cwd), env={**os.environ, **(env or {})},
            stdout=log_file, stderr=subprocess.STDOUT)
        self._procs[name] = (proc, log_path, log_file)
        return proc

    def wait_http(self, url: str, *, timeout_s: float = 30.0,
                  proc_name: str | None = None) -> None:
        """Poll a URL until 200 — the health gate. A dead process fails fast
        with its log tail (the cp1252 banner crash is caught exactly here)."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if proc_name:
                proc, log_path, _ = self._procs[proc_name]
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"{proc_name} exited {proc.returncode} before healthy:\n"
                        + self.logs(proc_name)[-2000:])
            try:
                with urllib.request.urlopen(url, timeout=2):
                    return
            except Exception:  # noqa: BLE001 — not up yet
                time.sleep(0.25)
        raise TimeoutError(f"{url} not healthy after {timeout_s}s"
                           + (f":\n{self.logs(proc_name)[-2000:]}" if proc_name else ""))

    def logs(self, name: str) -> str:
        _, log_path, log_file = self._procs[name]
        log_file.flush()
        return log_path.read_text(encoding="utf-8", errors="replace")

    def assert_clean_logs(self, name: str) -> None:
        """§2.3 logs-are-assertions: server-side failure marks fail the run
        even if every driven flow passed."""
        text = self.logs(name)
        hits = [p for p in FORBIDDEN_LOG_PATTERNS if p in text]
        assert not hits, (
            f"{name} log contains failure marks {hits} — full log: "
            f"{self._procs[name][1]}")

    def stop(self) -> None:
        for name, (proc, _, log_file) in self._procs.items():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            log_file.close()


def python_cmd(script: Path) -> list[str]:
    return [sys.executable, str(script)]
