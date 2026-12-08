"""The scaffold's sandbox seam, product-local ((b); 05.74 prep).

`ext/scaffold.py` runs a scaffolded tool's tests through a `Sandbox` and derives the `SandboxPolicy` the tool runs
under. Both were `agentogami.sandbox` imports; the seam is product-specific, so it lives here and `agentogami.sandbox`
can be deleted (05.74) without an `ext` -> core edge. Ported from agentogami `sandbox.py` (the same names, the same
bodies), trimmed to what the scaffold sets and reads:

- `SandboxError`, `SandboxRequiredError`, `SandboxTier`, `EgressPolicy`, `SandboxPolicy` (tier, egress and the
  workspace bind; the container backend's other knobs stay with the execution adapter, `adapters/execution.py`),
  `SandboxResult`, the `Sandbox` protocol, `RefusingSandbox` and `resolve_within`.
- A sandbox is matched by shape, not by class: `Sandbox` is a structural `Protocol`, and `SandboxTier` is a `str`
  enum. (`agentogami.sandbox` is deleted, 05.74; `is_sandbox_error` no longer has a legacy clause.)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol, Sequence, runtime_checkable

__all__ = [
    "EgressPolicy", "RefusingSandbox", "Sandbox", "SandboxError", "SandboxPolicy", "SandboxRequiredError",
    "SandboxResult", "SandboxTier", "is_sandbox_error", "resolve_within",
]


class SandboxError(RuntimeError):
    """Base for sandbox failures."""


class SandboxRequiredError(SandboxError):
    """Something asked to execute but no real sandbox tier was provisioned (fail-closed)."""


def is_sandbox_error(exc: BaseException) -> bool:
    """Whether `exc` is a sandbox failure: this module's `SandboxError`."""
    return isinstance(exc, SandboxError)


class SandboxTier(str, Enum):
    """Minimum isolation tier (SAFETY-DOCTRINE §3). Higher = stronger."""

    NONE = "none"            # read-only agents only; execution refused
    CONTAINER = "container"  # hardened container / gVisor
    OS_JAIL = "os-jail"      # Seatbelt / bwrap+seccomp (not yet provisioned)
    VM = "vm"                # microVM / dedicated host (not yet provisioned)


@dataclass(frozen=True)
class EgressPolicy:
    """Network egress policy — DENY BY DEFAULT (SAFETY-DOCTRINE §3 production row).

    ``allow`` is an explicit host allowlist; empty + ``enabled=False`` means ``--network none``. Enabling egress
    without a ``proxy`` that enforces ``allow`` on the wire is refused by the backend (fail-closed)."""

    enabled: bool = False
    allow: frozenset[str] = frozenset()
    proxy: str | None = None


@dataclass(frozen=True)
class SandboxPolicy:
    """The sandbox configuration a scaffolded tool runs under (SCAFFOLD-SAFETY §4.2): the tier, the egress
    policy and the host path bound (writable) at the workdir; ``None`` binds no host files."""

    tier: SandboxTier = SandboxTier.CONTAINER
    egress: EgressPolicy = EgressPolicy()
    workspace: str | None = None


@dataclass(frozen=True)
class SandboxResult:
    """The outcome of one sandboxed execution."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False


@runtime_checkable
class Sandbox(Protocol):
    """The one boundary a scaffolded tool's tests cross: ``tier`` names the provisioned isolation; ``run``
    executes a command vector and returns its captured result (or raises :class:`SandboxError`)."""

    tier: SandboxTier

    async def run(self, command: Sequence[str], *, timeout_s: float | None = None) -> SandboxResult:
        ...


class RefusingSandbox:
    """The fail-closed default: ``run`` raises :class:`SandboxRequiredError`; deliberately NOT a host-exec backend."""

    tier = SandboxTier.NONE

    def __init__(self, reason: str = "") -> None:
        self._reason = reason or (
            "no sandbox tier provisioned; execution is refused. Provision a "
            "CONTAINER (or stronger) tier to run shell/code (SAFETY-DOCTRINE §3)."
        )

    async def run(self, command: Sequence[str], *, timeout_s: float | None = None) -> SandboxResult:
        raise SandboxRequiredError(self._reason)


def resolve_within(root: str | os.PathLike[str], candidate: str | os.PathLike[str]) -> Path:
    """Resolve ``candidate`` and assert it stays inside ``root`` after symlinks (openclaw FS bridge).

    Rejects ``..`` traversal AND symlink escapes by comparing the REAL (symlink-resolved) paths. Returns the
    resolved path or raises :class:`SandboxError`."""
    root_real = Path(os.path.realpath(root))
    target = Path(candidate)
    if not target.is_absolute():
        target = root_real / target
    target_real = Path(os.path.realpath(target))
    if target_real != root_real and root_real not in target_real.parents:
        raise SandboxError(
            f"path {os.fspath(candidate)!r} escapes the workspace root "
            f"{os.fspath(root)!r} (resolved to {target_real})"
        )
    return target_real
